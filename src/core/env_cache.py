"""src/core/env_cache.py: Per-token environment cache for rotate mode.

Adds:
 - Async lock per environment to serialize refresh/preflight/join/rebuild.
 - Explicit lifecycle states.
 - Bounded _cancel_warmup_task that awaits the task.
 - 10008 retry invariant: gateway identity reloaded from session READY.
 - session_id NEVER synthesized; rotate mode reads it from session.
"""
from __future__ import annotations

import asyncio
import os
import random
import time
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional, Tuple, Set

from .fingerprints import BrowserProfileFactory
from .session import DiscordSession
from .joiner import DiscordJoiner


FLAGGED_FILE_DEFAULT = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir,
    "data", "output", "flagged_tokens.txt"))


class EnvState(str, Enum):
    NEW = "new"
    BUILDING = "building"
    READY = "ready"
    JOINING = "joining"
    REBUILDING = "rebuilding"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"


@dataclass
class _EnvStats:
    last_used: float = 0.0
    join_count: int = 0
    fail_count: int = 0
    reconnect_fail_count: int = 0
    joins_since_extended: int = 0
    joins_since_rest: int = 0
    last_10008_retry_at: float = 0.0
    consecutive_10008: int = 0


@dataclass
class TokenVerification:
    """Result of a GET /users/@me check.

    status:
      "live"       — 200, token valid
      "dead"       — 401, token invalid/expired (safe to remove)
      "restricted" — 403, account restricted but not confirmed dead
      "transient"  — 429/5xx/network, keep token, retry later
    """
    status: str
    http_status: int
    reason: str
    checked_at: float


class TokenEnvironment:
    """All state needed for one token to keep joining invites."""

    def __init__(
        self,
        token: str,
        proxy: Optional[str] = None,
        config: Optional[dict] = None,
    ):
        self.token = token
        self.proxy = proxy
        self.config = config or {}

        self.state: EnvState = EnvState.NEW
        self.profile = None
        self.session: Optional[DiscordSession] = None
        self.joiner: Optional[DiscordJoiner] = None
        self._ops_lock = asyncio.Lock()  # serializes refresh/join/rebuild
        self.stats = _EnvStats()
        self._built = False
        self._warmup_task: Optional[asyncio.Task] = None
        self._is_rebuilding = False
        self._in_use = False  # True while rotation loop is using this env
        self.is_alive = True
        self._last_verify_at: float = 0.0
        self._last_verify_result: Optional[TokenVerification] = None

    # ──────────────────────────────────────────────
    # Build / Rebuild / Teardown
    # ──────────────────────────────────────────────

    async def build(self, full_burst: bool = True) -> None:
        from ui.log import Log
        token_preview = (self.token[:15] + "...") if len(self.token) > 15 else self.token
        Log.build_start(token_preview, full_burst)

        self.state = EnvState.BUILDING

        self.profile = BrowserProfileFactory.create_consistent_for_token(self.token, proxy=self.proxy)
        self.session = DiscordSession(self.token, self.proxy, profile=self.profile)
        await self.session.initialize(use_websocket=True)

        session_id = self.session.get_session_id()
        self.joiner = DiscordJoiner(
            self.session.get_http(),
            self.token,
            self.proxy,
            None,
            self.config,
            self.profile,
        )
        # Wire wrapper so joiner can pull gateway identity from real session.
        try:
            self.joiner.wrapper_session = self.session
        except Exception:
            pass
        await self.joiner.initialize()

        self.stats.last_used = time.time()
        self.stats.join_count = 0
        self.stats.fail_count = 0
        self.stats.reconnect_fail_count = 0
        self.stats.joins_since_extended = 0
        self.stats.joins_since_rest = 0
        self.is_alive = True

        # Initial burst warmup
        if full_burst and self.joiner is not None:
            burst = random.randint(60, 120)
            Log.build_burst_start(burst)
            try:
                await self.joiner.warm_session_extended(duration=burst)
            except Exception as e:
                Log.build_burst_error(str(e)[:60])
            Log.build_burst_done()

        # Continuous warmup heartbeat
        self._cancel_warmup_task()
        self._start_warmup_heartbeat()
        Log.build_heartbeat_started()

        if not await self._validate_ws_alive():
            Log.build_validate_failed()
            raise ConnectionError(
                "WS validation failed after build "
                "(transient network issue or WS closed before READY)"
            )

        if not await self._check_token_alive():
            raise ConnectionError("Token invalid after build (API /users/@me check failed)")

        self._built = True
        self.state = EnvState.READY
        Log.build_complete()

    async def rebuild(self) -> None:
        saved = (self.stats.joins_since_extended, self.stats.joins_since_rest)
        self._is_rebuilding = True
        try:
            await self.teardown_async()
            await self.build(full_burst=True)
        finally:
            self.stats.joins_since_extended, self.stats.joins_since_rest = saved
            self._is_rebuilding = False

    async def cancel_warmup(self) -> None:
        """Async cancel of the warmup task; waits for completion."""
        task = self._warmup_task
        self._warmup_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    # legacy alias kept for compatibility
    def _cancel_warmup_task(self) -> None:
        # Best-effort; full cleanup happens in await cancel_warmup()
        task = self._warmup_task
        if task is not None and not task.done():
            task.cancel()

    async def teardown_async(self) -> None:
        self.state = EnvState.CLOSING
        await self.cancel_warmup()
        if self.session is not None:
            try:
                await self.session.close()
            except Exception:
                pass
        self.is_alive = False
        self._built = False
        self.state = EnvState.CLOSED

    def teardown(self) -> None:
        # Synchronous close for monitor path; full async cleanup happens in
        # teardown_all() which calls teardown_async() per env.
        self.is_alive = False
        try:
            self._cancel_warmup_task()
        except Exception:
            pass
        if self.session is not None:
            try:
                self.session.close_websocket()
            except Exception:
                pass

    # ──────────────────────────────────────────────
    # TTL / health
    # ──────────────────────────────────────────────

    def is_expired(self, ttl_seconds: float, max_joins: int) -> bool:
        if not self.is_alive:
            return True
        if self.state in (EnvState.CLOSING, EnvState.CLOSED, EnvState.FAILED):
            return True
        if self.session is None or not self.session.is_websocket_enabled():
            return True
        if self._warmup_task is None or self._warmup_task.done():
            return True
        if (time.time() - self.stats.last_used) > ttl_seconds:
            return True
        if self.stats.join_count >= max_joins:
            return True
        return False

    async def refresh_if_needed(self) -> None:
        async with self._ops_lock:
            if self.joiner is None:
                return
            try:
                await self.joiner.refresh_cookies()
            except Exception:
                pass

    async def _validate_ws_alive(self) -> bool:
        from ui.log import Log
        if self.session is None or not self.session.is_websocket_enabled():
            Log.validate_ws_alive_start(False, None)
            return False
        sid = self.session.get_session_id()
        Log.validate_ws_alive_start(True, sid)
        try:
            ok = self.session.send_presence("online")
            if not ok:
                Log.validate_send_presence_failed("send_presence returned False")
                return False
        except Exception as e:
            Log.validate_send_presence_failed(str(e)[:60])
            return False
        if not sid:
            Log.validate_result(False)
            return False
        Log.validate_ready_received(sid[:12])
        return True

    async def _check_token_alive(self) -> bool:
        """Quick API check during build: GET /users/@me.

        Returns True if token is live (200) or transient (429/5xx/network).
        Returns False only if 401 (confirmed dead).
        403 is treated as restricted — token is kept, not flagged.
        """
        from ui.log import Log
        try:
            http = self.session.get_http()
            resp = await http.get(
                "https://discord.com/api/v9/users/@me",
                headers={"authorization": self.token},
                timeout=10,
            )
            if resp.status_code == 200:
                Log.debug(f"Token API check: OK")
                return True
            if resp.status_code == 401:
                Log.warn(f"Token API check: dead (HTTP 401)")
                return False
            # 403/429/5xx: transient or restricted — keep token
            Log.warn(f"Token API check: HTTP {resp.status_code}, keeping token")
            return True
        except Exception as e:
            Log.warn(f"Token API check error (keeping token): {str(e)[:60]}")
            return True

    async def verify_token_live(self) -> "TokenVerification":
        """Verify token via GET /users/@me, with 60s cache.

        Returns TokenVerification with status:
          "live"       — 200
          "dead"       — 401 (safe to remove)
          "restricted" — 403 (account restricted, not confirmed dead)
          "transient"  — 429/5xx/network (keep token, retry later)
        """
        from ui.log import Log
        now = time.time()
        if self._last_verify_result is not None and (now - self._last_verify_at) < 60:
            return self._last_verify_result
        try:
            http = self.session.get_http()
            resp = await http.get(
                "https://discord.com/api/v9/users/@me",
                headers={"authorization": self.token},
                timeout=10,
            )
            if resp.status_code == 200:
                result = TokenVerification("live", 200, "Token valid", now)
            elif resp.status_code == 401:
                Log.warn(f"Verify @me: token dead (HTTP 401)")
                result = TokenVerification("dead", 401, "Token invalid/expired", now)
            elif resp.status_code == 403:
                Log.warn(f"Verify @me: restricted (HTTP 403), keeping token")
                result = TokenVerification("restricted", 403, "Account restricted", now)
            elif resp.status_code == 429:
                Log.warn(f"Verify @me: transient (HTTP 429), keeping token")
                result = TokenVerification("transient", 429, "Rate limited", now)
            elif resp.status_code >= 500:
                Log.warn(f"Verify @me: transient (HTTP {resp.status_code}), keeping token")
                result = TokenVerification("transient", resp.status_code, "Server error", now)
            else:
                Log.warn(f"Verify @me: transient (HTTP {resp.status_code}), keeping token")
                result = TokenVerification("transient", resp.status_code, "Unexpected status", now)
            self._last_verify_at = now
            self._last_verify_result = result
            return result
        except Exception as e:
            Log.warn(f"Verify @me error (keeping token): {str(e)[:60]}")
            result = TokenVerification("transient", 0, f"Network error: {str(e)[:60]}", now)
            self._last_verify_at = now
            self._last_verify_result = result
            return result

    def _compute_post_join_delay(self, config: dict) -> float:
        delay_cfg = config.get("delay", {})
        if not delay_cfg.get("enabled", True):
            return random.uniform(3.0, 7.0)
        self.stats.joins_since_rest += 1
        self.stats.joins_since_extended += 1
        rest_interval = delay_cfg.get("rest_interval", 5)
        if self.stats.joins_since_rest >= rest_interval:
            self.stats.joins_since_rest = 0
            self.stats.joins_since_extended = 0
            return random.uniform(delay_cfg.get("rest_min", 90), delay_cfg.get("rest_max", 180))
        ext_interval = delay_cfg.get("extended_interval", 3)
        if self.stats.joins_since_extended >= ext_interval:
            self.stats.joins_since_extended = 0
            return random.uniform(delay_cfg.get("extended_min", 30), delay_cfg.get("extended_max", 60))
        return random.uniform(delay_cfg.get("min", 12), delay_cfg.get("max", 25))

    async def _reconnect_ws(self) -> Tuple[bool, str]:
        try:
            if self.session is None:
                return (False, "unknown")
            try:
                self.session.close_websocket()
            except Exception:
                pass
            await asyncio.sleep(random.uniform(1.0, 3.0))
            await self.session._init_websocket()
            if self.session.is_websocket_enabled() and self.session.get_session_id():
                self.stats.reconnect_fail_count = 0
                self.is_alive = True
                self._cancel_warmup_task()
                self._start_warmup_heartbeat()
                return (True, "ok")
            return (False, "unknown")
        except Exception as e:
            msg = str(e).lower()
            if "429" in msg or "rate" in msg:
                return (False, "429")
            if "invalid" in msg and "session" in msg:
                return (False, "auth")
            return (False, "unknown")

    # ──────────────────────────────────────────────
    # Warmup heartbeat
    # ──────────────────────────────────────────────

    def _start_warmup_heartbeat(self) -> None:
        async def _warmup_loop() -> None:
            last_api_call = time.time()
            next_api_interval = random.uniform(180.0, 360.0)
            while self.is_alive and self.session is not None and self.session.is_websocket_enabled():
                try:
                    try:
                        if self.session is not None:
                            ok = self.session.send_presence("online")
                            if not ok:
                                # WebSocket likely dead -> break; monitor will reconnect.
                                break
                    except Exception:
                        break
                    now = time.time()
                    if (now - last_api_call) >= next_api_interval:
                        try:
                            await self._random_idle_activity()
                        except Exception:
                            pass
                        last_api_call = now
                        next_api_interval = random.uniform(180.0, 360.0)
                    # Use stored heartbeat interval from HELLO op 10.
                    hb_s = 41.25
                    try:
                        handle = self.session._ws_handle
                        if handle is not None:
                            hb_s = handle.heartbeat_interval_s
                    except Exception:
                        pass
                    await asyncio.sleep(hb_s)
                except asyncio.CancelledError:
                    break
                except Exception:
                    break

        self._warmup_task = asyncio.create_task(_warmup_loop())

    async def _random_idle_activity(self) -> None:
        if self.joiner is None or self.session is None:
            return
        behaviors = ("experiments", "settings", "channels", "browse_guild", "science")
        choice = random.choice(behaviors)
        try:
            if choice == "experiments":
                await self._quick_get("https://discord.com/api/v9/experiments")
            elif choice == "settings":
                await self._quick_get("https://discord.com/api/v9/users/@me/settings")
            elif choice == "channels":
                await self._quick_get("https://discord.com/api/v9/users/@me/channels")
            elif choice == "browse_guild":
                await self._browse_one_guild()
            elif choice == "science":
                if self.joiner._science_tracker is not None:
                    try:
                        self.joiner._science_tracker.reset()
                        await self.joiner._science_tracker.submit()
                    except Exception:
                        pass
        except Exception:
            pass

    async def _browse_one_guild(self) -> None:
        if self.joiner is None or self.session is None:
            return
        try:
            headers = await self.joiner._build_headers()
            from core.utils import get_timeout
            resp = await self.session.http.get(
                "https://discord.com/api/v9/users/@me/guilds?limit=10",
                headers=headers,
                timeout=get_timeout(10),
            )
            if resp.status_code != 200:
                return
            guilds = resp.json()
            if not isinstance(guilds, list) or not guilds:
                return
            guild = random.choice(guilds)
            guild_id = guild.get("id")
            if not guild_id:
                return
            ch_resp = await self.session.http.get(
                f"https://discord.com/api/v9/guilds/{guild_id}/channels",
                headers=headers,
                timeout=get_timeout(10),
            )
            if ch_resp.status_code != 200:
                return
            channels = ch_resp.json()
            text_channels = [
                c for c in channels
                if isinstance(c, dict) and c.get("type") in (0, 5)
            ]
            if not text_channels:
                return
            channel = random.choice(text_channels)
            await self.session.http.get(
                f"https://discord.com/api/v9/channels/{channel['id']}/messages?limit=20",
                headers=headers,
                timeout=get_timeout(10),
            )
        except Exception:
            pass

    async def _quick_get(self, url: str) -> None:
        if self.joiner is None or self.session is None:
            return
        try:
            headers = await self.joiner._build_headers()
            await self.session.http.get(url, headers=headers, timeout=10)
        except Exception:
            pass


# ──────────────────────────────────────────────
# EnvironmentCache
# ──────────────────────────────────────────────

class EnvironmentCache:
    def __init__(
        self,
        max_size: int = 50,
        ttl_seconds: float = 1800.0,
        max_joins_per_env: int = 8,
        flagged_file: Optional[str] = None,
        log_fn=None,
    ):
        if max_size < 1:
            raise ValueError(f"max_size must be >= 1, got {max_size}")
        if ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be > 0, got {ttl_seconds}")
        if max_joins_per_env < 1:
            raise ValueError(f"max_joins_per_env must be >= 1, got {max_joins_per_env}")
        self.cache: Dict[str, TokenEnvironment] = {}
        self.lock = asyncio.Lock()
        self.max_size = max_size
        self.ttl = ttl_seconds
        self.max_joins = max_joins_per_env
        self.flagged_file = flagged_file or FLAGGED_FILE_DEFAULT
        self.log_fn = log_fn or (lambda m, level="info": None)
        self._monitor_task: Optional[asyncio.Task] = None
        self._monitor_running = False

    async def get_or_build(
        self,
        token: str,
        proxy: Optional[str],
        full_burst: bool = True,
    ) -> TokenEnvironment:
        # Phase 1 — quick lock: get/create env placeholder
        async with self.lock:
            env = self.cache.get(token)
            if env is None:
                self._maybe_evict_lru_locked()
                env = TokenEnvironment(
                    token=token,
                    proxy=proxy,
                    config=getattr(self, "_config", None) or {},
                )
                self.cache[token] = env
                needs_build = True
            else:
                needs_build = not env._built or env.is_expired(self.ttl, self.max_joins)

        if needs_build:
            try:
                async with env._ops_lock:
                    if env._built and not env.is_expired(self.ttl, self.max_joins):
                        pass
                    elif env._built:
                        await env.rebuild()
                    else:
                        await env.build(full_burst=full_burst)
            except asyncio.CancelledError:
                async with self.lock:
                    if self.cache.get(token) is env:
                        self.cache.pop(token, None)
                raise
            except Exception:
                async with self.lock:
                    if self.cache.get(token) is env:
                        self.cache.pop(token, None)
                raise

        async with self.lock:
            env.stats.last_used = time.time()
        return env

    async def evict(self, token: str, *, flag: bool = True) -> None:
        async with self.lock:
            env = self.cache.pop(token, None)
            if env is None:
                return
        # Teardown OUTSIDE the lock
        await env.teardown_async()
        if flag:
            self._append_flagged(token)

    def _maybe_evict_lru_locked(self) -> None:
        if len(self.cache) < self.max_size:
            return
        if not self.cache:
            return
        oldest = min(self.cache.items(), key=lambda kv: kv[1].stats.last_used)
        lru_token, lru_env = oldest
        lru_env.is_alive = False
        del self.cache[lru_token]
        try:
            asyncio.create_task(self._safe_teardown(lru_env))
        except RuntimeError:
            try:
                lru_env.teardown()
            except Exception:
                pass

    def _append_flagged(self, token: str) -> None:
        try:
            os.makedirs(os.path.dirname(self.flagged_file), exist_ok=True)
            ts = int(time.time())
            with open(self.flagged_file, "a", encoding="utf-8") as f:
                f.write(f"{ts}||{token.strip()}\n")
        except Exception:
            pass

    def start_monitor(self, check_interval: float = 30.0) -> None:
        if check_interval <= 0:
            raise ValueError("check_interval must be > 0")
        if self._monitor_task is not None and not self._monitor_task.done():
            return
        self._monitor_running = True
        self._monitor_task = asyncio.create_task(self._monitor_loop(check_interval))

    async def stop_monitor(self) -> None:
        self._monitor_running = False
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except (asyncio.CancelledError, Exception):
                pass
            self._monitor_task = None

    async def _monitor_loop(self, check_interval: float) -> None:
        while self._monitor_running:
            try:
                await asyncio.sleep(check_interval)
            except asyncio.CancelledError:
                break
            try:
                await self._check_once()
            except Exception:
                pass

    async def _check_once(self) -> None:
        async with self.lock:
            candidates: list = []
            for token, env in list(self.cache.items()):
                if env._in_use:
                    continue  # skip envs being used by rotation loop
                if not env.is_alive and not env._is_rebuilding:
                    candidates.append((token, env, "dead"))
                    continue
                warmup_done = (env._warmup_task is None or env._warmup_task.done())
                if warmup_done and not env._is_rebuilding:
                    candidates.append((token, env, "reconnect"))
        if not candidates:
            return
        await asyncio.gather(
            *[self._handle_monitor_one(token, env, action)
              for token, env, action in candidates],
            return_exceptions=True,
        )

    async def _handle_monitor_one(self, token: str, env: TokenEnvironment, action: str) -> None:
        try:
            if action == "dead":
                if env._is_rebuilding:
                    return
                async with self.lock:
                    if env.is_alive:
                        return
                    env.is_alive = False
                    self.cache.pop(token, None)
                await env.teardown_async()
                self.log_fn(f"[MONITOR] Removed dead env: {token[:15]}...", "warning")
                return

            if action == "reconnect":
                if env._is_rebuilding:
                    return
                ok, error_type = await env._reconnect_ws()
                if ok:
                    env.stats.reconnect_fail_count = 0
                    self.log_fn(f"[MONITOR] Reconnected: {token[:15]}...", "success")
                    return
                if error_type == "429":
                    self.log_fn(
                        f"[MONITOR] {token[:15]}... reconnect 429 "
                        f"(rate limit) — keeping, retry next cycle",
                        "warning",
                    )
                    return
                env.stats.reconnect_fail_count += 1
                self.log_fn(
                    f"[MONITOR] {token[:15]}... reconnect failed "
                    f"({env.stats.reconnect_fail_count}/3): {error_type}",
                    "error",
                )
                if env.stats.reconnect_fail_count >= 3:
                    async with self.lock:
                        if env._is_rebuilding:
                            return
                        env.is_alive = False
                        self.cache.pop(token, None)
                    self._append_flagged(token)
                    await env.teardown_async()
                    self.log_fn(
                        f"[MONITOR] {token[:15]}... flagged after 3 fails",
                        "error",
                    )
        except Exception:
            pass

    async def teardown_all(self) -> None:
        await self.stop_monitor()
        async with self.lock:
            envs = list(self.cache.values())
            self.cache.clear()
        await asyncio.gather(
            *[self._safe_teardown(e) for e in envs],
            return_exceptions=True,
        )

    async def _safe_teardown(self, env: TokenEnvironment) -> None:
        try:
            await env.teardown_async()
        except Exception:
            pass


FLAGGED_TTL_SECONDS: int = 7 * 24 * 3600


def load_flagged_tokens(path: Optional[str] = None) -> set:
    path = path or FLAGGED_FILE_DEFAULT
    if not os.path.exists(path):
        return set()
    flagged: set = set()
    cutoff = int(time.time()) - FLAGGED_TTL_SECONDS
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                if "||" in line:
                    ts_str, tok = line.split("||", 1)
                    try:
                        if int(ts_str) >= cutoff:
                            flagged.add(tok.strip())
                    except ValueError:
                        continue
                else:
                    # Legacy entry (no timestamp): skip, don't permanently lock out.
                    continue
    except Exception:
        return set()
    return flagged


def load_proxy_assignment(path: str) -> Optional[Dict[str, Optional[str]]]:
    if not path or not os.path.exists(path):
        return None
    result: Dict[str, Optional[str]] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "||" not in line:
                    continue
                proxy, tok = line.split("||", 1)
                proxy = proxy.strip() or None
                tok = tok.strip()
                if tok:
                    result[tok] = proxy
        return result if result else None
    except Exception:
        return None