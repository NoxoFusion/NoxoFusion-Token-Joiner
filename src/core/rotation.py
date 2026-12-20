"""core/rotation.py: Rotation scheduler for the rotate-mode joiner.

Fixes:
 - Single source of truth for warmup task list (no parallel `warmup_tasks`).
 - Cursor advances exactly once per join attempt.
 - Rotation stops only when pending is empty AND no inflight tasks remain
   AND no env is ready.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, List, Optional, Set

from .env_cache import EnvironmentCache, TokenEnvironment


class WarmupScheduler:
    def __init__(
        self,
        cache: EnvironmentCache,
        active_tokens: list,
        proxy_assignment: dict,
        build_fn,
        build_failed: set,
        max_concurrent: int = 1,
        startup_semaphore: Optional[asyncio.Semaphore] = None,
        total_count: int = 0,
    ):
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be >= 1, got {max_concurrent}")
        self.cache = cache
        self.active_tokens = list(active_tokens)
        self.proxy_assignment = proxy_assignment
        self._build_fn = build_fn
        self.build_failed: Set[str] = set(build_failed) if build_failed else set()
        self.max_concurrent = max_concurrent
        self._startup_semaphore = startup_semaphore
        self._total = total_count or len(active_tokens)
        self.pending: list = list(active_tokens)
        self.inflight: int = 0
        # Single task registry (no more `warmup_tasks` shadow).
        self._tasks: List[asyncio.Task] = []

    async def initial_warmup(self, count: int) -> list:
        from ui.log import Log
        count = min(count, len(self.pending))
        if count <= 0:
            return []
        Log.init(
            f"Phase 1 — Pre-warming {count} of {len(self.active_tokens)} tokens "
            f"(sequential pipeline, max {self.max_concurrent} parallel)..."
        )
        initial_batch = []
        for _ in range(count):
            token = self.pending.pop(0)
            proxy = self.proxy_assignment.get(token)
            try:
                idx = self.active_tokens.index(token)
            except ValueError:
                idx = 0
            self.inflight += 1
            task = asyncio.create_task(self._build_with_progress(token, proxy, idx))
            initial_batch.append(task)
            self._tasks.append(task)
        results = await asyncio.gather(*initial_batch, return_exceptions=True)
        self.inflight = 0
        return results

    def fire_next_if_available(self) -> bool:
        if self.inflight >= self.max_concurrent:
            return False
        if not self.pending:
            return False
        token = self.pending.pop(0)
        proxy = self.proxy_assignment.get(token)
        try:
            idx = self.active_tokens.index(token)
        except ValueError:
            idx = 0
        self.inflight += 1
        task = asyncio.create_task(self._track_with_decrement(token, proxy, idx))
        self._tasks.append(task)
        return True

    async def _track_with_decrement(self, token: str, proxy: str, idx: int):
        try:
            return await self._build_with_progress(token, proxy, idx)
        finally:
            self.inflight -= 1

    async def _build_with_progress(self, token: str, proxy: str, idx: int):
        try:
            if self._startup_semaphore is not None:
                async with self._startup_semaphore:
                    result = await self._build_fn(token, proxy, self.cache, idx, self._total)
            else:
                result = await self._build_fn(token, proxy, self.cache, idx, self._total)
            if result and result[0] == "fail":
                self.build_failed.add(token)
            return result
        except Exception as e:
            self.build_failed.add(token)
            return ("fail", token, str(e))

    async def cancel_all(self) -> None:
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


def has_work(active_tokens: list, scheduler: WarmupScheduler, cache: EnvironmentCache) -> bool:
    """True when the rotation should keep going.

    The cursor must not exit while there are still pending tokens, inflight
    warmup tasks, or any ready environment available.
    """
    if scheduler.pending:
        return True
    if scheduler.inflight > 0:
        return True
    for tok in active_tokens:
        env = cache.cache.get(tok)
        if env is not None and env.is_alive and env._built:
            return True
    return False