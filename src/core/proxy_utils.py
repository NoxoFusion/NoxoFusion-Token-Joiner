"""src/core/proxy_utils.py: Parse one proxy string for every transport layer.

The same proxy string must work for:
  - curl_cffi        -> {"http": url, "https": url}
  - websocket-client -> http_proxy_host / http_proxy_port / http_proxy_auth / proxy_type
  - httpx            -> proxy=url
  - cloakbrowser     -> proxy=url

Supported input formats (same as src/solver/browser.py::_parse_proxy_url):
    - socks5://user:pass@host:port
    - http://user:pass@host:port
    - user:pass@host:port
    - host:port:user:password
    - host:port
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Optional
from urllib.parse import quote, unquote

logger = logging.getLogger(__name__)


def _mask_proxy(proxy: str) -> str:
    """Mask the whole proxy so warnings never print credentials or host.

    The input may be unparsable, so no part of it can be trusted: a line like
    "h:notaport:u:secret" has no '@' but still carries a password, and
    "h:8080:u:pa@ss" would leak the password suffix if only the userinfo were
    masked. Print a fixed token instead of trying to salvage the string.
    """
    return "***@***" if "@" in proxy else "***"


_PROTO_PREFIXES = ("socks5h://", "socks5://", "socks4a://", "socks4://", "http://", "https://")

_WS_PROTO_MAP = {
    "socks5": "socks5",
    "socks5h": "socks5h",
    "socks4": "socks4",
    "socks4a": "socks4a",
    "http": "http",
    "https": "http",
}


def parse_proxy(proxy: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse a proxy string into {proto, host, port, username, password}.

    Returns None when input is empty or unparsable. Never raises.
    """
    if not proxy or not isinstance(proxy, str):
        return None

    p = proxy.strip()
    if not p:
        return None

    proto = "socks5"
    for prefix in _PROTO_PREFIXES:
        if p.startswith(prefix):
            proto = prefix.rstrip(":/")
            p = p[len(prefix):]
            break

    try:
        parts = p.split(":")
        # host:port:user:password — check BEFORE the '@' branch: the password
        # itself may contain '@' (h:8080:u:p@ss). The numeric port is what
        # distinguishes this form from user:pass@host:port (whose password
        # may contain ':' but not start a numeric second field).
        if len(parts) >= 4 and parts[1].isdigit():
            host, port, username = parts[0], parts[1], parts[2]
            password = ":".join(parts[3:])
            return {
                "proto": proto, "host": host, "port": int(port),
                "username": username, "password": password,
            }

        if "@" in p:
            creds, server = p.rsplit("@", 1)
            username, password = creds.split(":", 1)
            # Canonical URLs (to_url / load_proxies) carry percent-encoded
            # credentials; websocket-client and Camoufox need the plain text.
            username = unquote(username)
            password = unquote(password)
        elif len(parts) == 2:
            server = p
            username = password = None
        else:
            # A configured proxy that cannot be parsed must not become a
            # silent direct connection (real-IP leak).
            logger.warning(
                "unparsable proxy (dropped -> direct connection): %r",
                _mask_proxy(proxy))
            return None

        host, port = server.rsplit(":", 1)
        return {
            "proto": proto, "host": host, "port": int(port),
            "username": username or None,
            "password": password or None,
        }
    except Exception:
        logger.warning(
            "unparsable proxy (dropped -> direct connection): %r",
            _mask_proxy(proxy))
        return None


def to_url(proxy: Optional[str]) -> Optional[str]:
    """Normalize a proxy string to protocol://user:pass@host:port.

    Returns None when unparsable. Used by httpx / cloakbrowser / curl_cffi.
    """
    info = parse_proxy(proxy)
    if not info:
        return None
    auth = ""
    if info["username"]:
        # unquote first so to_url() is idempotent: session.proxies already holds
        # a normalized URL, and re-quoting "%3A" would double-encode it (%253A).
        user = quote(unquote(info["username"]), safe="")
        pwd = quote(unquote(info["password"] or ""), safe="")
        auth = f"{user}:{pwd}@"
    return f"{info['proto']}://{auth}{info['host']}:{info['port']}"


def to_curl_proxies(proxy: Optional[str]) -> Optional[Dict[str, str]]:
    """curl_cffi proxies dict, or None."""
    url = to_url(proxy)
    if not url:
        return None
    return {"http": url, "https": url}


def to_ws_kwargs(proxy: Optional[str], timeout: float = 60.0) -> Dict[str, Any]:
    """websocket-client connect() kwargs so the Gateway uses the same exit IP.

    Empty dict means direct connection (no proxy configured).
    """
    info = parse_proxy(proxy)
    if not info:
        return {}
    kwargs: Dict[str, Any] = {
        "http_proxy_host": info["host"],
        "http_proxy_port": info["port"],
        "proxy_type": _WS_PROTO_MAP.get(info["proto"], "http"),
        "http_proxy_timeout": timeout,
    }
    if info["username"]:
        kwargs["http_proxy_auth"] = (info["username"], info["password"] or "")
    return kwargs


def to_httpx_proxy(proxy: Optional[str]) -> Optional[str]:
    """httpx proxy= URL (http/https/socks5). None -> direct."""
    return to_url(proxy)


def proxy_id_for(proxy: Optional[str]) -> str:
    """Stable opaque id for a proxy, safe to log.

    None/empty -> "direct". Otherwise the first 12 hex chars of the
    sha256 of the canonical URL (to_url); unparsable input falls back to
    hashing the raw string. The digest never contains the host, username
    or password, but equal proxies map to equal ids.
    """
    if proxy is None or (isinstance(proxy, str) and not proxy.strip()):
        return "direct"
    canonical = to_url(proxy) or str(proxy).strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
