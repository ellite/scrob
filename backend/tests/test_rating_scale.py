import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx

from core import simkl, trakt, wetrakr
from core.rating_scale import to_whole_rating

_REAL_ASYNC_CLIENT = httpx.AsyncClient


class ToWholeRatingTests(unittest.TestCase):
    """#592: half-point ratings are rounded the same way for every service."""

    def test_halves_round_up(self):
        # round() would give 6 for 6.5 but 8 for 7.5.
        self.assertEqual(to_whole_rating(6.5), 7)
        self.assertEqual(to_whole_rating(7.5), 8)
        self.assertEqual(to_whole_rating(2.5), 3)

    def test_whole_and_near_values(self):
        self.assertEqual(to_whole_rating(7.0), 7)
        self.assertEqual(to_whole_rating(7.4), 7)
        self.assertEqual(to_whole_rating(7.6), 8)

    def test_clamped_to_one_to_ten(self):
        self.assertEqual(to_whole_rating(0.0), 1)
        self.assertEqual(to_whole_rating(0.5), 1)
        self.assertEqual(to_whole_rating(9.5), 10)
        self.assertEqual(to_whole_rating(10.0), 10)
        self.assertEqual(to_whole_rating(10.6), 10)

    def test_returns_an_int(self):
        self.assertIs(type(to_whole_rating(8.5)), int)


def _capture(module):
    """Patch the module's httpx.AsyncClient and collect the JSON bodies sent."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    patcher = patch.object(
        module.httpx, "AsyncClient",
        side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
    )
    return patcher, bodies


class PushedRatingTests(unittest.IsolatedAsyncioTestCase):
    """Every push to an integer-only service sends 6.5 as 7, not 6."""

    async def test_trakt_single_pushes(self):
        patcher, bodies = _capture(trakt)
        with patcher:
            await trakt.set_movie_rating("cid", "tok", 550, 6.5)
            await trakt.set_show_rating("cid", "tok", 1399, 6.5)
            await trakt.set_season_rating("cid", "tok", 3572, 6.5)
        self.assertEqual(bodies[0]["movies"], [{"rating": 7, "ids": {"tmdb": 550}}])
        self.assertEqual(bodies[1]["shows"], [{"rating": 7, "ids": {"tmdb": 1399}}])
        self.assertEqual(bodies[2]["seasons"], [{"rating": 7, "ids": {"tmdb": 3572}}])

    async def test_trakt_batch_push(self):
        patcher, bodies = _capture(trakt)
        with patcher:
            await trakt.set_ratings_batch("cid", "tok", [(550, 6.5)], [(1399, 4.5)], [(3572, 0.5)])
        self.assertEqual(bodies[0]["movies"], [{"rating": 7, "ids": {"tmdb": 550}}])
        self.assertEqual(bodies[0]["shows"], [{"rating": 5, "ids": {"tmdb": 1399}}])
        self.assertEqual(bodies[0]["seasons"], [{"rating": 1, "ids": {"tmdb": 3572}}])

    async def test_simkl_single_pushes(self):
        patcher, bodies = _capture(simkl)
        with patcher:
            await simkl.set_movie_rating("cid", "tok", 550, 6.5)
            await simkl.set_show_rating("cid", "tok", 1399, 6.5)
        self.assertEqual(bodies[0]["movies"], [{"rating": 7, "ids": {"tmdb": 550}}])
        self.assertEqual(bodies[1]["shows"], [{"rating": 7, "ids": {"tmdb": 1399}}])

    async def test_simkl_batch_push(self):
        patcher, bodies = _capture(simkl)
        with patcher:
            await simkl.set_ratings_batch("cid", "tok", [(550, 6.5)], [(1399, 4.5)])
        self.assertEqual(bodies[0]["movies"], [{"rating": 7, "ids": {"tmdb": 550}}])
        self.assertEqual(bodies[0]["shows"], [{"rating": 5, "ids": {"tmdb": 1399}}])

    async def test_wetrakr_batch_push(self):
        patcher, bodies = _capture(wetrakr)
        with patcher:
            await wetrakr.set_ratings_batch("tok", [(550, 6.5)], [(1399, 4.5)])
        self.assertEqual(bodies[0]["movies"], [{"rating": 7, "ids": {"tmdb": 550}}])
        self.assertEqual(bodies[0]["shows"], [{"rating": 5, "ids": {"tmdb": 1399}}])


if __name__ == "__main__":
    unittest.main()
