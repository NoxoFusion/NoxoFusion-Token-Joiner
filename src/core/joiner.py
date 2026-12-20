import os
import sys
import re
import json
import asyncio
import random
import logging
import time
import base64
import uuid
from typing import Optional, Dict, Any, Tuple

# Add parent directory to path for standalone execution
_current_dir = os.path.dirname(os.path.abspath(__file__))
_parent_dir = os.path.dirname(_current_dir)
if _parent_dir not in sys.path:
    sys.path.insert(0, _parent_dir)

from core.headers import HeaderBuilder
from core.utils import DiscordUtils
from core.fingerprints import BrowserProfile, BrowserProfileFactory, human_delay
from core.api import SessionWarmer, SciencePayload
from ui.color import NexusColor
from ui.gradient import GradientPrinter

# Configure module-level logger
logger = logging.getLogger(__name__)

# Module-level cache for x-context-properties (fetched once per run)
_context_cache = {
    "invite_code": None,
    "context_b64": None,
    "guild_id": None,
    "channel_id": None,
    "guild_name": None,
    "member_count": None,
    "error": None,
}
_context_lock = asyncio.Lock()


class JoinError(Exception):
    """Base exception for join-related errors."""
    pass


class CaptchaRequiredError(JoinError):
    """Raised when a captcha is required to complete the join."""
    def __init__(self, message: str, rqdata: str = None, rqtoken: str = None,
                 session_id: str = None, sitekey: str = None):
        super().__init__(message)
        self.rqdata = rqdata
        self.rqtoken = rqtoken
        self.session_id = session_id
        self.sitekey = sitekey


class InviteInvalidError(JoinError):
    """Raised when the invite code is invalid or expired."""
    pass


class RateLimitedError(JoinError):
    """Raised when rate limited by Discord."""
    def __init__(self, message: str, retry_after: float = None):
        super().__init__(message)
        self.retry_after = retry_after


class TokenUnverifiedError(JoinError):
    """Raised when the token needs email/phone verification."""
    pass


class TokenInvalidError(JoinError):
    """Raised when the token is invalid or expired (401)."""
    pass


class TokenFlaggedError(JoinError):
    """Raised when the token is flagged by Discord (10008 Unknown Message after captcha)."""
    pass


class MFARequiredError(JoinError):
    """Raised when MFA verification is required."""
    pass


class MinimumIntervalChecker:
    """
    Enforces minimum time interval between requests for the same key.
    Prevents spamming Discord too quickly.
    """
    
    def __init__(self, min_interval_ms: int = 1500):
        """
        Args:
            min_interval_ms: Minimum milliseconds between requests (default 1500ms)
        """
        self._last_call_times: Dict[str, float] = {}
        self._min_interval_ms = min_interval_ms

    def check(self, key: str) -> bool:
        """
        Check if enough time has passed since last call for this key.
        
        Args:
            key: Identifier for the request type (e.g., "join", "validate")
            
        Returns:
            True if OK to proceed, False if too fast
        """
        now = time.time() * 1000  # Convert to ms
        last_call = self._last_call_times.get(key, 0)

        if now - last_call < self._min_interval_ms:
            return False

        self._last_call_times[key] = now
        # Prevent unbounded growth: prune entries older than 10 minutes.
        if len(self._last_call_times) > 100:
            cutoff = now - 600_000
            self._last_call_times = {
                k: v for k, v in self._last_call_times.items() if v >= cutoff
            }
        return True
    
    def get_wait_time(self, key: str) -> float:
        """
        Get remaining wait time in seconds.
        
        Args:
            key: Identifier for the request type
            
        Returns:
            Seconds to wait (0 if OK to proceed)
        """
        now = time.time() * 1000
        last_call = self._last_call_times.get(key, 0)
        elapsed = now - last_call
        
        if elapsed >= self._min_interval_ms:
            return 0
        
        return (self._min_interval_ms - elapsed) / 1000


async def _fetch_context(session, invite_code: str, header_builder, fingerprint: str) -> Optional[str]:
    """
    Fetch x-context-properties for an invite code.
    Uses module-level cache — only fetches once per invite.
    Returns base64-encoded context string or None.
    """
    global _context_cache
    
    async with _context_lock:
        # Return cached if same invite
        if _context_cache["invite_code"] == invite_code and _context_cache["context_b64"]:
            return _context_cache["context_b64"]
        
        # Fetch fresh
        try:
            from core.utils import get_timeout
            url = f"https://discord.com/api/v9/invites/{invite_code}?inputValue={invite_code}&with_counts=true&with_expiration=true&with_permissions=true"
            headers = await header_builder.build(
                fp=fingerprint or "",
                context={"location": "Accept Invite Page"},
                referrer=f"https://discord.com/invite/{invite_code}"
            )
            response = await session.get(url, headers=headers, timeout=get_timeout(15))
            
            if response.status_code == 200:
                data = response.json()
                guild_id = data.get("guild", {}).get("id")
                channel_id = data.get("channel", {}).get("id")
                invite_type = data.get("type", 0)
                guild_name = data.get("guild", {}).get("name", "Unknown")
                member_count = data.get("approximate_member_count", 0)
                
                context_props = {
                    "location": "Join Guild",
                    "location_guild_id": str(guild_id),
                    "location_channel_id": str(channel_id),
                    "location_channel_type": int(invite_type) if str(invite_type).isdigit() else 0,
                }
                context_b64 = base64.b64encode(
                    json.dumps(context_props, separators=(",", ":")).encode()
                ).decode()
                
                _context_cache["invite_code"] = invite_code
                _context_cache["context_b64"] = context_b64
                _context_cache["guild_id"] = guild_id
                _context_cache["channel_id"] = channel_id
                _context_cache["guild_name"] = guild_name
                _context_cache["member_count"] = member_count
                _context_cache["error"] = None
                
                return context_b64
            else:
                _context_cache["error"] = f"HTTP {response.status_code}"
        except Exception as e:
            _context_cache["error"] = str(e)
        
        return None


class DiscordJoiner:
    """
    Handles joining Discord servers via invite links with captcha solving support.

    Features:
    - Invite link parsing and validation
    - Automatic captcha detection and solving (INTEGRATED - no server needed)
    - Retry logic with exponential backoff
    - Comprehensive error logging
    - Diverse browser fingerprints for flag evasion
    - Anti-detection timing patterns
    """

    # Discord hCaptcha sitekey for server joins
    HCAPTCHA_SITEKEY = "a9b5fb07-92ff-493f-86fe-352a2803b3df"

    # Global semaphore to limit captcha solving concurrency (max threads set in config, default 3)
    _captcha_semaphore = None
    
    # Cached solver instance
    _solver = None
    _solver_lock = asyncio.Lock()

    def __init__(self, session, token: str, proxy: str = None, custom_logger=None, 
                 config: dict = None, profile: BrowserProfile = None, session_id: str = None):
        """
        Initialize the Discord Joiner.

        Args:
            session: A curl_cffi AsyncSession
            token: Discord authorization token
            proxy: Optional proxy URL (e.g., "http://user:pass@ip:port")
            custom_logger: Optional custom logger instance
            config: Optional config dict (for captcha solver)
            profile: Optional BrowserProfile (if None, creates consistent profile for token)
            session_id: Optional session_id from WebSocket gateway
        """
        self.session = session
        self.token = token
        self.proxy = proxy
        self.log = custom_logger or logger
        self.config = config
        self.gateway_session_id = session_id  # From WebSocket IDENTIFY
        
        # Create or use provided browser profile
        # CRITICAL: Same token should always get same fingerprint profile
        if profile:
            self.profile = profile
        else:
            self.profile = BrowserProfileFactory.create_consistent_for_token(token)
        
        # Create header builder with profile
        self.header_builder = HeaderBuilder(session, self.profile, token)

        # State placeholders - will be populated by async init
        self.fingerprint = None
        self._dcfduid = None
        self._sdcfduid = None
        self._session_warmer = None
        self._science_tracker = None
        self._session_warmed = False
        self._min_interval = MinimumIntervalChecker(min_interval_ms=1500)

    async def initialize(self):
        """Perform asynchronous initialization of the joiner."""
        # Get fingerprint for requests using consistent profile
        dcfduid, sdcfduid = await DiscordUtils.fetch_cookies(self.session)
        self.fingerprint = await DiscordUtils.get_fingerprint(
            dcfduid, sdcfduid, self.session, 
            user_agent=self.profile.user_agent,
            profile=self.profile
        )
        
        # Store cookies for potential refresh
        self._dcfduid = dcfduid
        self._sdcfduid = sdcfduid
        
        # Get user_id from token for Client_UUID and SciencePayload
        try:
            from core.utils import get_timeout
            resp = await self.session.get(
                "https://discord.com/api/v9/users/@me",
                headers={"authorization": self.token, "user-agent": self.profile.user_agent},
                timeout=get_timeout(10)
            )
            if resp.status_code == 200:
                user_data = resp.json()
                user_id = user_data.get("id", "0")
                locale = user_data.get("locale", "en")
                self.profile.set_user_id(user_id)
            else:
                user_id = "0"
                locale = "en"
        except Exception:
            user_id = "0"
            locale = "en"
        
        # Initialize anti-detection components
        self._session_warmer = SessionWarmer(
            self.session, self.header_builder, self.token, self.fingerprint,
            logger=lambda m, level="info": self._log(m, level)
        )
        self._science_tracker = SciencePayload(
            self.session, self.token, self.profile,
            user_id=user_id, locale=locale,
            header_builder=self.header_builder,
            fp=self.fingerprint,
            # analytics_token lives on the gateway identity of the
            # DiscordSession wrapper, which may be attached later — resolve
            # lazily on every submit instead of a dead one-shot check.
            token_source=lambda: (
                self.wrapper_session.get_analytics_token()
                if getattr(self, "wrapper_session", None) is not None
                else None
            ),
        )
        
        # DEBUG: Log fingerprint details to verify consistency
        if self.log:
            self.log.info(f"[FINGERPRINT] Browser: {self.profile.browser_name} {self.profile.browser_version}")
            self.log.info(f"[FINGERPRINT] OS: {self.profile.os_name} {self.profile.os_version}")
            self.log.info(f"[FINGERPRINT] UA: {self.profile.user_agent[:60]}...")
            self.log.info(f"[FINGERPRINT] Fingerprint: {self.fingerprint}")
            self.log.info(f"[FINGERPRINT] Locale: {self.profile.locale}")
            self.log.info(f"[FINGERPRINT] Timezone: {self.profile.timezone}")
            self.log.info(f"[FINGERPRINT] Client_UUID: {self.profile.client_uuid[:20]}...")

    async def refresh_cookies(self):
        """Fetch fresh cookies and update fingerprint. Call before each join attempt."""
        try:
            dcfduid, sdcfduid = await DiscordUtils.fetch_cookies(self.session)
            if dcfduid and sdcfduid:
                fp = await DiscordUtils.get_fingerprint(
                    dcfduid, sdcfduid, self.session,
                    user_agent=self.profile.user_agent,
                    profile=self.profile
                )
                if fp:
                    self.fingerprint = fp
                    self._dcfduid = dcfduid
                    self._sdcfduid = sdcfduid
                    if self._science_tracker is not None:
                        self._science_tracker.fp = fp
                    return True
        except Exception as e:
            self._log(f"Cookie refresh failed: {e}", level="warning")
        return False

    async def warm_session(self, full: bool = False) -> bool:
        """
        Warm up the session by making realistic API calls.
        Sends science telemetry events after WebSocket READY.
        """
        if self._session_warmed:
            return True
        
        self._log(f"Warming session...", level="info")
        
        try:
            # analytics_token is resolved lazily inside SciencePayload.submit
            # via token_source.

            # Send science telemetry: reset + submit (simulates client load)
            self._science_tracker.reset()
            await self._science_tracker.submit()
            
            results = await self._session_warmer.warm(full=full)
            
            # Send presence update (online status)
            wrapper = getattr(self, "wrapper_session", None)
            if wrapper is not None:
                wrapper.send_presence("online")
            
            # Check if user endpoint succeeded
            user_result = results.get("user", {})
            if user_result.get("status") == "ok":
                user_data = user_result.get("data", {})
                username = user_data.get("username", "Unknown")
                self._log(f"Session warmed for {username}", level="success")
                self._session_warmed = True
                return True
            else:
                self._log(f"Session warmup partial: {results}", level="warning")
                self._session_warmed = True  # Mark as warmed even if partial
                return True
                
        except Exception as e:
            self._log(f"Session warmup failed: {e}", level="warning")
            return False

    async def warm_session_extended(self, duration: int = 90) -> bool:
        """
        Extended warmup: keeps WebSocket alive and makes random API calls
        for `duration` seconds. Simulates natural user browsing before join.
        """
        self._log(f"Extended warmup for {duration}s...", level="info")
        
        try:
            results = await self._session_warmer.warm_extended(duration=duration)
            calls = results.get("calls", 0)
            dur = results.get("duration", "?")
            self._log(f"Extended warmup done: {calls} API calls in {dur}", level="success")
            self._session_warmed = True
            return True
        except Exception as e:
            self._log(f"Extended warmup failed: {e}", level="warning")
            return False

    async def join_server_safe(
        self,
        invite: str,
        *,
        max_retries: int = 3,
        skip_captcha: bool = False,
        fast_mode: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        """New join flow using contracts.JoinAttemptContext + attempt_join_once.

        - 10008 returns immediately (no same-session retry, does NOT flag
          the token); the caller/pool decides cooldown/quarantine.
        - 401 / invalid session -> flags the token.
        - Captcha challenges get a fresh ctx + identity per attempt.
        - No fake session_id ever; only READY session_id is used.
        """
        from .contracts import (
            JoinAttemptContext, GatewayIdentity, CaptchaChallenge,
        )
        from .join_attempt import attempt_join_once, describe_failure
        from .session import DiscordSession

        invite_code = self._parse_invite_code(invite)

        # Build gateway identity from the wrapper session.
        gw = GatewayIdentity()
        cap_holder = None
        cap_key = None

        # If DiscordSession is available, pull session_id from there.
        http_session = self.session
        wrapper = getattr(self, "wrapper_session", None)
        if wrapper is not None and getattr(wrapper, "identity", None) is not None:
            gw.session_id = wrapper.identity.session_id
            gw.ws_connected = wrapper.is_websocket_enabled()

        last_outcome = None
        for attempt_idx in range(max_retries):
            ctx = JoinAttemptContext(
                invite_code=invite_code,
                gateway=gw,
                token=self.token,
                captcha=cap_holder,
                captcha_key=cap_key,
                fingerprint=self.fingerprint,
                attempt_index=attempt_idx,
            )
            try:
                outcome = await attempt_join_once(
                    session=http_session,
                    header_builder=self.header_builder,
                    fingerprint=self.fingerprint or "",
                    ctx=ctx,
                    fetch_context=not fast_mode,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._log(f"join_server_safe internal: {type(e).__name__}: {e}", level="error")
                return False, {"error": str(e), "kind": "internal_error"}

            if outcome.success:
                payload = outcome.to_dict()
                payload["guild"] = outcome.guild
                return True, payload

            # Structured failure telemetry (one line; no token/proxy
            # credentials, no error text). Skipped for a captcha_required
            # outcome that is being handled just below. Logging only —
            # retry/return behavior is unchanged.
            if outcome.kind.value != "captcha_required" or skip_captcha:
                fields = describe_failure(
                    outcome,
                    mode="safe",
                    attempt_index=attempt_idx,
                    proxy=self.proxy,
                    has_gateway=bool(gw.session_id),
                    used_captcha=bool(cap_key),
                )
                level = (
                    "warning"
                    if fields["kind"] in ("unknown_message_10008", "unknown")
                    else "debug"
                )
                self._log(
                    "join_failure " + " ".join(
                        f"{key}={value}" for key, value in fields.items()
                    ),
                    level=level,
                )

            # Captcha required -> try to solve, then loop again with fresh ctx.
            if outcome.kind.value == "captcha_required" and not skip_captcha:
                challenge = outcome.captcha_challenge
                if challenge is None:
                    return False, outcome.to_dict()
                try:
                    solve_result = await self._solve_captcha(
                        challenge.rqdata, challenge.rqtoken, challenge.session_id,
                        invite_url=f"https://discord.com/invite/{invite_code}",
                        invite_code=invite_code,
                        join_mode=(self.config or {}).get("join_mode", "curl_cffi"),
                        sitekey=challenge.sitekey,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    return False, {"error": f"captcha: {e}", "kind": "captcha_failed"}

                # Reject reused captcha key on next attempt to avoid 10008.
                cap_key = solve_result.get("captcha_key")
                cap_holder = CaptchaChallenge(
                    rqdata=challenge.rqdata,
                    rqtoken=solve_result.get("captcha_rqtoken") or challenge.rqtoken,
                    session_id=solve_result.get("captcha_session_id") or challenge.session_id,
                )
                # If browser joined successfully, return immediately.
                if solve_result.get("joined_from_browser") and not solve_result.get("join_error"):
                    return True, {
                        "guild": {"name": "Joined", "id": ""},
                        "used_captcha": True,
                        "joined_from_browser": True,
                        "kind": "ok",
                    }
                continue

            # Token fatal -> flag and stop.
            if outcome.flag_token:
                payload = outcome.to_dict()
                return False, payload

            # 10008 is a token+proxy anti-abuse signal: never retry in the
            # same session/proxy. Return immediately and let the caller
            # (ProxyPool) decide cooldown/quarantine.
            if outcome.kind.value == "unknown_message_10008":
                return False, outcome.to_dict()

            if outcome.should_retry and attempt_idx < max_retries - 1:
                if outcome.retry_after:
                    await asyncio.sleep(min(outcome.retry_after, 10) + random.uniform(0.5, 2))
                else:
                    await asyncio.sleep(random.uniform(2, 4))
                continue

            last_outcome = outcome
            break

        if last_outcome is None:
            last_outcome = type("O", (), {
                "kind": type("K", (), {"value": "unknown"})(),
                "to_dict": lambda self_: {"error": "no outcome", "kind": "unknown"},
            })()
        return False, last_outcome.to_dict() if hasattr(last_outcome, "to_dict") else {
            "error": str(last_outcome),
            "kind": "unknown",
        }

    async def _refresh_session(self):
        """Refresh cookies and fingerprint when an unknown error occurs."""
        self._log(f"{NexusColor.YELLOW}Refreshing cookies/session...", level="info")
        try:
            # Human-like delay before refresh
            await asyncio.sleep(human_delay(500, 1500))
            
            # Clear stale cookies before fetching new ones
            self.session.cookies.clear()
            dcfduid, sdcfduid = await DiscordUtils.fetch_cookies(self.session)
            fp = await DiscordUtils.get_fingerprint(
                dcfduid, sdcfduid, self.session, 
                user_agent=self.profile.user_agent,
                profile=self.profile
            )
            if fp:
                self.fingerprint = fp
                self._dcfduid = dcfduid
                self._sdcfduid = sdcfduid
            
            # Clear stale context cache — next _attempt_join will re-fetch with fresh session
            _context_cache["invite_code"] = None
                
            self._log(f"{NexusColor.GREEN}Session refreshed successfully", level="success")
        except Exception as e:
            self._log(f"{NexusColor.RED}Failed to refresh session: {e}", level="error")

    @classmethod
    async def _get_solver(cls, config: dict = None):
        """Get or create a cached solver instance."""
        async with cls._solver_lock:
            if cls._solver is None:
                from solver.captcha import HCaptchaSolver
                cls._solver = HCaptchaSolver(config)
            return cls._solver

    def _log(self, message: str, level: str = "info"):
        """Log a message with gradient formatting based on level."""
        clean_msg = re.sub(r'\033\[[0-9;]*m', '', message)

        themes = {
            "info": ("#03f8fc", "#7903ff"),
            "success": ("#44ff00", "#03f8fc"),
            "warning": ("#fcf803", "#ff00aa"),
            "error": ("#ff001e", "#7903ff"),
            "captcha": ("#7903ff", "#ff00aa"),
        }

        start_c, end_c = themes.get(level.lower(), themes["info"])

        prefix = f"{NexusColor.LIGHTBLUE}▶ {NexusColor.RESET}"
        GradientPrinter.gradient_print(
            input_text=clean_msg,
            start_color=start_c,
            end_color=end_c,
            prefix=prefix
        )

    def _safe_json(self, response) -> Dict[str, Any]:
        """Safely parse JSON from a response."""
        try:
            return response.json()
        except (ValueError, json.JSONDecodeError):
            status = response.status_code
            text_snippet = response.text[:100].replace('\n', ' ') if hasattr(response, 'text') else "N/A"
            raise JoinError(f"API error: {status} (Not JSON). Response: {text_snippet}...")

    def _parse_invite_code(self, invite: str) -> str:
        """Extract invite code from various invite link formats."""
        if not invite:
            raise InviteInvalidError("Invite code cannot be empty")

        invite = invite.strip()

        prefixes = [
            "https://discord.gg/",
            "http://discord.gg/",
            "discord.gg/",
            "https://discord.com/invite/",
            "http://discord.com/invite/",
            "discord.com/invite/",
        ]

        for prefix in prefixes:
            if invite.lower().startswith(prefix.lower()):
                invite = invite[len(prefix):]
                break

        invite = invite.split('/')[0].split('?')[0]

        if not invite or len(invite) < 2:
            raise InviteInvalidError(f"Invalid invite code format: {invite}")

        return invite

    async def _build_headers(self, context: dict = None, referrer: str = None) -> Dict[str, str]:
        """Build headers for Discord API requests."""
        headers = await self.header_builder.build(
            fp=self.fingerprint or "",
            context=context,
            referrer=referrer or "https://discord.com/"
        )
        headers["authorization"] = self.token
        return headers

    async def _solve_captcha(self, rqdata: str, rqtoken: str, session_id: str,
                       invite_url: str = None, invite_code: str = None,
                       join_mode: str = "curl_cffi", sitekey: str = None) -> Dict[str, Any]:
        """
        Solve a captcha using the INTEGRATED solver and make JOIN request from browser.
        """
        self._log(f"Captcha detected, waiting for browser slot...", level="captcha")

        # ANTI-DETECTION: Send captcha science events (matches TDLib format)
        try:
            self._science_tracker.add('open_modal', {"type": "Guild Join Captcha"})
            self._science_tracker.add('captcha_modal', {"type": "Captcha Modal"})
            self._science_tracker.add('captcha_event', {
                "captcha_event_name": "initial-load",
                "captcha_flow_key": uuid.uuid4().hex,
                "captcha_service": "hcaptcha",
            })
            await self._science_tracker.submit()
        except Exception:
            pass

        try:
            # Lazy initialize semaphore based on config
            if self.__class__._captcha_semaphore is None:
                cfg_limit = 3 # Default to 3 to prevent RAM/CPU overload
                if self.config:
                    cfg_config = self.config.get("solver", {})
                    if cfg_config:
                        cfg_limit = cfg_config.get("max_concurrent_captchas", 3)

                self.__class__._captcha_semaphore = asyncio.Semaphore(cfg_limit)

            async with self.__class__._captcha_semaphore:
                self._log(f"Slot acquired! Invoking integrated browser solver...", level="captcha")
                solver = await self._get_solver(self.config)

                from core.headers import get_cached_build_number
                real_build_number = await get_cached_build_number(proxy=self.proxy)
                
                # Generate exact super properties from curl phase to pass to browser
                super_properties_b64 = await self.header_builder._super_properties(
                    referrer="",
                    referrer_current=f"https://discord.com/invite/{invite_code}",
                    referring_domain_current="discord.com"
                )

                start_time = time.time()
                result = await solver.solve_async(
                    url=invite_url or "https://discord.com/channels/@me",
                    sitekey=sitekey or self.HCAPTCHA_SITEKEY,
                    rqdata=rqdata,
                    proxy=self.proxy,
                    locale=self.profile.locale,
                    timezone=self.profile.timezone,
                    token=self.token,
                    invite_code=invite_code,
                    make_join_request=(join_mode == "browser"),
                    rqtoken=rqtoken,
                    session_id=session_id,
                    build_number=real_build_number,
                    os_hint=self.profile.os_name,
                    user_agent=self.profile.user_agent,
                    client_uuid=self.profile.client_uuid,
                    client_launch_id=self.profile.client_launch_id,
                    launch_signature=self.profile.launch_signature,
                    client_heartbeat_session_id=self.profile.heartbeat_session_id,
                    super_properties_b64=super_properties_b64,
                    pre_fingerprint=self.fingerprint,
                    cookies=self.session.cookies.get_dict(),
                    profile=self.profile,
                )

                solve_time = time.time() - start_time
                if result.get("status") == "success":
                    captcha_key = result.get("uuid")
                    self._log(f"Captcha solved in {solve_time:.1f}s! Key: {captcha_key[:10]}...", level="captcha")

                    return {
                        "captcha_key": captcha_key,
                        "captcha_rqtoken": result.get("rqtoken") or rqtoken,
                        "captcha_session_id": result.get("session_id") or session_id,
                        "joined_from_browser": result.get("joined_from_browser", False),
                        "join_error": result.get("join_error"),
                    }
                else:
                    error_msg = result.get("message", "Unknown captcha error")
                    raise JoinError(f"Captcha solving failed: {error_msg}")

        except Exception as e:
            if isinstance(e, JoinError):
                raise
            raise JoinError(f"Captcha error: {e}")

    async def _attempt_join(self, invite_code: str, captcha_key: str = None,
                      captcha_rqtoken: str = None, captcha_session_id: str = None) -> Dict[str, Any]:
        """Attempt to join a server with optional captcha solution."""
        self._log(f"_attempt_join START: {invite_code}", level="info")

        # Use cached context if available, otherwise fetch
        self._log(f"Fetching context for {invite_code}...", level="info")
        context_b64 = await _fetch_context(
            self.session, invite_code, self.header_builder, self.fingerprint
        )
        self._log(f"Context fetched: {'OK' if context_b64 else 'None'}", level="info")
        
        invite_url = f"https://discord.com/invite/{invite_code}"
        referrer = invite_url

        # Build headers with cached context
        context = None
        if context_b64:
            # Use raw context for header builder
            context = {"location": "Join Guild"}
        else:
            # Fallback to simple context
            context = {"location": "Accept Invite Page"}

        headers = await self._build_headers(context=context, referrer=referrer)
        
        # Override x-context-properties with cached value if available
        if context_b64:
            headers["x-context-properties"] = context_b64

        # FIX: When using captcha, body session_id must match header
        # x-captcha-session-id (browser's session) to avoid 10008 "Unknown Message".
        # Default: use curl_cffi's gateway session_id.
        body_session_id = self.gateway_session_id

        if captcha_key:
            headers["x-captcha-key"] = captcha_key
            if captcha_rqtoken:
                headers["x-captcha-rqtoken"] = captcha_rqtoken
            if captcha_session_id:
                headers["x-captcha-session-id"] = captcha_session_id
                body_session_id = captcha_session_id  # ← FIX: sync body with header

        # Inject gateway session_id (proves active WebSocket connection)
        if self.gateway_session_id:
            headers["x-discord-session-id"] = self.gateway_session_id

        # TDLib sends session_id in POST body (must match x-captcha-session-id)
        payload = {"session_id": body_session_id} if body_session_id else {}

        try:
            from .utils import get_timeout
            # Minimum interval check
            if not self._min_interval.check("join"):
                wait_time = self._min_interval.get_wait_time("join")
                self._log(f"{NexusColor.YELLOW}Minimum interval: waiting {wait_time:.1f}s...")
                await asyncio.sleep(wait_time)

            url = f"https://discord.com/api/v9/invites/{invite_code}"
            # Simulate human reading invite preview before accepting
            await asyncio.sleep(human_delay(800, 2500))
            self._log(f"POSTing join request to /invites/{invite_code} (timeout 30s)...", level="info")
            response = await self.session.post(url, headers=headers, json=payload, timeout=get_timeout(30))
            self._log(f"Join response: HTTP {response.status_code}", level="info")

            # 4.1: Detect Cloudflare block (IP rate-limited / bot challenge)
            from core.utils import is_cloudflare_block
            if is_cloudflare_block(response):
                raise JoinError(
                    "Cloudflare blocked the request (HTTP 403/503 + cf-ray). "
                    "IP may be rate-limited or flagged. Try proxy or wait 15-60 min."
                )

            data = self._safe_json(response)

            if "captcha_key" in data or data.get("captcha_required"):
                raise CaptchaRequiredError(
                    "Captcha required to join server",
                    rqdata=data.get("captcha_rqdata"),
                    rqtoken=data.get("captcha_rqtoken"),
                    session_id=data.get("captcha_session_id"),
                    sitekey=data.get("captcha_sitekey"),
                )

            if data.get("mfa"):
                raise MFARequiredError("MFA verification required for this account")

            if response.status_code == 429:
                # Dual-source: Read from JSON body FIRST, fallback to header
                retry_after = data.get("retry_after")
                if not retry_after:
                    header_val = response.headers.get("Retry-After")
                    if header_val:
                        try:
                            retry_after = float(header_val)
                        except (ValueError, TypeError):
                            retry_after = None
                
                if not retry_after:
                    retry_after = 5
                
                # Cap max 10s (like TokenAutoJoiner)
                retry_after = min(retry_after, 10)
                
                raise RateLimitedError(f"Rate limited", retry_after=retry_after)

            if response.status_code < 400:
                return data

            # Handle errors
            error_message = data.get("message", "Unknown error")
            code = data.get("code")

            if response.status_code == 401:
                raise TokenInvalidError(f"Token invalid/expired: {error_message}")

            if code == 10008:
                raise JoinError(f"Discord 10008: {error_message} | response: {json.dumps(data)[:300]}")

            if response.status_code == 403:
                msg_lower = error_message.lower()
                if "verify" in msg_lower or code == 40002:
                    raise TokenUnverifiedError(f"Token needs verification: {error_message}")
                raise JoinError(f"Access denied (403): {error_message}")

            if code == 10006:
                raise InviteInvalidError("Invite is invalid or expired")
            elif code == 30001:
                raise JoinError(f"Maximum number of guilds reached | raw={json.dumps(data)[:300]}")
            else:
                response_summary = f"code={code}" if code else ""
                if "errors" in data:
                    response_summary += f" errors={json.dumps(data['errors'])[:200]}"
                raise JoinError(f"Join failed ({response.status_code}): {error_message} | {response_summary} | raw={json.dumps(data)[:300]}")

        except Exception as e:
            if isinstance(e, (CaptchaRequiredError, RateLimitedError, InviteInvalidError, JoinError)):
                raise
            self._log(f"{NexusColor.RED}Network error during join: {e}")
            raise JoinError(f"Network error: {e}")

    async def join_server(self, invite: str, max_retries: int = 3,
                    solve_captcha: bool = True, skip_captcha: bool = False,
                    warm_session: bool = True, realistic_flow: bool = True,
                    fast_mode: bool = False) -> Tuple[bool, Dict[str, Any]]:
        """
        Join a Discord server via invite link.
        
        Args:
            fast_mode: Currently informational only. The skip-GET behavior is
                implemented in join_server_safe (fetch_context=not fast_mode);
                this method does not act on it.
        """
        invite_code = self._parse_invite_code(invite)
        self._log(f"join_server START: invite={invite_code} fast_mode={fast_mode}", level="info")
        captcha_key = None
        captcha_rqtoken = None
        captcha_session_id = None
        captcha_solves_count = 0
        last_error = None
        _last_response = None  # Track full JoinError string for debugging
        join_mode = self.config.get("join_mode", "curl_cffi") if self.config else "curl_cffi"
        
        # Session warmup from curl_cffi establishes a Chrome fingerprint.
        # When captcha is required the browser-side join uses Firefox,
        # creating a mismatch that Discord flags (10008).
        # Skip curl_cffi warmup — the browser will do its own warmup
        # with a consistent Firefox fingerprint before the join request.
        if warm_session and not self._session_warmed:
            await self.warm_session(full=False)

        # ANTI-DETECTION: Send science events before join (simulates real client UI flow)
        # Matches TelementryDiscordLib join_guild() exactly
        science = self._science_tracker

        # BATCH 1: User opens "Create/Join Server" modal landing
        science.add('impression_guild_add_landing', {
            "impression_type": "modal",
            "impression_group": "guild_add_flow",
            "location_section": "impression_guild_add_landing",
            "location_stack": [],
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        science.add('impression_modal_root_legacy', {
            "impression_type": "page",
            "variant": "CreateGuildModal",
            "location": "impression_modal_root_legacy",
            "location_page": "impression_modal_root_legacy",
            "location_section": "impression_guild_add_landing",
            "client_app_state": "focused",
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        science.add('nuo_transition', {
            "flow_type": "create_guild",
            "from_step": "join_guild",
            "to_step": "guild_templates",
            "seconds_on_from_step": 0,
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        science.add('open_modal', {
            "type": "Create Guild Templates",
            "location": "Guild List",
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        await science.submit()

        # BATCH 2: Reset + submit empty batch (TDLib does this between modal steps)
        science.reset()
        await science.submit()

        # BATCH 3: User clicks "Join Guild" tab
        science.add('impression_guild_add_join', {
            "impression_type": "modal",
            "impression_group": "guild_add_flow",
            "location_stack": [],
            "location_section": "impression_guild_add_join",
            "client_performance_memory": 0,
            "accessibility_features": 524544,
            "rendered_locale": science.locale,
            "uptime_app": 4,
            "client_rtc_state": "DISCONNECTED",
            "client_app_state": "focused",
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        science.add('nuo_transition', {
            "flow_type": "create_guild",
            "from_step": "guild_templates",
            "to_step": "join_guild",
            "seconds_on_from_step": 0.641,
            "client_performance_memory": 0,
            "accessibility_features": 524544,
            "rendered_locale": science.locale,
            "uptime_app": 4,
            "client_rtc_state": "DISCONNECTED",
            "client_app_state": "focused",
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        science.add('open_modal', {
            "type": "Join Guild",
            "location": "Guild List",
            "client_performance_memory": 0,
            "accessibility_features": 524544,
            "rendered_locale": science.locale,
            "uptime_app": 4,
            "client_rtc_state": "DISCONNECTED",
            "client_app_state": "focused",
            "client_viewport_width": 1280,
            "client_viewport_height": 720,
        })
        science.add('invite_opened', {"invite_code": invite_code})
        await science.submit()

        self._log(f"Science events done, starting {max_retries} attempts", level="info")

        for attempt in range(max_retries):
            try:
                self._log(f"Attempt {attempt+1}/{max_retries}: calling _attempt_join", level="info")
                if attempt > 0:
                    if captcha_solves_count > 0:
                        delay = random.uniform(0.8, 2.5)
                        await asyncio.sleep(delay)
                    else:
                        delay = (2 ** attempt) + random.uniform(0.5, 2)
                        await asyncio.sleep(delay)

                result = await self._attempt_join(
                    invite_code,
                    captcha_key=captcha_key,
                    captcha_rqtoken=captcha_rqtoken,
                    captcha_session_id=captcha_session_id,
                )

                guild_name = result.get("guild", {}).get("name", _context_cache.get("guild_name", "Unknown"))
                guild_id = result.get("guild", {}).get("id") or _context_cache.get("guild_id")

                # ANTI-DETECTION: Send science events after successful join
                try:
                    science.add('invite_accepted', {"invite_code": invite_code, "guild_id": guild_id})
                    if guild_id:
                        science.add('guild_viewed', {"guild_id": guild_id})
                    await science.submit()
                except Exception:
                    pass
                
                self._log(f"Successfully joined server: {guild_name}", level="success")
                result["_used_captcha"] = captcha_solves_count > 0
                
                # Browse the newly joined guild (read messages)
                if guild_id:
                    try:
                        await asyncio.sleep(human_delay(1000, 3000))
                        await self._session_warmer.browse_guild()
                    except Exception:
                        pass
                
                return True, result

            except CaptchaRequiredError as e:
                if captcha_solves_count >= 3:
                    self._log(f"{NexusColor.RED}Captcha required 3 times — skipping invite (possible anti-bot)", level="error")
                    return False, {"error": "Captcha required 3 times", "_is_captcha": True, "_captcha_limit": True}

                if skip_captcha:
                    return False, {"error": "Captcha required", "_is_captcha": True}

                try:
                    solve_result = await self._solve_captcha(
                        e.rqdata, e.rqtoken, e.session_id,
                        invite_url=f"https://discord.com/invite/{invite_code}",
                        invite_code=invite_code,
                        join_mode=join_mode,
                        sitekey=e.sitekey,
                    )

                    captcha_solves_count += 1

                    captcha_key = solve_result.get("captcha_key")
                    captcha_rqtoken = solve_result.get("captcha_rqtoken", e.rqtoken)
                    captcha_session_id = solve_result.get("captcha_session_id", e.session_id)
                    
                    if not captcha_key:
                        return False, {"error": "No captcha key returned", "_is_captcha": True}
                    
                    # Browser đã tự join — kiểm tra kết quả
                    if solve_result.get("joined_from_browser"):
                        join_error = solve_result.get("join_error")
                        if not join_error:
                            # Browser join succeeded — persist cookies back to curl session
                            new_cookies = solve_result.get("cookies", {})
                            if new_cookies:
                                for name, value in new_cookies.items():
                                    self.session.cookies.set(name, value, domain=".discord.com")
                            self._log(f"Joined via browser (consistent fingerprint)", level="success")
                            return True, {"guild": {"name": "Joined", "id": ""}, "_used_captcha": True, "_joined_from_browser": True}
                        else:
                            # Browser join failed — DO NOT fallback to curl_cffi (prevents 10008)
                            self._log(f"Browser join failed: {join_error}", level="error")
                            return False, {"error": str(join_error), "_is_captcha": True, "_browser_join_failed": True}
                    
                    # curl_cffi mode
                    self._log(f"Captcha solved! Retrying with curl_cffi (matched TLS)...", level="captcha")
                    continue  # Retry the loop with captcha key set
                    
                except JoinError as solve_error:
                    return False, {"error": str(solve_error), "_is_captcha": True}

            except RateLimitedError as e:
                if captcha_solves_count > 0:
                    return False, {"error": str(e), "_is_ratelimit": True, "_after_captcha": True}

                if attempt < max_retries - 1:
                    base_wait = e.retry_after or 5
                    wait_time = min(base_wait + random.uniform(0.5, 2), 12)  # Cap total 12s
                    self._log(f"{NexusColor.YELLOW}Rate limited, waiting {wait_time:.1f}s (retry_after={base_wait:.1f})...")
                    await asyncio.sleep(wait_time)
                    continue
                return False, {"error": str(e), "_is_ratelimit": True}

            except TokenUnverifiedError as e:
                return False, {"error": str(e), "_is_unverified": True, "_is_403": True}

            except TokenInvalidError as e:
                self._log(f"{NexusColor.RED}Token is invalid/expired")
                return False, {"error": str(e), "_is_invalid": True}

            except TokenFlaggedError as e:
                # This should no longer be triggered by 10008 (now raises JoinError)
                self._log(f"{NexusColor.RED}Token flagged by Discord anti-bot - skipping")
                return False, {"error": str(e), "_is_flagged": True}

            except InviteInvalidError as e:
                return False, {"error": str(e), "_is_invite_invalid": True}

            except MFARequiredError as e:
                self._log(f"{NexusColor.YELLOW}MFA required: {e}")
                return False, {"error": str(e), "_is_mfa": True}

            except JoinError as e:
                error_str = str(e)
                _last_response = error_str  # Always save full response

                # 10008 = token+proxy anti-abuse signal: never retry in the
                # same session (mirrors join_server_safe). Return at once so
                # the caller/pool decides cooldown/quarantine.
                if "10008" in error_str:
                    self._log(f"{NexusColor.YELLOW}Discord 10008 — giving up this session (no retry)", level="warning")
                    return False, {"error": error_str, "_is_10008": True, "_raw_response": error_str, "_used_captcha": captcha_solves_count > 0}

                if "unknown" in error_str.lower():
                    self._log(f"[DEBUG-UNKNOWN] Full response: {error_str[:300]}", level="debug")
                    if captcha_solves_count > 0:
                        self._log(f"{NexusColor.RED}Unknown error after captcha — retrying once with fresh context...", level="error")
                        await self._refresh_session()
                        _context_cache["invite_code"] = None
                        await asyncio.sleep(random.uniform(2, 4))
                        continue  # Retry 1 time
                    
                    self._log(f"{NexusColor.YELLOW}Unknown error detected, refreshing session...", level="warning")
                    await self._refresh_session()
                    _context_cache["invite_code"] = None
                    await asyncio.sleep(random.uniform(2, 4))
                    continue
                
                if captcha_solves_count > 0:
                    self._log(f"{NexusColor.RED}Join failed after captcha solve: {e}. Not retrying to prevent ban.")
                    return False, {"error": error_str, "_used_captcha": True, "_raw_response": error_str}

                last_error = e
                _last_response = error_str
                self._log(f"{NexusColor.RED}Join attempt {attempt + 1} failed: {e}")

            except Exception as e:
                self._log(f"Error during join: {e}", level="error")
                return False, {"error": str(e)}

        # Use _last_response if last_error is None (all retries hit continue)
        error_msg = _last_response if _last_response else (str(last_error) if last_error else "Unknown error")
        error_lower = error_msg.lower()
        is_unverified = "verify" in error_lower or "40002" in error_msg
        is_10008 = "10008" in error_msg
        is_ratelimit = "429" in error_msg or "rate limit" in error_lower
        is_captcha = "captcha" in error_lower
        is_flagged = "flagged" in error_lower or "banned" in error_lower
        is_network = "network" in error_lower or "timeout" in error_lower or "connect" in error_lower
        
        self._log(f"[DEBUG-FAILURE] last_error={last_error}, _last_response={_last_response[:200] if _last_response else 'None'}", level="debug")
        
        # SECURITY: Detailed failure summary
        failure_context = {
            "error": error_msg,
            "_is_403": "403" in error_msg,
            "_is_unverified": is_unverified,
            "_is_10008": is_10008,
            "_is_ratelimit": is_ratelimit,
            "_is_captcha": is_captcha,
            "_is_flagged": is_flagged,
            "_is_network": is_network,
            "_raw_response": error_msg,  # Full error for logging
            "_captcha_attempted": captcha_solves_count > 0,
            "_captcha_count": captcha_solves_count,
            "_attempts": max_retries,
        }
        
        self._log(f"{NexusColor.RED}Failed to join server after {max_retries} attempts: {error_msg}")
        if captcha_solves_count > 0:
            self._log(f"[FAILURE-SUMMARY] Captcha was used {captcha_solves_count} time(s) before failure", level="error")
        
        return False, failure_context
