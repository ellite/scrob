"""A show's episode list is fetched once however many of its episodes are
looked up (#679)."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import plex

LEAVES = {"MediaContainer": {"Metadata": [{"parentIndex": 1, "index": 1, "ratingKey": "11"}]}}


class EpisodeLookupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        plex._episode_cache.clear()
        plex._episode_locks.clear()
        self.get = AsyncMock(return_value=LEAVES)
        self.get_item = AsyncMock(side_effect=lambda url, token, key: {"ratingKey": key})
        for name, mock in (
            ("_get", self.get),
            ("get_item", self.get_item),
            ("_get_tmdb_index", AsyncMock(return_value={"show": {5: "900"}, "movie": {}})),
        ):
            patcher = patch.object(plex, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _find(self, episode, token="t"):
        return await plex.find_episode_by_ids("http://plex", token, 5, 1, episode)

    async def test_many_lookups_make_one_request(self):
        results = await asyncio.gather(*[self._find(n) for n in range(1, 301)])
        self.assertEqual(results[0], {"ratingKey": "11"})
        self.assertEqual(results[1:], [None] * 299)
        self.assertEqual(self.get.await_count, 1)

    async def test_list_is_fetched_again_once_it_expires(self):
        await self._find(1)
        with patch.object(plex, "_INDEX_TTL", 0):
            await self._find(1)
        self.assertEqual(self.get.await_count, 2)

    async def test_another_token_gets_its_own_list(self):
        await self._find(1)
        await self._find(1, token="other")
        self.assertEqual(self.get.await_count, 2)

    async def test_a_failed_request_is_not_remembered(self):
        self.get.side_effect = [RuntimeError("down"), LEAVES]
        self.assertIsNone(await self._find(1))
        self.assertEqual(await self._find(1), {"ratingKey": "11"})


if __name__ == "__main__":
    unittest.main()
