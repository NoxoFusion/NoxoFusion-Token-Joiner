"""core/session.py: Discord session with HTTP + WebSocket lifecycle.

Changes vs. previous version:
 - Owns the BrowserProfile; accepts one from the caller so the same profile
   is used by HTTP, WebSocket and the joiner.
 - async close() closes both the WebSocket and the curl_cffi.AsyncSession.
 - WebSocket has bounded connect/recv timeouts, parsed heartbeat interval,
   tracks Gateway 's' for the heartbeat ack payload.
 - Heartbeat runs in a thread with a stop event; close() joins it.
 - session_id only set from a real READY event (never synthesized).
 - _ws_enabled only flips True after READY is observed.
 - Sends real errors up instead of swallowing on auth-classified frames.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass
from typing import Optional

import websocket
from curl_cffi.requests import AsyncSession

from .fingerprints import BrowserProfile, BrowserProfileFactory
from .contracts import GatewayIdentity
from .proxy_utils import to_ws_kwargs


class WebSocketConnectError(Exception):
    pass


class WebSocketAuthError(WebSocketConnectError):
    """Raised when Discord returns opcode 9 / 4004 / disconnected with auth."""
    pass


class WebSocketTimeout(WebSocketConnectError):
    pass


@dataclass
class WebSocketConfig:
    connect_timeout: float = 15.0
    recv_timeout: float = 30.0
    heartbeat_jitter: float = 0.1


class WebSocketHandle:
    """Manages a single Gateway WebSocket connection + heartbeat.

    Caller owns it; do not use after close().
    """

    def __init__(self, *, config: Optional[WebSocketConfig] = None):
        self._config = config or WebSocketConfig()
        self._ws = None
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stop = threading.Event()
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._closed = True
        self._generation = 0  # bumped each close, heartbeat checks it
        self.heartbeat_interval_s: float = 41.25  # from HELLO op 10

    def is_open(self) -> bool:
        return self._ws is not None and not self._closed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._generation += 1
            self._heartbeat_stop.set()
            ws = self._ws
            self._ws = None
            self._closed = True
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=2.0)
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


class DiscordSession:
    """High-level Discord session with consistent fingerprinting."""

    def __init__(
        self,
        token: str,
        proxy: Optional[str] = None,
        *,
        profile: Optional[BrowserProfile] = None,
        config: Optional[WebSocketConfig] = None,
    ):
        self.token = token
        self.proxy = proxy
        # Accept a caller-supplied profile; only synthesize one if missing.
        self.profile = profile or BrowserProfileFactory.create_consistent_for_token(token)

        from .session_factory import DiscordSessionFactory
        self.factory = DiscordSessionFactory(proxy, self.profile)
        self.http: AsyncSession = self.factory.create()
        self.header_builder = None  # initialized async if needed

        self.identity: GatewayIdentity = GatewayIdentity()
        self._ws_handle: Optional[WebSocketHandle] = None
        self._ws_enabled: bool = False
        self._ws_config = config or WebSocketConfig()

    # ──────────────────────────────────────────────────────────
    # Lifecycle
    # ──────────────────────────────────────────────────────────

    async def initialize(self, use_websocket: bool = False):
        from .headers import HeaderBuilder
        self.header_builder = HeaderBuilder(self.http, self.profile, self.token)
        if use_websocket:
            await self._init_websocket()

    async def close(self) -> None:
        """Close both WebSocket and HTTP session. Idempotent."""
        await self._teardown_websocket()
        try:
            await self.http.close()
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────
    # WebSocket
    # ──────────────────────────────────────────────────────────

    async def _init_websocket(self):
        try:
            await self._open_websocket()
            self._ws_enabled = True
        except WebSocketAuthError:
            # Auth failure -> caller decides (flag token).
            raise
        except WebSocketConnectError:
            # Transient / network failure -> leave ws disabled; build()
            # will validate and the monitor will retry.
            self._ws_handle = None
            self._ws_enabled = False
            self.identity = GatewayIdentity()

    async def _open_websocket(self) -> None:
        from .headers import get_cached_build_number
        loop = asyncio.get_event_loop()
        # Fetch in the async context: the blocking connector cannot await.
        # Kept outside the try so a build-fetch failure is not misreported
        # as a WebSocket connect failure.
        build = await get_cached_build_number(proxy=self.proxy)
        try:
            await loop.run_in_executor(
                None, self._connect_websocket_blocking, build,
            )
        except (WebSocketAuthError,):
            raise
        except Exception as e:
            raise WebSocketConnectError(str(e)) from e

    def _connect_websocket_blocking(self, build: int) -> None:
        """Run in a thread; bounded by timeouts; raises typed errors."""
        cfg = self._ws_config
        ws_kwargs = to_ws_kwargs(self.proxy, timeout=cfg.connect_timeout)
        if self.proxy and not ws_kwargs:
            # Ruling 2: a configured-but-unparsable proxy must never become a
            # silent direct Gateway connection (real-IP leak).
            raise WebSocketConnectError(
                "configured proxy is unparsable — refusing direct WS connection"
            )
        ws = websocket.WebSocket()
        try:
            ws.settimeout(cfg.connect_timeout)
            ws.connect(
                "wss://gateway.discord.gg/?v=9&encoding=json",
                **ws_kwargs,
            )
        except Exception as e:
            ws.close()
            raise WebSocketConnectError(f"connect: {e}") from e

        # HELLO
        try:
            hello = self._recv_json(ws, cfg.recv_timeout)
        except Exception as e:
            ws.close()
            raise WebSocketConnectError(f"hello: {e}") from e

        hb_interval = hello.get("d", {}).get("heartbeat_interval")
        if not hb_interval:
            ws.close()
            raise WebSocketConnectError("hello missing heartbeat_interval")

        # IDENTIFY
        payload = {
            "op": 2,
            "d": {
                "token": self.token,
                "capabilities": 1734653,
                "properties": {
                    "os": self.profile.os_name,
                    "browser": self.profile.browser_name,
                    "device": "",
                    "system_locale": self.profile.locale,
                    "browser_user_agent": self.profile.user_agent,
                    "browser_version": self.profile.browser_version,
                    "os_version": self.profile.os_version,
                    "os_arch": self.profile.os_arch,
                    "release_channel": "stable",
                    "has_client_mods": False,
                    "is_fast_connect": False,
                    "gateway_connect_reasons": "AppSkeleton",
                    "referrer": "",
                    "referring_domain": "",
                    "referrer_current": "",
                    "referring_domain_current": "",
                    "client_build_number": build,
                    "client_event_source": None,
                    "client_launch_id": self.profile.client_launch_id,
                    "launch_signature": self.profile.launch_signature,
                },
                "presence": {
                    "status": "unknown",
                    "since": 0,
                    "activities": [],
                    "afk": False,
                },
                "compress": False,
                "client_state": {
                    "guild_versions": {},
                    "highest_last_message_id": "0",
                    "read_state_version": 0,
                    "user_guild_settings_version": -1,
                    "user_settings_version": -1,
                    "private_channels_version": "0",
                    "api_code_version": 0,
                },
            },
        }
        try:
            ws.send(json.dumps(payload))
        except Exception as e:
            ws.close()
            raise WebSocketConnectError(f"identify send: {e}") from e

        # Wait for READY / Invalid Session / heartbeat ACK loop
        identity = GatewayIdentity()
        # Bound total wait so a stuck dispatch loop doesn't hang us.
        ready_deadline = time.monotonic() + cfg.recv_timeout
        while True:
            remaining = ready_deadline - time.monotonic()
            if remaining <= 0:
                ws.close()
                raise WebSocketConnectError("ready timeout")
            try:
                frame = self._recv_json(ws, min(cfg.recv_timeout, remaining))
            except WebSocketTimeout:
                ws.close()
                raise WebSocketConnectError("ready recv timeout")
            except Exception as e:
                ws.close()
                raise WebSocketConnectError(f"ready recv: {e}") from e

            if frame.get("t") == "READY":
                d = frame.get("d", {})
                identity.session_id = d.get("session_id")
                identity.analytics_token = d.get("analytics_token")
                identity.ws_connected = True
                break

            if frame.get("op") == 9:
                # Invalid session -> real auth failure.
                ws.close()
                raise WebSocketAuthError("Discord opcode 9 invalid session")

            # Heartbeat ACK / other: continue.
            if frame.get("op") == 11:
                continue
            if "s" in frame and frame["s"] is not None:
                identity.sequence = frame["s"]

        if not identity.session_id:
            ws.close()
            raise WebSocketConnectError("READY had no session_id")

        # Persist identity and start heartbeat.
        self.identity = identity
        handle = WebSocketHandle(config=self._ws_config)
        handle._ws = ws
        handle._closed = False
        handle._heartbeat_stop.clear()
        hb_interval_s = hb_interval / 1000.0
        handle.heartbeat_interval_s = hb_interval_s
        self._ws_handle = handle
        self._start_heartbeat(handle, hb_interval_s)

    def _recv_json(self, ws, timeout: float):
        ws.settimeout(timeout)
        raw = ws.recv()
        if not raw:
            raise WebSocketConnectError("empty frame")
        try:
            return json.loads(raw)
        except (ValueError, json.JSONDecodeError) as e:
            raise WebSocketConnectError(f"bad json: {e}") from e

    def _start_heartbeat(self, handle: WebSocketHandle, interval_s: float) -> None:
        stop_event = handle._heartbeat_stop
        ws_ref = handle
        generation = handle._generation

        def heartbeat_loop():
            while not stop_event.is_set():
                if ws_ref._generation != generation:
                    return
                ws = ws_ref._ws
                if ws is None:
                    return
                # Heartbeat ack requires the last sequence received,
                # or None if we have none yet.
                seq = self.identity.sequence
                payload = {"op": 1, "d": seq}
                try:
                    with ws_ref._send_lock:
                        ws.send(json.dumps(payload))
                except Exception:
                    return
                stop_event.wait(interval_s)

        t = threading.Thread(target=heartbeat_loop, daemon=True)
        handle._heartbeat_thread = t
        t.start()

    async def _teardown_websocket(self) -> None:
        handle = self._ws_handle
        self._ws_handle = None
        self._ws_enabled = False
        if handle is not None:
            handle.close()
        self.identity = GatewayIdentity()

    def close_websocket(self) -> None:
        """Synchronous teardown of just the WebSocket (for fast paths)."""
        handle = self._ws_handle
        self._ws_handle = None
        self._ws_enabled = False
        self.identity = GatewayIdentity()
        if handle is not None:
            handle.close()

    # ──────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────

    def is_websocket_enabled(self) -> bool:
        return (
            self._ws_enabled
            and self._ws_handle is not None
            and self._ws_handle.is_open()
        )

    def get_session_id(self) -> Optional[str]:
        if not self.is_websocket_enabled():
            return None
        return self.identity.session_id

    def get_analytics_token(self) -> Optional[str]:
        return self.identity.analytics_token if self.is_websocket_enabled() else None

    def send_presence(self, status: str = "online") -> bool:
        handle = self._ws_handle
        if handle is None or not handle.is_open():
            return False
        ws = handle._ws
        if ws is None:
            return False
        try:
            with handle._send_lock:
                ws.send(json.dumps({
                    "op": 3,
                    "d": {"since": None, "activities": [], "status": status, "afk": False},
                }))
            return True
        except Exception:
            return False

    # ──────────────────────────────────────────────────────────
    # Profile / header helpers
    # ──────────────────────────────────────────────────────────

    def refresh(self):
        self.profile.refresh_session_ids()
        if self.header_builder:
            self.header_builder.refresh_session_ids()

    def get_http(self) -> AsyncSession:
        return self.http

    def get_profile(self) -> BrowserProfile:
        return self.profile

    def get_header_builder(self):
        return self.header_builder