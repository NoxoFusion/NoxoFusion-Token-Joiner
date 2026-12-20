import re
import random

from core.proxy_utils import parse_proxy, to_url

_FF_VERSION = "135.0"

_OS_PROFILES = {
    "windows": {
        "os": "windows",
        "ua": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{_FF_VERSION}) Gecko/20100101 Firefox/{_FF_VERSION}",
        "platform": "Win32",
        "oscpu": "Windows NT 10.0; Win64; x64",
        "appVersion": f"5.0 (Windows)",
    },
    "macos": {
        "os": "macos",
        "ua": f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:{_FF_VERSION}) Gecko/20100101 Firefox/{_FF_VERSION}",
        "platform": "MacIntel",
        "oscpu": "Intel Mac OS X 10.15",
        "appVersion": "5.0 (Macintosh)",
    },
    "linux": {
        "os": "linux",
        "ua": f"Mozilla/5.0 (X11; Linux x86_64; rv:{_FF_VERSION}) Gecko/20100101 Firefox/{_FF_VERSION}",
        "platform": "Linux x86_64",
        "oscpu": "Linux x86_64",
        "appVersion": "5.0 (X11)",
    },
}

_HINT_MAP = {
    "Windows": "windows",
    "Mac OS X": "macos",
    "Linux": "linux",
}


class CloakBrowserContext:
    """Async context manager wrapper for CloakBrowser.

    CloakBrowser's launch_async() returns a Browser object directly,
    not an async context manager. This wrapper makes it compatible
    with `async with` syntax used in captcha.py.
    """

    def __init__(self, **kwargs):
        self._kwargs = kwargs
        self._browser = None

    async def __aenter__(self):
        from cloakbrowser import launch_async
        self._browser = await launch_async(**self._kwargs)
        return self._browser

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._browser:
            await self._browser.close()


class BrowserFactory:
    """Factory for creating browser instances (Camoufox or CloakBrowser)."""

    @staticmethod
    def _parse_proxy(proxy):
        """Parse proxy string into Camoufox's config dict.

        Delegates to core.proxy_utils.parse_proxy so every transport agrees
        on the same documented formats:
            - user:pass@host:port
            - host:port:user:password
            - host:port (no auth)
            - socks5://user:pass@host:port
        """
        info = parse_proxy(proxy)
        if not info:
            return None

        proto = info["proto"]
        # Playwright only understands the base schemes: socks5h (DNS through
        # the proxy) and socks4a must be handed over as socks5 / socks4.
        if proto == "socks5h":
            proto = "socks5"
        elif proto == "socks4a":
            proto = "socks4"

        result = {"server": f"{proto}://{info['host']}:{info['port']}"}
        if info["username"]:
            result["username"] = info["username"]
            result["password"] = info["password"] or ""
        return result

    @staticmethod
    def _parse_proxy_url(proxy):
        """Parse proxy string into a URL string for CloakBrowser.

        Returns: "protocol://user:pass@host:port" or "protocol://host:port"
        """
        url = to_url(proxy)
        if not url:
            return None
        # Playwright only understands the base schemes (see _parse_proxy).
        if url.startswith("socks5h://"):
            url = "socks5://" + url[len("socks5h://"):]
        elif url.startswith("socks4a://"):
            url = "socks4://" + url[len("socks4a://"):]
        return url

    @staticmethod
    def get_camoufox(proxy=None, locale=None, os_hint=None, user_agent=None, timezone=None):
        """Create a Camoufox browser instance.

        Args:
            proxy: Optional proxy string (user:pass@host:port)
            locale: Browser locale (e.g. "en-US").
            os_hint: OS name from the joiner's BrowserProfile (e.g. "Windows",
                     "Mac OS X"). When provided, the browser will present the
                     same OS so Discord doesn't see an OS switch mid-session.
            user_agent: Optional exact User-Agent string to use.
            timezone: IANA timezone (e.g. "America/New_York").
        """
        from camoufox.async_api import AsyncCamoufox
        from browserforge.fingerprints import Screen

        browser_locale = locale or "en-US"
        primary_lang = browser_locale.split("-")[0]

        if browser_locale.startswith("en"):
            languages = [browser_locale, primary_lang]
        else:
            languages = [browser_locale, primary_lang, "en-US", "en"]

        key = _HINT_MAP.get(os_hint, "windows") if os_hint else random.choice(["windows", "macos"])
        selection = _OS_PROFILES[key].copy()

        if user_agent:
            selection["ua"] = user_agent

        proxy_config = BrowserFactory._parse_proxy(proxy)

        # Camoufox/Firefox cannot authenticate to SOCKS5/SOCKS4 proxies.
        # Fail explicit instead of silently stripping credentials: a stripped
        # browser would egress under a different identity than the curl_cffi
        # session that keeps the full proxy. Use an HTTP proxy (auth kept
        # below) or the cloakbrowser engine for authenticated SOCKS.
        if proxy_config and proxy_config.get("username"):
            server = proxy_config["server"]
            if server.startswith(("socks5://", "socks4://")):
                raise ValueError(
                    "Camoufox does not support authenticated SOCKS5/SOCKS4 "
                    "proxies; use an HTTP proxy or cloakbrowser"
                )

        cfg = {
            "headless": True,
            "screen": Screen(max_width=1920, max_height=1080),
            "humanize": 0.45,
            "enable_cache": True,
            "geoip": True,
            "os": selection["os"],
            "i_know_what_im_doing": True,
            "locale": browser_locale,
            "proxy": proxy_config,
        }

        camoufox_config = {
            "headers.User-Agent": selection["ua"],
            "navigator.userAgent": selection["ua"],
            "navigator.appVersion": selection["appVersion"],
            "navigator.oscpu": selection["oscpu"],
            "navigator.platform": selection["platform"],
            "navigator.language": browser_locale,
            "navigator.languages": languages,
        }
        if timezone:
            camoufox_config["navigator.timezone"] = timezone

        return AsyncCamoufox(
            **cfg,
            config=camoufox_config,
        )

    @staticmethod
    def get_cloakbrowser(proxy=None, locale=None, os_hint=None, user_agent=None, timezone=None):
        """Create a CloakBrowser instance (Chromium-based, Playwright API).

        Args:
            proxy: Optional proxy string (user:pass@host:port)
            locale: Browser locale (e.g. "en-US")
            os_hint: OS name from joiner's BrowserProfile (e.g. "Windows",
                     "Mac OS X"). CloakBrowser auto-detects platform.
            user_agent: Optional exact User-Agent string to use.
            timezone: IANA timezone (e.g. "America/New_York").
        """
        try:
            from cloakbrowser import launch
        except ImportError:
            raise ImportError(
                "CloakBrowser not installed. Run: pip install cloakbrowser"
            )

        browser_locale = locale or "en-US"
        proxy_url = BrowserFactory._parse_proxy_url(proxy)

        launch_kwargs = {
            "headless": False,
            "humanize": True,
            "geoip": True,
            "locale": browser_locale,
        }

        if timezone:
            launch_kwargs["timezone"] = timezone

        if proxy_url:
            launch_kwargs["proxy"] = proxy_url

        return CloakBrowserContext(**launch_kwargs)

    @staticmethod
    def create(engine="camoufox", **kwargs):
        """Factory method — create browser by engine name.

        Args:
            engine: "camoufox" or "cloakbrowser"
            **kwargs: Passed to the engine's launch method
                      (proxy, locale, os_hint, user_agent)
        """
        if engine == "cloakbrowser":
            return BrowserFactory.get_cloakbrowser(**kwargs)
        else:
            return BrowserFactory.get_camoufox(**kwargs)
