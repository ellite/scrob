"""Stale-while-revalidate cache for the Radarr/Sonarr bulk library snapshots.

enrich_with_state needs the whole Radarr/Sonarr library for the "in Radarr/Sonarr"
badge on every card list. With a plain TTL, the first card list after the snapshot
expired waited for the full library download. An expired snapshot is now served at
once and refreshed in the background, and concurrent callers share one download -
the same idea as core/tmdb.py's response cache. One helper for both modules so
Radarr and Sonarr cannot drift apart.

Storage stays a plain dict of key -> (fetched_at, value-or-None), as before.
"""
import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger(__name__)


class LibraryCache:
    def __init__(self, name: str, ttl: float, failure_ttl: float, max_stale: float):
        self.name = name
        self.ttl = ttl
        # A failed download is not retried before this many seconds, so a down
        # server does not get hit by every card list.
        self.failure_ttl = failure_ttl
        # How long past its TTL a snapshot is still served while refreshing;
        # beyond that the caller waits for a fresh download.
        self.max_stale = max_stale
        self.store: Dict[str, tuple] = {}
        self._inflight: Dict[str, asyncio.Task] = {}
        self._retry_after: Dict[str, float] = {}

    def clear(self) -> None:
        """Forget everything (tests)."""
        self.store.clear()
        self._inflight.clear()
        self._retry_after.clear()

    def forget_failure(self, key: str) -> None:
        """Drop a cached failure marker so the next caller tries again at once.

        For the startup prewarm (core/arr_prewarm.py): Sonarr/Radarr may boot later than
        scrob, and that failure must not hide the badges for failure_ttl. A cached
        snapshot stays; failures on the request path keep their marker."""
        cached = self.store.get(key)
        if cached is not None and cached[1] is None:
            self.store.pop(key, None)

    async def get(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> Optional[Any]:
        cached = self.store.get(key)
        if cached:
            fetched_at, value = cached
            age = time.monotonic() - fetched_at
            if value is None:
                if age < self.failure_ttl:
                    return None
            elif age < self.ttl:
                return value
            elif age < self.ttl + self.max_stale:
                if time.monotonic() >= self._retry_after.get(key, 0.0):
                    self._refresh(key, fetch)
                return value
        # shield: a caller that gives up (client disconnect) does not cancel the
        # shared download other callers are waiting on.
        return await asyncio.shield(self._refresh(key, fetch))

    def _refresh(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> asyncio.Task:
        """The one in-flight download for `key`, started if there is none."""
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._load(key, fetch))
            self._inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
        return task

    async def _load(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> Optional[Any]:
        try:
            value = await fetch()
        except Exception as e:
            logger.error(f"Failed to fetch {self.name} library: {e}")
            now = time.monotonic()
            cached = self.store.get(key)
            if cached and cached[1] is not None and now - cached[0] < self.ttl + self.max_stale:
                # Keep serving the old snapshot; try again after failure_ttl.
                self._retry_after[key] = now + self.failure_ttl
                return cached[1]
            self.store[key] = (now, None)
            return None
        self.store[key] = (time.monotonic(), value)
        return value
