"""Stale-while-revalidate cache for the Radarr/Sonarr bulk library snapshots.

With a plain 300 s TTL the first card list after five idle minutes waited for the whole
Radarr/Sonarr library download. Each test pins one branch of core/arr_library_cache.py.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from core import arr_library_cache, radarr, sonarr
from core.arr_library_cache import LibraryCache

KEY = "http://arr.invalid|synthetic"


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class LibraryCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        # Replace only the module's clock: patching time.monotonic itself would
        # also freeze the event loop's clock and with it every wait_for timeout.
        patcher = patch.object(arr_library_cache, "time", MagicMock(monotonic=self.clock))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cache = LibraryCache("Test", ttl=300, failure_ttl=60, max_stale=3600)

    async def settle(self):
        # Let background refresh tasks run to completion.
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_fresh_entry_is_served_without_fetching(self):
        self.cache.store[KEY] = (self.clock.now - 10, {1})
        fetch = AsyncMock(return_value={2})
        self.assertEqual(await self.cache.get(KEY, fetch), {1})
        await self.settle()  # no background refresh either
        fetch.assert_not_awaited()

    async def test_cold_callers_share_one_fetch(self):
        gate = asyncio.Event()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            await gate.wait()
            return {1}

        first = asyncio.ensure_future(self.cache.get(KEY, fetch))
        second = asyncio.ensure_future(self.cache.get(KEY, fetch))
        await self.settle()
        gate.set()
        self.assertEqual(await first, {1})
        self.assertEqual(await second, {1})
        self.assertEqual(calls, 1)
        self.assertEqual(self.cache.store[KEY], (self.clock.now, {1}))

    async def test_cancelled_caller_does_not_cancel_the_shared_download(self):
        gate = asyncio.Event()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            await gate.wait()
            return {1}

        leaving = asyncio.ensure_future(self.cache.get(KEY, fetch))
        staying = asyncio.ensure_future(self.cache.get(KEY, fetch))
        await self.settle()
        leaving.cancel()  # e.g. the browser left the page
        await self.settle()
        gate.set()
        self.assertEqual(await asyncio.wait_for(staying, 1), {1})
        self.assertEqual(calls, 1)

    async def test_expired_entry_is_served_at_once_and_refreshed_in_background(self):
        self.cache.store[KEY] = (self.clock.now - 301, {1})
        gate = asyncio.Event()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            await gate.wait()
            return {2}

        # The caller gets the old snapshot while the download is still blocked.
        self.assertEqual(await asyncio.wait_for(self.cache.get(KEY, fetch), 1), {1})
        # A second caller during the refresh neither waits nor starts another download.
        self.assertEqual(await asyncio.wait_for(self.cache.get(KEY, fetch), 1), {1})
        await self.settle()
        self.assertEqual(calls, 1)
        gate.set()
        await self.settle()
        self.assertEqual(await self.cache.get(KEY, fetch), {2})
        self.assertEqual(calls, 1)

    async def test_entry_past_max_stale_makes_the_caller_wait(self):
        self.cache.store[KEY] = (self.clock.now - 300 - 3601, {1})
        fetch = AsyncMock(return_value={2})
        self.assertEqual(await self.cache.get(KEY, fetch), {2})
        fetch.assert_awaited_once()

    async def test_failure_without_snapshot_is_cached_for_failure_ttl(self):
        fetch = AsyncMock(side_effect=RuntimeError("synthetic failure"))
        self.assertIsNone(await self.cache.get(KEY, fetch))
        self.assertIsNone(await self.cache.get(KEY, fetch))
        self.assertEqual(fetch.await_count, 1)
        self.clock.now += 61
        fetch.side_effect = None
        fetch.return_value = {3}
        self.assertEqual(await self.cache.get(KEY, fetch), {3})
        self.assertEqual(fetch.await_count, 2)

    async def test_failed_refresh_keeps_old_snapshot_and_waits_failure_ttl_before_retrying(self):
        self.cache.store[KEY] = (self.clock.now - 301, {1})
        fetch = AsyncMock(side_effect=RuntimeError("synthetic failure"))
        self.assertEqual(await self.cache.get(KEY, fetch), {1})
        await self.settle()
        self.assertEqual(fetch.await_count, 1)
        # Still the old snapshot, and no new download inside failure_ttl.
        self.assertEqual(await self.cache.get(KEY, fetch), {1})
        await self.settle()
        self.assertEqual(fetch.await_count, 1)
        self.clock.now += 61
        fetch.side_effect = None
        fetch.return_value = {2}
        self.assertEqual(await self.cache.get(KEY, fetch), {1})
        await self.settle()
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(await self.cache.get(KEY, fetch), {2})

    async def test_failure_past_max_stale_drops_the_old_snapshot(self):
        self.cache.store[KEY] = (self.clock.now - 300 - 3601, {1})
        fetch = AsyncMock(side_effect=RuntimeError("synthetic failure"))
        self.assertIsNone(await self.cache.get(KEY, fetch))
        self.assertEqual(self.cache.store[KEY], (self.clock.now, None))


class ArrModulesUseTheSharedCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        # All of the module caches' state, not just the snapshots, so no retry
        # pause or in-flight download leaks into the next test.
        radarr._library.clear()
        sonarr._library.clear()

    async def _expired_snapshot_served(self, module, entry, getter, expected_old, payload, expected_new):
        import time
        key = "http://arr.invalid|synthetic"
        module._LIBRARY_CACHE[key] = (time.monotonic() - module._LIBRARY_TTL - 1, entry)
        response = MagicMock()
        response.json.return_value = payload
        client = AsyncMock()
        client.get.return_value = response
        with patch.object(module.httpx, "AsyncClient") as factory:
            factory.return_value.__aenter__.return_value = client
            self.assertEqual(await getter("http://arr.invalid/", "synthetic"), expected_old)
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertEqual(client.get.await_count, 1)
            self.assertEqual(await getter("http://arr.invalid/", "synthetic"), expected_new)
            self.assertEqual(client.get.await_count, 1)

    async def test_radarr_serves_expired_snapshot_and_refreshes(self):
        await self._expired_snapshot_served(
            radarr, ({1}, set()), radarr.get_all_movie_tmdb_ids, {1},
            [{"tmdbId": 2, "monitored": True}], {2})

    async def test_sonarr_serves_expired_snapshot_and_refreshes(self):
        await self._expired_snapshot_served(
            sonarr, ({1}, {10}, set(), set()), sonarr.get_all_series_ids, ({1}, {10}),
            [{"tmdbId": 2, "tvdbId": 20, "monitored": False}], ({2}, {20}))

    async def test_radarr_http_error_returns_none_without_snapshot(self):
        client = AsyncMock()
        client.get.side_effect = RuntimeError("synthetic failure")
        with patch.object(radarr.httpx, "AsyncClient") as factory:
            factory.return_value.__aenter__.return_value = client
            self.assertIsNone(await radarr.get_all_movie_tmdb_ids("http://arr.invalid", "synthetic"))
        self.assertEqual(radarr._LIBRARY_CACHE["http://arr.invalid|synthetic"][1], None)


if __name__ == "__main__":
    unittest.main()
