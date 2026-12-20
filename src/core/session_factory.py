"""core/session_factory.py: Factory for DiscordSessionFactory.

Extracted from session.py to keep the async session.py smaller.
"""
from __future__ import annotations

import logging
from typing import Optional

from curl_cffi.requests import AsyncSession

from .fingerprints import BrowserProfile, BrowserProfileFactory
from .proxy_utils import to_curl_proxies


logger = logging.getLogger(__name__)


class DiscordSessionFactory:
    """Creates curl_cffi sessions with matching TLS fingerprints."""

    def __init__(self, proxy: Optional[str], profile: Optional[BrowserProfile] = None):
        self.proxy = proxy
        self.profile = profile

    def create(self, token: str = None) -> AsyncSession:
        if self.profile:
            tls = self.profile.tls_impersonate
        elif token:
            profile = BrowserProfileFactory.create_consistent_for_token(token)
            tls = profile.tls_impersonate
            self.profile = profile
        else:
            profile = BrowserProfileFactory.create_random(prefer_common=True)
            tls = profile.tls_impersonate
            self.profile = profile

        try:
            session = AsyncSession(impersonate=tls)
        except Exception as e:
            logger.warning(
                "TLS impersonate target %r unavailable (%s); falling back to chrome120",
                tls,
                e,
            )
            session = AsyncSession(impersonate="chrome120")

        # Normalized URL (scheme://user:pass@host:port) — a bare "host:port"
        # string is rejected by libcurl and silently falls back to direct.
        session.proxies = to_curl_proxies(self.proxy) or {}

        return session

    def get_profile(self) -> Optional[BrowserProfile]:
        return self.profile