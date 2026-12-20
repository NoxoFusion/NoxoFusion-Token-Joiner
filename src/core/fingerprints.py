"""
Advanced Browser Fingerprint Generator

Provides diverse, realistic Chrome browser fingerprints to evade detection.
Each profile includes consistent:
- User-Agent strings (Chrome 146, pinned to CloakBrowser's bundled Chromium)
- TLS fingerprint (curl_cffi impersonate matched to Chrome version)
- Locales and timezones
- Hardware specs
- Client hints (sec-ch-ua)
- Discord Client_UUID (24-byte base64 format, like discum)
"""

import random
import uuid
import struct
import base64
import hashlib
import logging
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any

try:
    from browserforge.fingerprints import FingerprintGenerator as BrowserForgeGenerator
    BROWSERFORGE_AVAILABLE = True
except ImportError:
    BROWSERFORGE_AVAILABLE = False


# ==================== DISCORD CLIENT UUID ====================
# Generates Discord's internal 24-byte base64 client UUID (from discum)

class Client_UUID:
    """
    Generates Discord's internal 24-byte base64 client UUID.
    Format: userID(8 bytes) + randomPrefix(4 bytes) + creationTime(8 bytes) + eventNum(4 bytes)
    """
    __slots__ = ['userID', 'randomPrefix', 'creationTime', 'UUID']

    def __init__(self, userID, creationTime="now"):
        self.userID = int(userID)
        num = int(4294967296 * random.random())
        self.randomPrefix = num if num <= 2147483647 else num - 4294967296
        self.creationTime = int(time.mktime(datetime.now().timetuple()) * 1000) if creationTime == "now" else creationTime
        self.UUID = ""

    def calculate(self, event_sequence_number, userID="default"):
        if userID == "default":
            userID = self.userID
        else:
            userID = int(userID)

        buf = bytearray(struct.pack('24x'))
        buf[0:4] = struct.pack("<i", userID % 4294967296 if userID % 4294967296 <= 2147483647 else userID % 4294967296 - 4294967296)
        buf[4:8] = struct.pack("<i", userID >> 32 if (userID >> 32) <= 2147483647 else (userID >> 32) - 4294967296)
        buf[8:12] = struct.pack("<i", self.randomPrefix)
        buf[12:16] = struct.pack("<i", self.creationTime % 4294967296 if self.creationTime % 4294967296 <= 2147483647 else self.creationTime % 4294967296 - 4294967296)
        buf[16:20] = struct.pack("<i", self.creationTime >> 32 if (self.creationTime >> 32) <= 2147483647 else (self.creationTime >> 32) - 4294967296)
        buf[20:24] = struct.pack("<i", event_sequence_number if event_sequence_number <= 2147483647 else event_sequence_number - 4294967296)

        self.UUID = base64.b64encode(buf).decode('ascii')
        return self.UUID

    def refresh(self, event_sequence_number):
        num = int(4294967296 * random.random())
        self.randomPrefix = num if num <= 2147483647 else num - 4294967296
        self.creationTime = int(time.mktime(datetime.now().timetuple()) * 1000)
        return self.calculate(event_sequence_number=event_sequence_number, userID="default")

    @staticmethod
    def parse(client_uuid):
        decoded_client_uuid = base64.b64decode(client_uuid)
        unpacked = []
        for i in range(6):
            unpacked.append(struct.unpack('<i', decoded_client_uuid[4*i:4*i+4])[0])
        UUIDdata = {}
        userIDguess = ((unpacked[1] if unpacked[1] >= 0 else unpacked[1] + 4294967296) << 32) + (unpacked[0] if unpacked[0] >= 0 else unpacked[0] + 4294967296)
        UUIDdata['userID'] = str(userIDguess)
        UUIDdata['randomPrefix'] = unpacked[2] if unpacked[2] >= 0 else unpacked[2] + 4294967296
        creationTimeGuess = ((unpacked[4] if unpacked[4] >= 0 else unpacked[4] + 4294967296) << 32) + (unpacked[3] if unpacked[3] >= 0 else unpacked[3] + 4294967296)
        UUIDdata['creationTime'] = creationTimeGuess
        UUIDdata['eventNum'] = unpacked[5] if unpacked[5] >= 0 else unpacked[5] + 4294967296
        return UUIDdata


def _system_screen() -> tuple:
    """Physical display resolution of this machine.

    CloakBrowser reports the REAL display in window.screen — it cannot be
    spoofed without breaking outerWidth/innerWidth/screen coherence. A profile
    claiming 1366x768 on a 1920x1080 screen is therefore a mismatch the moment
    the browser joins. Diversity is kept via hardware (cores/memory), which IS
    spoofable from JS.
    """
    try:
        import ctypes
        u = ctypes.windll.user32
        w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        if w > 0 and h > 0:
            return (w, h)
    except Exception:
        pass
    return (1920, 1080)


# ==================== LOCALE/TIMEZONE PROFILES ====================
# Real-world common combinations to blend in

LOCALE_TIMEZONE_PAIRS = [
    # US - Most common
    ("en-US", "America/New_York"),
    ("en-US", "America/Chicago"),
    ("en-US", "America/Los_Angeles"),
    ("en-US", "America/Denver"),
    
    # UK
    ("en-GB", "Europe/London"),
    
    # Canada
    ("en-CA", "America/Toronto"),
    
    # Australia
    ("en-AU", "Australia/Sydney"),
]


def language_list(locale: str) -> List[str]:
    """navigator.languages story for a locale — ONE source for browser + curl.

    Mirrors real Chrome (MDN: Accept-Language lists the same locales as
    navigator.languages with decreasing q, plus language-only fallbacks):

      "en"    -> ["en"]                        (bare tag, no region)
      "en-US" -> ["en-US", "en"]               (en-* keeps just primary)
      "es-ES" -> ["es-ES", "es", "en-US", "en"]  (Chrome default includes en-US)

    Everything that speaks locale — stealth's navigator.languages override,
    the Accept-Language header, science headers — must derive from THIS, or a
    single client ends up claiming 3 different language stories.
    """
    if not locale:
        return ["en-US"]
    primary = locale.split("-")[0]
    if primary == locale:
        return [locale]
    if locale.startswith("en"):
        return [locale, primary]
    return [locale, primary, "en-US", "en"]


def accept_language(locale: str) -> str:
    """Accept-Language header string derived from language_list(locale).

      "es-ES" -> "es-ES,es;q=0.9,en-US;q=0.8,en;q=0.7"
      "en-US" -> "en-US,en;q=0.9"
      "en"    -> "en"      (was "en,en;q=0.9" — a duplicate no client sends)
    """
    langs = language_list(locale or "en-US")
    if len(langs) == 1:
        return langs[0]
    parts = [langs[0]]
    for i, tag in enumerate(langs[1:]):
        parts.append(f"{tag};q={0.9 - i * 0.1:.1f}")
    return ",".join(parts)


# ==================== HARDWARE PROFILES ====================
# Realistic hardware combinations

HARDWARE_PROFILES = [
    # Budget laptop
    {"memory": 4096, "cores": 2},
    {"memory": 4096, "cores": 4},

    # Mid-range
    {"memory": 8192, "cores": 4},
    {"memory": 8192, "cores": 6},
    {"memory": 8192, "cores": 8},

    # High-end
    {"memory": 16384, "cores": 8},
    {"memory": 16384, "cores": 12},
    {"memory": 16384, "cores": 16},

    # Enthusiast
    {"memory": 32768, "cores": 16},
    {"memory": 32768, "cores": 24},
    {"memory": 65536, "cores": 32},
]


# ==================== BROWSER PROFILES ====================

@dataclass
class BrowserProfile:
    """Complete browser fingerprint profile."""
    
    # Browser identity
    browser_name: str
    browser_version: str
    user_agent: str
    
    # curl_cffi TLS fingerprint
    tls_impersonate: str
    
    # OS info
    os_name: str
    os_version: str
    os_arch: str
    
    # Locale/timezone (set randomly if not provided)
    locale: str = field(default_factory=lambda: "en-US")
    timezone: str = field(default_factory=lambda: "America/New_York")
    
    # Hardware (set randomly if not provided)
    memory: int = field(default_factory=lambda: 8192)
    cpu_cores: int = field(default_factory=lambda: 8)
    screen_width: int = field(default_factory=lambda: 1920)
    screen_height: int = field(default_factory=lambda: 1080)
    
    # Client Hints (Chrome always sends these)
    sec_ch_ua: Optional[str] = None
    sec_ch_ua_mobile: str = "?0"
    sec_ch_ua_platform: Optional[str] = None
    
    # User ID from Discord (set after GET /users/@me)
    user_id: str = field(default_factory=lambda: "0")
    
    # Discord Client_UUID generator (24-byte base64 format)
    client_uuid_gen: Optional[Client_UUID] = field(default=None, repr=False)
    
    # Session IDs (regenerated per instance)
    client_launch_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    launch_signature: str = field(default_factory=lambda: str(uuid.uuid4()))
    heartbeat_session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    
    @property
    def client_uuid(self) -> str:
        """Get current client_uuid from the generator."""
        if self.client_uuid_gen:
            return self.client_uuid_gen.UUID or self.client_uuid_gen.calculate(0)
        return str(uuid.uuid4())
    
    def set_user_id(self, user_id: str):
        """Set user_id and initialize Client_UUID generator."""
        self.user_id = str(user_id)
        self.client_uuid_gen = Client_UUID(user_id)
    
    def refresh_session_ids(self):
        """Regenerate all session identifiers."""
        if self.client_uuid_gen:
            self.client_uuid_gen.refresh(0)
        self.client_launch_id = str(uuid.uuid4())
        self.launch_signature = str(uuid.uuid4())
        self.heartbeat_session_id = str(uuid.uuid4())
    
    def to_super_properties(self, build_number: int, referrer: str = "https://discord.com/", referrer_current: str = "", referring_domain_current: str = "") -> Dict[str, Any]:
        """Generate x-super-properties payload."""
        return {
            "os": self.os_name,
            "browser": self.browser_name,
            "device": "",
            "system_locale": self.locale,
            "browser_user_agent": self.user_agent,
            "browser_version": self.browser_version,
            "os_version": self.os_version,
            "os_arch": self.os_arch,
            "referrer": referrer,
            "referring_domain": referrer.split("/")[2] if "://" in referrer else "",
            "referrer_current": referrer_current,
            "referring_domain_current": referring_domain_current,
            "release_channel": "stable",
            "client_build_number": build_number,
            "client_event_source": None,
            "design_id": 0,
            "has_client_mods": False,
            "client_uuid": self.client_uuid,
            "client_launch_id": self.client_launch_id,
            "launch_signature": self.launch_signature,
            "client_heartbeat_session_id": self.heartbeat_session_id,
            "client_app_state": "focused",
            "client_performance_memory": self.memory,
            "client_performance_cpu": self.cpu_cores,
            "browser_debugger": False,
        }


def _stable_seed(token: str) -> int:
    return int.from_bytes(hashlib.sha256(token.encode("utf-8")).digest()[:4], "big")


class BrowserProfileFactory:
    """Factory for generating diverse Chrome browser fingerprints."""
    
    # Chrome versions. MUST match CloakBrowser's bundled Chromium
    # (cloakbrowser.CHROMIUM_VERSION -> 146.0.7680.177.5) or Discord sees a
    # triple mismatch: curl TLS (chrome120) vs super-properties vs real browser.
    # chrome146 impersonation is verified present in curl_cffi 0.16.2.
    CHROME_VERSIONS = [
        ("146.0.0.0", "chrome146"),
    ]
    
    @classmethod
    def _build_sec_ch_ua(cls, chrome_version: str) -> str:
        """Build sec-ch-ua header.

        Format probed from the live CloakBrowser client:
            "Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"
        (Chromium first, brand token "Not-A.Brand", greased brand v=24).
        """
        major = chrome_version.split(".")[0]
        return f'"Chromium";v="{major}", "Not-A.Brand";v="24", "Google Chrome";v="{major}"'
    
    @classmethod
    def create_chrome_windows(cls, version: str = None, tls: str = None) -> BrowserProfile:
        """Create a Chrome on Windows profile.

        Args:
            version: Chrome version string. If None, a version/TLS pair is
                picked from CHROME_VERSIONS.
            tls: curl_cffi impersonate target. If None, it is derived from the
                requested version (fallback "chrome120" for unknown versions).
        """
        if version is None:
            version, tls = random.choice(cls.CHROME_VERSIONS)
        elif tls is None:
            tls = next(
                (t for v, t in cls.CHROME_VERSIONS if v == version),
                "chrome120",
            )

        locale, timezone = random.choice(LOCALE_TIMEZONE_PAIRS)
        hw = random.choice(HARDWARE_PROFILES)
        screen_w, screen_h = _system_screen()
        
        # Try to use BrowserForge for realistic fingerprint
        if BROWSERFORGE_AVAILABLE:
            try:
                return cls._create_from_browserforge(version, tls, locale, timezone, hw)
            except Exception:
                pass  # Fallback to manual
        
        return BrowserProfile(
            browser_name="Chrome",
            browser_version=version,
            user_agent=f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36",
            tls_impersonate=tls,
            os_name="Windows",
            os_version="10",
            os_arch="x64",
            locale=locale,
            timezone=timezone,
            memory=hw["memory"],
            cpu_cores=hw["cores"],
            # The real display: stealth cannot spoof window.screen without
            # contradicting outerWidth/innerWidth on this machine.
            screen_width=screen_w,
            screen_height=screen_h,
            sec_ch_ua=cls._build_sec_ch_ua(version),
            sec_ch_ua_mobile="?0",
            sec_ch_ua_platform='"Windows"',
        )
    
    @classmethod
    def _create_from_browserforge(cls, version: str, tls: str, locale: str, timezone: str, hw: dict) -> BrowserProfile:
        """Create profile using BrowserForge for realistic fingerprint.

        FIX: Use our own UA template + browser_version from the requested
        `version` parameter. BrowserForge's internal generate() ignores our
        version and produces its own UA with a different Chrome version
        (e.g. random 133), which makes `browser_version` (e.g. 136) and
        the user_agent inconsistent. Discord detects this and silently
        closes the IDENTIFY connection (recv() returns "").
        """
        try:
            gen = BrowserForgeGenerator()
            fp = gen.generate(browser="chrome", os="windows")
        except Exception:
            fp = {}

        navigator = fp.get('navigator', {}) if isinstance(fp, dict) else {}
        headers = fp.get('headers', {}) if isinstance(fp, dict) else {}
        screen_w, screen_h = _system_screen()

        # FIX: Always use our own UA template with the requested version.
        user_agent = (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{version} Safari/537.36"
        )

        return BrowserProfile(
            browser_name="Chrome",
            browser_version=version,                            # FIX
            user_agent=user_agent,                              # FIX
            tls_impersonate=tls,
            os_name="Windows",
            os_version="10",
            os_arch="x64",
            locale=locale,
            timezone=timezone,
            memory=navigator.get('deviceMemory', hw["memory"] // 1024) * 1024 if navigator else hw["memory"],
            cpu_cores=navigator.get('hardwareConcurrency', hw["cores"]) if navigator else hw["cores"],
            # Real display, never BrowserForge's random screen (see
            # _system_screen): the browser reports the physical screen.
            screen_width=screen_w,
            screen_height=screen_h,
            sec_ch_ua=cls._build_sec_ch_ua(version),            # FIX
            sec_ch_ua_mobile=headers.get('sec-ch-ua-mobile', "?0"),
            sec_ch_ua_platform=headers.get('sec-ch-ua-platform', '"Windows"'),
        )
    
    @classmethod
    def create_random(cls, prefer_common: bool = True, proxy: Optional[str] = None) -> BrowserProfile:
        """Create a random Chrome profile.

        Args:
            prefer_common: Kept for API compatibility.
            proxy: When given and the exit IP could be geolocated, the profile
                   uses THAT IP's timezone/locale instead of a random pair.
        """
        profile = cls.create_chrome_windows()

        # Geo-correct timezone/locale (sync, cache-only after warm_geo()).
        from .geo import get_geo_nowait
        g_tz, g_locale = get_geo_nowait(proxy)
        if g_tz and g_locale:
            profile.timezone = g_tz
            profile.locale = g_locale

        return profile
    
    @classmethod
    def create_consistent_for_token(cls, token: str, proxy: Optional[str] = None) -> BrowserProfile:
        """Create a consistent Chrome profile for a specific token.

        Args:
            token: Discord token; seeds every random choice so retries agree.
            proxy: When given and the exit IP could be geolocated, the profile
                   uses THAT IP's timezone/locale instead of the seeded pair.
        """
        seed = _stable_seed(token)
        rng = random.Random(seed)
        
        # Pick consistent Chrome version
        version, tls = rng.choice(cls.CHROME_VERSIONS)
        
        # Pick consistent locale/timezone and hardware
        locale, timezone = rng.choice(LOCALE_TIMEZONE_PAIRS)
        hw = rng.choice(HARDWARE_PROFILES)
        
        # Create profile with consistent values
        profile = cls.create_chrome_windows(version, tls)
        profile.locale = locale
        profile.timezone = timezone
        profile.memory = hw["memory"]
        profile.cpu_cores = hw["cores"]
        # Real display; hardware diversity stays in memory/cores.
        profile.screen_width, profile.screen_height = _system_screen()
        
        # Seed session IDs with token hash (consistent across retries)
        # Use Client_UUID for proper Discord format (24-byte base64)
        # user_id will be set later from GET /users/@me
        profile.client_uuid_gen = Client_UUID(rng.getrandbits(64))
        profile.client_launch_id = str(uuid.UUID(int=rng.getrandbits(128)))
        profile.launch_signature = str(uuid.UUID(int=rng.getrandbits(128)))
        profile.heartbeat_session_id = str(uuid.UUID(int=rng.getrandbits(128)))

        # Geo-correct timezone/locale (sync, cache-only after warm_geo()).
        from .geo import get_geo_nowait
        g_tz, g_locale = get_geo_nowait(proxy)
        if g_tz and g_locale:
            profile.timezone = g_tz
            profile.locale = g_locale

        return profile


# ==================== CLOAKBROWSER VERSION GUARD ====================
# The fingerprint map above is pinned to the Chromium bundled with
# CloakBrowser. If the installed cloakbrowser ships a different major, the
# curl TLS + UA + sec-ch-ua story drifts from the real browser that solves
# captchas — warn the operator, never raise (old environments must still run).
try:
    import cloakbrowser as _cloakbrowser

    _cloakbrowser_version = getattr(_cloakbrowser, "CHROMIUM_VERSION", "")
    _cloakbrowser_major = _cloakbrowser_version.split(".")[0]
    _pinned_major = BrowserProfileFactory.CHROME_VERSIONS[0][0].split(".")[0]
    if _cloakbrowser_major and _cloakbrowser_major != _pinned_major:
        logging.getLogger(__name__).warning(
            "CHROMIUM_VERSION %r lệch CHROME_VERSIONS — cập nhật lại",
            _cloakbrowser_version,
        )
except Exception:
    pass


# ==================== ANTI-DETECTION UTILITIES ====================

def human_delay(min_ms: int = 50, max_ms: int = 300) -> float:
    """
    Generate human-like delay in seconds.
    Uses log-normal distribution to simulate human reaction times.
    """
    import math
    
    # Log-normal distribution parameters
    mu = math.log((min_ms + max_ms) / 2)
    sigma = 0.5
    
    delay_ms = random.lognormvariate(mu, sigma)
    delay_ms = max(min_ms, min(max_ms, delay_ms))
    
    return delay_ms / 1000


def jitter(base_delay: float, variance: float = 0.3) -> float:
    """Add random jitter to a delay value."""
    jitter_range = base_delay * variance
    return base_delay + random.uniform(-jitter_range, jitter_range)
