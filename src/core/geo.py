"""core/geo.py: Resolve exit-IP geolocation -> (timezone, locale).

Discord compares the browser's Intl timezone/locale (set by CloakBrowser from
the profile) against the IP the request came from. A token whose proxy exits in
Germany but whose browser claims America/New_York is an easy signal.

cloakbrowser ships a GeoLite2 DB in ~/.cloakbrowser/geoip/, so
resolve_proxy_geo() costs one HTTPS call per proxy the first time and is
pure-local afterwards. Results are memoized per proxy string here.

Typical use:

    from core.geo import warm_geo, get_geo
    await warm_geo(list_of_proxies)          # startup, parallel
    tz, locale = get_geo(proxy)              # sync, cache hit => instant
"""
from __future__ import annotations

import asyncio
import logging
from typing import Dict, Iterable, Optional, Tuple

from .proxy_utils import to_url

logger = logging.getLogger("core.geo")

_GEO_CACHE: Dict[str, Tuple[Optional[str], Optional[str]]] = {}


def _key(proxy: Optional[str]) -> str:
    return to_url(proxy) or ""


def get_geo(proxy: Optional[str], timeout: float = 10.0) -> Tuple[Optional[str], Optional[str]]:
    """Resolve (timezone, locale) for a proxy. Cached; returns (None, None) on failure."""
    k = _key(proxy)
    if k in _GEO_CACHE:
        return _GEO_CACHE[k]

    tz = locale = None
    try:
        from cloakbrowser.geoip import resolve_proxy_geo
        tz, locale = resolve_proxy_geo(to_url(proxy))
    except Exception as e:  # pragma: no cover - network dependent
        logger.debug("resolve_proxy_geo(%r) failed: %s", k, e)

    if tz and locale:
        _GEO_CACHE[k] = (tz, locale)
    return tz, locale


def get_geo_nowait(proxy: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Cache-only lookup — never blocks the event loop."""
    return _GEO_CACHE.get(_key(proxy), (None, None))


async def warm_geo(proxies: Iterable[Optional[str]], concurrency: int = 8) -> int:
    """Pre-resolve geolocation for many proxies in parallel (thread offload).

    Returns the number of proxies resolved successfully.
    """
    unique: list = []
    seen = set()
    for p in proxies:
        k = _key(p)
        if k in seen or k in _GEO_CACHE:
            continue
        seen.add(k)
        unique.append(p)
    if not unique:
        return 0

    sem = asyncio.Semaphore(concurrency)
    loop = asyncio.get_event_loop()

    async def _one(p):
        async with sem:
            return await loop.run_in_executor(None, get_geo, p)

    results = await asyncio.gather(*(_one(p) for p in unique), return_exceptions=True)
    ok = sum(1 for r in results if isinstance(r, tuple) and r[0])
    logger.debug("warm_geo: %d/%d resolved", ok, len(unique))
    return ok
