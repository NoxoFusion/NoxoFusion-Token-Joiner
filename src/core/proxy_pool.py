"""core/proxy_pool.py: Sticky 1 token <-> 1 proxy lease pool.

Manages token->proxy leases with per-proxy cooldown, per-pair cooldown and
quarantine decisions driven by join outcomes. Not wired into the runtime yet;
callers decide what to do with a PairDecision (this module never releases a
lease on its own inside record_outcome).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from .proxy_utils import proxy_id_for, to_url

_NETWORK_QUARANTINE_THRESHOLD = 2
_NETWORK_COOLDOWN_SECONDS = 600.0
_RATE_LIMIT_DEFAULT_SECONDS = 60.0
_PAIR_COOLDOWN_SECONDS = 900.0
_TOKEN_COOLDOWN_SECONDS = 900.0
_PROXY_QUARANTINE_SECONDS = 3600.0
_10008_TOKEN_PROXY_THRESHOLD = 2
_10008_PROXY_TOKEN_THRESHOLD = 2


@dataclass(frozen=True)
class ProxyLease:
    token_id: str
    proxy_url: str
    proxy_id: str


@dataclass(frozen=True)
class PairDecision:
    action: str            # continue | cooldown_pair | cooldown_proxy | quarantine_proxy | cooldown_token
    cooldown_until: float  # epoch seconds, 0.0 if no cooldown
    reason: str


class ProxyPool:
    """Sticky lease pool over canonicalised proxy URLs.

    Inputs are canonicalised with ``to_url``; None/unparsable entries are
    dropped and duplicates keep the first occurrence. ``proxy_id`` comes from
    ``proxy_id_for`` so it never carries credentials.
    """

    def __init__(
        self,
        proxies: Iterable[Optional[str]],
        *,
        max_tokens_per_proxy: int = 1,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._max_tokens_per_proxy = max(1, int(max_tokens_per_proxy))
        # url -> proxy_id, input order preserved.
        self._proxy_id_by_url: Dict[str, str] = {}
        self._urls_in_order: List[str] = []
        for raw in proxies or []:
            url = to_url(raw)
            if not url or url in self._proxy_id_by_url:
                continue
            self._proxy_id_by_url[url] = proxy_id_for(url)
            self._urls_in_order.append(url)
        self._leases: Dict[str, ProxyLease] = {}
        self._lease_count_by_url: Dict[str, int] = {u: 0 for u in self._urls_in_order}
        self._proxy_cooldown_until: Dict[str, float] = {u: 0.0 for u in self._urls_in_order}
        self._network_streak_by_url: Dict[str, int] = {u: 0 for u in self._urls_in_order}
        self._pair_cooldown_until: Dict[Tuple[str, str], float] = {}
        # distinct proxies a token hit 10008 on / distinct tokens per proxy.
        self._10008_proxies_by_token: Dict[str, Set[str]] = {}
        self._10008_tokens_by_proxy: Dict[str, Set[str]] = {}

    # -- internal helpers -------------------------------------------------

    def _is_cooling(self, url: str, now: float) -> bool:
        return self._proxy_cooldown_until.get(url, 0.0) > now

    def _is_pair_cooling(self, token_id: str, url: str, now: float) -> bool:
        return self._pair_cooldown_until.get((token_id, url), 0.0) > now

    def _is_available_for(self, token_id: str, url: str, now: float) -> bool:
        if self._is_cooling(url, now):
            return False
        if self._lease_count_by_url.get(url, 0) >= self._max_tokens_per_proxy:
            return False
        if self._is_pair_cooling(token_id, url, now):
            return False
        return True

    def _set_proxy_cooldown(self, url: str, until: float) -> float:
        current = self._proxy_cooldown_until.get(url, 0.0)
        new_until = max(current, until)
        self._proxy_cooldown_until[url] = new_until
        return new_until

    def _new_lease(self, token_id: str, url: str) -> ProxyLease:
        lease = ProxyLease(
            token_id=token_id,
            proxy_url=url,
            proxy_id=self._proxy_id_by_url[url],
        )
        self._leases[token_id] = lease
        self._lease_count_by_url[url] = self._lease_count_by_url.get(url, 0) + 1
        return lease

    # -- public API -------------------------------------------------------

    def acquire(self, token_id: str, preferred: Optional[str] = None) -> Optional[ProxyLease]:
        existing = self._leases.get(token_id)
        if existing is not None:
            return existing
        now = self._clock()

        pref_url = to_url(preferred) if preferred is not None else None
        if (
            pref_url is not None
            and pref_url in self._proxy_id_by_url
            and self._is_available_for(token_id, pref_url, now)
        ):
            return self._new_lease(token_id, pref_url)

        for url in self._urls_in_order:
            if self._is_available_for(token_id, url, now):
                return self._new_lease(token_id, url)
        return None

    def release(self, token_id: str, *, cooldown_seconds: float = 0) -> None:
        lease = self._leases.pop(token_id, None)
        if lease is None:
            return
        url = lease.proxy_url
        self._lease_count_by_url[url] = max(
            0, self._lease_count_by_url.get(url, 0) - 1)
        if cooldown_seconds and cooldown_seconds > 0:
            self._set_proxy_cooldown(url, self._clock() + float(cooldown_seconds))

    def record_outcome(
        self,
        token_id: str,
        kind,
        *,
        retry_after: Optional[float] = None,
    ) -> PairDecision:
        kind_value = getattr(kind, "value", kind)
        now = self._clock()
        lease = self._leases.get(token_id)

        if kind_value == "success":
            if lease is not None:
                self._network_streak_by_url[lease.proxy_url] = 0
            return PairDecision(action="continue", cooldown_until=0.0, reason="success")

        if kind_value == "network":
            if lease is None:
                return PairDecision(
                    action="continue", cooldown_until=0.0,
                    reason="network without lease")
            url = lease.proxy_url
            streak = self._network_streak_by_url.get(url, 0) + 1
            self._network_streak_by_url[url] = streak
            if streak >= _NETWORK_QUARANTINE_THRESHOLD:
                until = self._set_proxy_cooldown(
                    url, now + _NETWORK_COOLDOWN_SECONDS)
                return PairDecision(
                    action="quarantine_proxy", cooldown_until=until,
                    reason=f"network streak {streak} on proxy")
            return PairDecision(
                action="continue", cooldown_until=0.0,
                reason=f"network streak {streak} below threshold")

        if kind_value == "rate_limited":
            if lease is None:
                return PairDecision(
                    action="continue", cooldown_until=0.0,
                    reason="rate_limited without lease")
            seconds = retry_after if retry_after else _RATE_LIMIT_DEFAULT_SECONDS
            seconds = max(1.0, float(seconds))
            until = self._set_proxy_cooldown(lease.proxy_url, now + seconds)
            return PairDecision(
                action="cooldown_proxy", cooldown_until=until,
                reason="rate limited")

        if kind_value == "unknown_message_10008":
            if lease is None:
                return PairDecision(
                    action="continue", cooldown_until=0.0,
                    reason="10008 without lease")
            url = lease.proxy_url
            proxies_for_token = self._10008_proxies_by_token.setdefault(token_id, set())
            proxies_for_token.add(url)
            tokens_for_proxy = self._10008_tokens_by_proxy.setdefault(url, set())
            tokens_for_proxy.add(token_id)

            if len(proxies_for_token) >= _10008_TOKEN_PROXY_THRESHOLD:
                return PairDecision(
                    action="cooldown_token",
                    cooldown_until=now + _TOKEN_COOLDOWN_SECONDS,
                    reason="token hit 10008 on multiple proxies")
            if len(tokens_for_proxy) >= _10008_PROXY_TOKEN_THRESHOLD:
                until = self._set_proxy_cooldown(
                    url, now + _PROXY_QUARANTINE_SECONDS)
                return PairDecision(
                    action="quarantine_proxy", cooldown_until=until,
                    reason="multiple tokens hit 10008 on proxy")
            until = now + _PAIR_COOLDOWN_SECONDS
            self._pair_cooldown_until[(token_id, url)] = until
            return PairDecision(
                action="cooldown_pair", cooldown_until=until,
                reason="first 10008 for token/proxy pair")

        return PairDecision(action="continue", cooldown_until=0.0, reason=str(kind_value))

    def snapshot(self) -> Dict[str, int]:
        now = self._clock()
        cooling = sum(1 for u in self._urls_in_order if self._is_cooling(u, now))
        available = sum(
            1 for u in self._urls_in_order
            if not self._is_cooling(u, now)
            and self._lease_count_by_url.get(u, 0) < self._max_tokens_per_proxy
        )
        return {
            "proxies": len(self._urls_in_order),
            "leased": len(self._leases),
            "available": available,
            "cooling": cooling,
        }
