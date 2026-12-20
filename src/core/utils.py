import re
import json
import asyncio
import time
import os

import httpx
from curl_cffi.requests import AsyncSession

from .fingerprints import language_list


# ==================== CONFIG CACHE ====================
_CONFIG_CACHE = None

def get_config():
    """Get cached config or load from file."""
    global _CONFIG_CACHE
    if _CONFIG_CACHE is None:
        config_paths = [
            "config.json",
            os.path.join(os.path.dirname(__file__), "..", "config.json"),
            os.path.join(os.path.dirname(__file__), "..", "..", "config.json"),
        ]
        for path in config_paths:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    _CONFIG_CACHE = json.load(f)
                    break
        if _CONFIG_CACHE is None:
            _CONFIG_CACHE = {}
    return _CONFIG_CACHE

def get_timeout(default: int = 30) -> int:
    """Get timeout from config or return default."""
    config = get_config()
    return config.get("timeout", default)


def is_cloudflare_block(response) -> bool:
    """Detect if response is a Cloudflare bot challenge/block.

    Signature: HTTP 403/503 + cf-ray header + text/html content-type.
    Returns True if response matches Cloudflare block pattern.
    """
    if response is None:
        return False
    try:
        if response.status_code not in (403, 503):
            return False
        headers = response.headers
        if "cf-ray" not in headers:
            return False
        content_type = headers.get("content-type", "")
        if "text/html" not in content_type:
            return False
        return True
    except Exception:
        return False


# ==================== BUILD NUMBER CACHE ====================
_BUILD_CACHE = {
    "value": None,
    "timestamp": 0,
    "lock": asyncio.Lock(),
    "ttl": 3600,  # 1 hour cache
}


async def reset_build_cache():
    """Clear the utils-level build-number cache so the next get_web() refetches."""
    # Hold the cache lock while clearing so a concurrent get_web() cannot
    # repopulate the cache between the two writes. Released before any fetch
    # (we do not fetch here), so no deadlock with get_web().
    async with _BUILD_CACHE["lock"]:
        _BUILD_CACHE["value"] = None
        _BUILD_CACHE["timestamp"] = 0


class DiscordUtils:
    """
    Utility functions for Discord API interactions.
    
    Includes fingerprint fetching, build number retrieval, and token validation.
    """
    
    @staticmethod
    async def get_fingerprint(dcfduid, sdcfduid, session: AsyncSession, user_agent=None, profile=None):
        """
        Fetch Discord fingerprint with consistent browser profile.
        
        Args:
            dcfduid: Discord cookie
            sdcfduid: Discord secure cookie
            session: curl_cffi AsyncSession
            user_agent: User agent string (deprecated, use profile)
            profile: BrowserProfile for consistent fingerprinting
            
        Returns:
            Fingerprint string or empty string on failure
        """
        # Use profile if provided, otherwise fallback to user_agent
        if profile:
            ua = profile.user_agent
            locale = profile.locale
            
            # Build accept-language from the single language_list source.
            # First tag has no q, following tags get q=0.9, 0.8, 0.7 ...
            langs = language_list(locale)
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
        else:
            ua = user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            accept_language = "en-US,en;q=0.9"
        
        headers = {
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "accept-encoding": "gzip, deflate, br",
            "accept-language": accept_language,
            "cookie": f"__dcfduid={dcfduid}; __sdcfduid={sdcfduid};",
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": "none",
            "sec-fetch-user": "?1",
            "upgrade-insecure-requests": "1",
            "user-agent": ua,
        }
        
        # Add Chrome Client Hints if using Chrome/Edge profile
        if profile and profile.sec_ch_ua:
            headers["sec-ch-ua"] = profile.sec_ch_ua
            headers["sec-ch-ua-mobile"] = profile.sec_ch_ua_mobile
            headers["sec-ch-ua-platform"] = profile.sec_ch_ua_platform

        try:
            response = await session.get(
                "https://discord.com/api/v9/experiments",
                headers=headers,
                timeout=get_timeout(15),
            )

            if response.status_code >= 400:
                return ""

            data = response.json()
            return data.get("fingerprint", "")
        except (ValueError, json.JSONDecodeError, Exception):
            return ""

    @staticmethod
    async def fetch_cookies(session: AsyncSession):
        """Fetch Discord cookies from initial page load."""
        try:
            # Clear stale cookies before fetching new ones (prevents cross-token contamination)
            session.cookies.clear()
            await session.get("https://discord.com", timeout=get_timeout(15))
            cookies = session.cookies.get_dict()
            dcfduid = cookies.get("__dcfduid")
            sdcfduid = cookies.get("__sdcfduid")
            return dcfduid, sdcfduid
        except Exception:
            return None, None

    @staticmethod
    async def get_web(use_cache: bool = True, proxy: str = None) -> int:
        """
        Fetch the build number from the Discord web app page.
        
        Args:
            use_cache: Whether to use cached value (default True)
            proxy: Optional proxy URL for the HTTP requests (default None)
            
        Returns:
            Build number or fallback value
        """
        # Check cache first
        if use_cache:
            async with _BUILD_CACHE["lock"]:
                now = time.time()
                if (_BUILD_CACHE["value"] is not None and 
                    now - _BUILD_CACHE["timestamp"] < _BUILD_CACHE["ttl"]):
                    return _BUILD_CACHE["value"]
        
        from .proxy_utils import to_httpx_proxy
        proxy_url = to_httpx_proxy(proxy)

        try:
            # Use realistic headers
            headers = {
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "accept-encoding": "gzip, deflate, br",
                "accept-language": "en-US,en;q=0.9",
                "sec-fetch-dest": "document",
                "sec-fetch-mode": "navigate",
                "sec-fetch-site": "none",
                "sec-fetch-user": "?1",
                "upgrade-insecure-requests": "1",
                "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            }
            
            async with httpx.AsyncClient(headers=headers, timeout=15, proxy=proxy_url) as client:
                page_resp = await client.get("https://discord.com/app")
                page = page_resp.text
                assets = re.findall(r'src="/assets/([^"]+)"', page)

                for asset in reversed(assets):
                    js_resp = await client.get(f"https://discord.com/assets/{asset}")
                    js = js_resp.text
                    
                    # Try multiple patterns for build number
                    if "buildNumber:" in js:
                        build = int(js.split('buildNumber:"')[1].split('"')[0])
                    elif '"buildNumber",' in js:
                        match = re.search(r'"buildNumber",(\d+)', js)
                        if match:
                            build = int(match.group(1))
                        else:
                            continue
                    else:
                        continue
                    
                    # Cache the result
                    async with _BUILD_CACHE["lock"]:
                        _BUILD_CACHE["value"] = build
                        _BUILD_CACHE["timestamp"] = time.time()
                    
                    return build

        except Exception:
            pass  # Silent fail, return fallback

        # Fallback build number (update periodically)
        return 667580


async def detect_proxy_type(proxy: str) -> dict:
    """
    Detect proxy type from hostname patterns.
    No network call needed — avoids SOCKS5 timeout issues with ip-api.com.
    
    Returns:
        dict with keys: type (residential/datacenter/unknown), country, city, isp, org
    """
    # Extract hostname from proxy string
    # Formats: "user:pass@host:port" or "host:port" or "socks5://user:pass@host:port"
    clean = proxy
    for prefix in ["socks5://", "socks4://", "http://", "https://"]:
        clean = clean.replace(prefix, "")
    
    if "@" in clean:
        hostname = clean.split("@")[-1].split(":")[0]
    else:
        hostname = clean.split(":")[0]
    
    hostname_lower = hostname.lower()
    
    # Detect type from hostname patterns
    datacenter_patterns = ["gateway", "proxy", "datacenter", "hosting", "cloud",
                           "server", "node", "cluster", "net", "online"]
    residential_patterns = ["residential", "isp", "home", "mobile", "cellular"]
    
    is_datacenter = any(p in hostname_lower for p in datacenter_patterns)
    is_residential = any(p in hostname_lower for p in residential_patterns)
    
    if is_datacenter:
        proxy_type = "datacenter"
    elif is_residential:
        proxy_type = "residential"
    else:
        proxy_type = "unknown"
    
    return {
        "type": proxy_type,
        "country": "Unknown",
        "city": "Unknown",
        "isp": hostname,
        "org": hostname,
    }
