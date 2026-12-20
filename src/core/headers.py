import json
import asyncio
import time
import base64
from typing import Optional

from .utils import DiscordUtils, reset_build_cache
from .fingerprints import BrowserProfile, BrowserProfileFactory, language_list


# ==================== BUILD NUMBER CACHE ====================
# Global cache to avoid repeated requests

_build_number_cache = {
    "value": None,
    "timestamp": 0,
    "lock": asyncio.Lock(),
    "ttl": 3600,  # Cache for 1 hour
}


async def get_cached_build_number(proxy: str = None) -> int:
    """Get Discord build number with caching."""
    async with _build_number_cache["lock"]:
        now = time.time()
        
        # Return cached value if still valid
        if (_build_number_cache["value"] is not None and 
            now - _build_number_cache["timestamp"] < _build_number_cache["ttl"]):
            return _build_number_cache["value"]
        
        # Fetch new value
        build = await DiscordUtils.get_web(use_cache=True, proxy=proxy)
        if build > 0:
            _build_number_cache["value"] = build
            _build_number_cache["timestamp"] = now
        
        return build if build > 0 else 667580  # Fallback build number


async def force_refresh_build_number(proxy: str = None) -> int:
    """Force refresh build number (bypass cache). Use on 10008 errors."""
    async with _build_number_cache["lock"]:
        _build_number_cache["value"] = None
        _build_number_cache["timestamp"] = 0

    # Also clear the utils-level web cache; otherwise get_web(use_cache=True)
    # can serve a stale build number for up to an hour (no network fetch).
    await reset_build_cache()

    # Fetch fresh
    build = await get_cached_build_number(proxy=proxy)
    return build


class HeaderBuilder:
    """
    Builds Discord API request headers with realistic Chrome fingerprints.
    
    Features:
    - Chrome browser profiles (133-136)
    - Consistent fingerprints per token
    - Client Hints (sec-ch-ua) for Chrome
    - Cached build numbers
    - Anti-detection header ordering
    """
    
    def __init__(self, session, profile: BrowserProfile = None, token: str = None):
        """
        Initialize HeaderBuilder.
        
        Args:
            session: curl_cffi AsyncSession
            profile: Optional BrowserProfile (if None, creates random or token-consistent)
            token: Optional token to create consistent fingerprint for
        """
        self.session = session
        self._cookie_cache: dict = {}
        
        # Create or use provided profile
        if profile:
            self.profile = profile
        elif token:
            # Create consistent profile for this token
            self.profile = BrowserProfileFactory.create_consistent_for_token(token)
        else:
            # Random profile
            self.profile = BrowserProfileFactory.create_random(prefer_common=True)
        
        # Shortcuts for compatibility
        self.user_agent = self.profile.user_agent
        self.locale = self.profile.locale
        self.timezone = self.profile.timezone

    def refresh_session_ids(self):
        """
        Regenerate session IDs after captcha solve.
        Discord expects new session IDs when browser context changes.
        """
        self.profile.refresh_session_ids()

    def _session_proxy(self) -> Optional[str]:
        """Return the HTTPS proxy configured on the underlying session, if any."""
        return (getattr(self.session, "proxies", None) or {}).get("https")

    async def _super_properties(self, referrer: str = "https://discord.com/", referrer_current: str = "", referring_domain_current: str = "") -> str:
        """Generate base64-encoded x-super-properties."""
        build_number = await get_cached_build_number(proxy=self._session_proxy())
        payload = self.profile.to_super_properties(build_number, referrer, referrer_current, referring_domain_current)
        
        raw = json.dumps(payload, separators=(",", ":")).encode()
        return base64.b64encode(raw).decode()

    def _context_properties(self, context: dict) -> str:
        """Generate base64-encoded x-context-properties."""
        return base64.b64encode(json.dumps(context, separators=(",", ":")).encode()).decode()

    async def build(
        self,
        fp: str,
        *,
        context: Optional[dict] = None,
        referrer: str = "https://discord.com/",
    ) -> dict[str, str]:
        """
        Build complete headers for Discord API requests.
        
        Args:
            fp: Discord fingerprint
            context: Optional context properties
            referrer: Referrer URL
            
        Returns:
            Headers dictionary with proper ordering
        """
        profile = self.profile
        
        # Build accept-language from the single language_list source.
        # First tag has no q, following tags get q=0.9, 0.8, 0.7 ...
        langs = language_list(profile.locale)
        if len(langs) == 1:
            # Bare tag ("en"): keep the historical "<tag>,<tag>;q=0.9" shape.
            accept_language = f"{langs[0]},{langs[0]};q=0.9"
        else:
            accept_language = ",".join(
                [langs[0]]
                + [
                    f"{tag};q={0.9 - i * 0.1:.1f}"
                    for i, tag in enumerate(langs[1:])
                ]
            )
        
        # Base headers (ordered to match real browser)
        headers = {
            "accept": "*/*",
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": accept_language,
            "content-type": "application/json",
            "origin": "https://discord.com",
            "referer": referrer,
        }
        
        # Add Chrome/Edge Client Hints if applicable
        if profile.sec_ch_ua:
            headers["sec-ch-ua"] = profile.sec_ch_ua
            headers["sec-ch-ua-mobile"] = profile.sec_ch_ua_mobile
            headers["sec-ch-ua-platform"] = profile.sec_ch_ua_platform
        
        # Security headers
        headers["sec-fetch-dest"] = "empty"
        headers["sec-fetch-mode"] = "cors"
        headers["sec-fetch-site"] = "same-origin"
        
        # User agent
        headers["user-agent"] = profile.user_agent
        
        # Discord-specific headers
        headers["x-debug-options"] = "bugReporterEnabled"
        headers["x-discord-locale"] = profile.locale
        headers["x-discord-timezone"] = profile.timezone
        headers["x-fingerprint"] = fp
        headers["x-super-properties"] = await self._super_properties(referrer)
        headers["priority"] = "u=1, i"
        
        # Context properties if provided
        if context:
            headers["x-context-properties"] = self._context_properties(context)
        
        return headers
