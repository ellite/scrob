import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from core import tmdb, watch_providers
from models.base import Base
from models.profile import UserProfileData
from models.show import Show
from models.users import User
from routers import media as media_router


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    """JSONB is PostgreSQL-only and has no SQLite rendering of its own."""
    return "JSON"


NETFLIX = {"provider_id": 8, "provider_name": "Netflix", "logo_path": "/n.jpg"}
ARD = {"provider_id": 219, "provider_name": "ARD Mediathek", "logo_path": "/a.jpg"}
OTHER = {"provider_id": 99, "provider_name": "Other", "logo_path": None}


def _de(**offers) -> dict:
    return {"results": {"DE": offers, "US": {"flatrate": [NETFLIX]}}}


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.themoviedb.org/3/movie/1/watch/providers")
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status, request=request))


class AvailabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        watch_providers._offers_cache._store.clear()
        self.addCleanup(watch_providers._offers_cache._store.clear)
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        tables = [t.__table__ for t in (User, UserProfileData, Show)]
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tables))
        self.addAsyncCleanup(self.engine.dispose)
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.db.close)
        self.db.add_all([
            User(id=1, username="u", email="u@example.com", password_hash="x", api_key="k"),
            UserProfileData(user_id=1, country="DE", streaming_services=["8", "219"]),
        ])
        await self.db.commit()
        self.movie = self._patch(tmdb, "get_movie_watch_providers", AsyncMock())
        self.show = self._patch(tmdb, "get_show_watch_providers", AsyncMock())
        self.key = self._patch(media_router, "get_user_tmdb_key", AsyncMock(return_value="key"))
        self._patch(media_router, "check_tmdb_key", bool)

    def _patch(self, target, name, new):
        patcher = patch.object(target, name, new)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def _ask(self, *titles) -> dict:
        body = media_router.AvailabilityRequest(
            titles=[{"media_type": t, "tmdb_id": i, "season_number": s} for t, i, s in titles]
        )
        return await media_router.get_availability(body, self.db, SimpleNamespace(id=1))

    async def _available(self, *titles) -> list[bool | None]:
        return [r["available"] for r in (await self._ask(*titles))["results"]]

    async def test_only_the_picked_services_count_in_the_order_asked(self) -> None:
        answers = {1: _de(flatrate=[OTHER]), 2: _de(free=[ARD]), 3: _de(rent=[NETFLIX]), 4: _de(flatrate=[NETFLIX])}
        self.movie.side_effect = lambda tmdb_id, **kw: answers[tmdb_id]
        data = await self._ask(*(("movie", i, None) for i in (1, 2, 3, 4)))
        self.assertEqual([r["available"] for r in data["results"]], [False, True, False, True])
        self.assertEqual([s["name"] for s in data["results"][1]["sources"]], ["ARD Mediathek"])
        self.assertTrue(data["services_selected"])

    async def test_without_a_pick_the_answer_says_so(self) -> None:
        (await self.db.get(UserProfileData, 1)).streaming_services = []
        await self.db.commit()
        self.movie.return_value = _de(flatrate=[OTHER])
        data = await self._ask(("movie", 1, None))
        self.assertFalse(data["services_selected"])
        self.assertTrue(data["results"][0]["available"])

    async def test_a_failed_lookup_is_unknown_and_tried_again(self) -> None:
        self.movie.side_effect = [_http_error(500), _de(flatrate=[NETFLIX])]
        self.assertEqual(await self._available(("movie", 1, None)), [None])
        self.assertEqual(await self._available(("movie", 1, None)), [True])

    async def test_a_title_tmdb_does_not_have_is_unavailable_and_remembered(self) -> None:
        self.movie.side_effect = _http_error(404)
        for _ in range(2):
            self.assertEqual(await self._available(("movie", 1, None)), [False])
        self.movie.assert_awaited_once()

    async def test_without_a_tmdb_key_everything_is_unknown(self) -> None:
        self.key.return_value = None
        self.assertEqual(await self._available(("movie", 1, None)), [None])
        self.movie.assert_not_awaited()

    async def test_a_season_has_its_own_offers_and_is_asked_once(self) -> None:
        self.show.side_effect = lambda tmdb_id, season_number, **kw: _de(flatrate=[] if season_number == 4 else [NETFLIX])
        self.assertEqual(
            await self._available(("series", 7, None), ("series", 7, 4), ("series", 7, 4)), [True, False, False],
        )
        self.assertEqual(self.show.await_count, 2)

    async def test_tvdb_season_numbers_are_not_sent_to_tmdb(self) -> None:
        self.db.add(Show(id=5, tmdb_id=70, title="Show", canonical_source="tvdb"))
        await self.db.commit()
        self.show.return_value = _de(flatrate=[NETFLIX])
        self.assertEqual(await self._available(("series", 70, 12)), [True])
        self.assertIsNone(self.show.await_args.kwargs["season_number"])

    async def test_no_database_connection_is_held_while_tmdb_is_asked(self) -> None:
        held = []

        async def answer(tmdb_id, **kw):
            held.append(self.db.in_transaction())
            return _de()

        self.movie.side_effect = answer
        await self._ask(("movie", 1, None))
        self.assertEqual(held, [False])

    async def test_batches_are_limited_and_only_movies_and_shows_are_accepted(self) -> None:
        with self.assertRaises(ValidationError):
            await self._ask(*(("movie", i, None) for i in range(101)))
        with self.assertRaises(ValidationError):
            await self._ask(("person", 1, None))


if __name__ == "__main__":
    unittest.main()
