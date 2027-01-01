import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx

from core import simkl, trakt, wetrakr
from core.rating_scale import keeps_local_half, rating_for_export, to_whole_rating
from models.base import MediaType
from models.media import Media
from models.ratings import Rating
from routers.mdblist import _import_ratings
from routers.trakt import _apply_imported_rating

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


class KeepsLocalHalfTests(unittest.TestCase):
    def test_rounded_echo_of_a_half_is_kept(self):
        self.assertTrue(keeps_local_half(7.5, 8))
        self.assertTrue(keeps_local_half(6.5, 7.0))

    def test_a_different_remote_value_wins(self):
        self.assertFalse(keeps_local_half(7.5, 7))
        self.assertFalse(keeps_local_half(7.5, 9))

    def test_whole_or_missing_local_ratings_are_not_affected(self):
        self.assertFalse(keeps_local_half(7.0, 8))
        self.assertFalse(keeps_local_half(None, 8))


class RatingForExportTests(unittest.TestCase):
    def test_whole_ratings_stay_ints_and_halves_are_kept(self):
        self.assertEqual(rating_for_export(8.0), 8)
        self.assertIs(type(rating_for_export(8.0)), int)
        self.assertEqual(rating_for_export(7.5), 7.5)


def _rating(value: float) -> Rating:
    return Rating(user_id=1, media_id=1, season_number=None, rating=value)


def _movie() -> Media:
    return Media(id=1, tmdb_id=550, media_type=MediaType.movie, title="Fight Club")


class TraktPullKeepsHalfTests(unittest.TestCase):
    """#592: a local 7.5 is pushed to Trakt as 8; pulling that 8 back must not overwrite it."""

    def _apply(self, local: float, remote: int) -> tuple[bool, float]:
        current = _rating(local)
        existing = {(1, None): current}
        changed: dict = {}
        db = SimpleNamespace(add=MagicMock())
        result = _apply_imported_rating(
            db, 1, _movie(), None, {"rating": remote, "rated_at": "2026-12-01T00:00:00.000Z"}, existing, changed,
        )
        return result, current.rating

    def test_rounded_echo_keeps_the_half(self):
        self.assertEqual(self._apply(7.5, 8), (False, 7.5))

    def test_a_different_trakt_value_replaces_the_half(self):
        self.assertEqual(self._apply(7.5, 7), (True, 7.0))

    def test_whole_local_rating_is_replaced_as_before(self):
        self.assertEqual(self._apply(7.0, 8), (True, 8.0))


class MDBListPullKeepsHalfTests(unittest.IsolatedAsyncioTestCase):
    async def _import(self, local: float, remote: int) -> float:
        current = _rating(local)
        result = MagicMock()
        result.scalars.return_value.all.return_value = [current]
        transaction = MagicMock()
        transaction.__aenter__ = AsyncMock(return_value=None)
        transaction.__aexit__ = AsyncMock(return_value=False)
        db = SimpleNamespace(
            execute=AsyncMock(return_value=result),
            begin_nested=MagicMock(return_value=transaction),
            add=MagicMock(),
        )
        stats = {"ratings": 0, "skipped": 0, "errors": 0}
        payload = {"movies": [{"rating": remote, "rated_at": "2026-12-01T00:00:00Z", "movie": {"ids": {"tmdb": 550}}}]}
        with patch("routers.mdblist._resolve_media", AsyncMock(return_value=_movie())):
            await _import_ratings(db, user_id=1, payload=payload, api_key="k", external_cache={}, stats=stats)
        self.assertEqual(stats["errors"], 0)
        return current.rating

    async def test_rounded_echo_keeps_the_half(self):
        self.assertEqual(await self._import(7.5, 8), 7.5)

    async def test_a_different_value_replaces_the_half(self):
        self.assertEqual(await self._import(7.5, 7), 7.0)


if __name__ == "__main__":
    unittest.main()
