"""POST /media/collect, /collect-season and /collect-show with an optional
collected_at, sent through real HTTP requests against an in-memory database."""
import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from core.timeutil import utcnow
from db import get_db
from dependencies import get_current_user_or_api_key
from models.base import MediaType
from models.collection import Collection
from models.media import Media
from models.show import Show
from models.users import User, UserSettings
from routers import media


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


MOVIE = {"tmdb_id": 550, "media_type": "movie"}
SEASON = {"series_tmdb_id": 1399, "season_number": 1}
SHOW = {"tmdb_id": 1399, "media_type": "series"}
SENT = "2024-05-01T10:00:00+02:00"
STORED = datetime(2024, 5, 1, 8, 0)
EARLIER = datetime(2020, 1, 1)


class CollectedAtTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base

        engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")  # deleting a Collection takes its files along
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(engine, expire_on_commit=False)
        self.addAsyncCleanup(engine.dispose)

        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            db.add(Show(
                id=7, tmdb_id=1399, tvdb_id=99, title="A Show",
                tmdb_data={"seasons": [{"season_number": 1}, {"season_number": 2}]},
            ))
            db.add(Media(id=1, tmdb_id=550, media_type=MediaType.movie, title="A Movie"))
            # Season 3 is one TheTVDB has and TMDB doesn't.
            for media_id, season, episode in ((11, 1, 1), (12, 1, 2), (21, 2, 1), (31, 3, 1)):
                db.add(Media(
                    id=media_id, tmdb_id=1000 + media_id, media_type=MediaType.episode, title="Episode",
                    show_id=7, season_number=season, episode_number=episode,
                ))
            await db.commit()

        app = FastAPI()
        app.include_router(media.router, prefix="/media")

        async def _override_db():
            async with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_user_or_api_key] = lambda: SimpleNamespace(id=1)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

        # With the season lookups failing, the endpoints use the episodes above.
        for target, replacement in (
            ("routers.media.get_user_tmdb_key", AsyncMock(return_value="key")),
            ("routers.shows.get_user_tvdb_key", AsyncMock(return_value="key")),
            ("core.tmdb.get_season", AsyncMock(side_effect=RuntimeError("offline"))),
            ("core.tvdb.get_series_episodes", AsyncMock(side_effect=RuntimeError("offline"))),
            ("core.tvdb.get_series", AsyncMock(return_value={})),
            ("core.tvdb.format_series", lambda *a, **kw: {"seasons": [{"season_number": 3}]}),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _collect(self, path, body, **extra):
        res = await self.client.post(f"/media/{path}", json={**body, **extra})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    async def _dates(self) -> dict[int, datetime]:
        async with self.Session() as db:
            return dict((await db.execute(select(Collection.media_id, Collection.added_at))).tuples().all())

    async def _add_collected(self, media_id):
        async with self.Session() as db:
            db.add(Collection(user_id=1, media_id=media_id, added_at=EARLIER))
            await db.commit()

    async def test_date_is_stored_as_naive_utc(self):
        for sent, stored in (
            (SENT, STORED),
            ("2024-05-01T08:00:00Z", STORED),
            ("2024-05-01T08:00:00", STORED),  # no offset: taken as UTC
            ("2024-05-01", datetime(2024, 5, 1)),
        ):
            with self.subTest(sent=sent):
                await self._collect("collect", MOVIE, collected_at=sent)
                self.assertEqual(await self._dates(), {1: stored})
                await self.client.delete("/media/collect", params=MOVIE)

    async def test_omitted_or_null_is_now(self):
        for extra in ({}, {"collected_at": None}):
            for path, body in (("collect", MOVIE), ("collect-season", SEASON)):
                with self.subTest(path=path, extra=extra):
                    await self._collect(path, body, **extra)
                    dates = await self._dates()
                    self.assertTrue(dates)
                    for added_at in dates.values():
                        self.assertLess(abs(utcnow() - added_at), timedelta(minutes=1))
                    await self.client.delete("/media/collect/all")

    async def test_unusable_dates_are_rejected(self):
        # The year 1 ones are .NET's empty date; with a positive offset it falls before year 1 in UTC.
        for sent in (
            "yesterday", "", "2024-13-01",
            "0001-01-01T00:00:00", "0001-01-01T00:00:00Z", "0001-01-01T00:00:00+01:00",
        ):
            for path, body in (("collect", MOVIE), ("collect-season", SEASON), ("collect-show", SHOW)):
                with self.subTest(path=path, sent=sent):
                    res = await self.client.post(f"/media/{path}", json={**body, "collected_at": sent})
                    self.assertEqual(res.status_code, 422, res.text)
        self.assertEqual(await self._dates(), {})

    async def test_collected_movie_keeps_its_date(self):
        await self._add_collected(1)
        result = await self._collect("collect", MOVIE, collected_at=SENT)
        self.assertEqual(result["message"], "Already in collection")
        self.assertEqual(await self._dates(), {1: EARLIER})

    async def test_season_dates_only_the_episodes_it_adds(self):
        await self._add_collected(11)
        await self._collect("collect-season", SEASON, collected_at=SENT)
        self.assertEqual(await self._dates(), {11: EARLIER, 12: STORED})

    async def test_show_dates_every_season(self):
        await self._collect("collect-show", SHOW, collected_at=SENT)
        self.assertEqual(await self._dates(), dict.fromkeys((11, 12, 21, 31), STORED))

    async def test_mdblist_push_sends_the_date(self):
        async with self.Session() as db:
            db.add(UserSettings(
                user_id=1, mdblist_api_key="key", mdblist_push_collection=True,
                # Their server defaults are Postgres literals SQLite can't read back.
                next_up_hidden_shows=[], dropped_shows=[], dropped_movies=[],
            ))
            await db.commit()
        with patch("core.mdblist.push_collection", AsyncMock()) as push:
            await self._collect("collect", MOVIE, collected_at=SENT)
        movies = push.await_args.args[1]["movies"]
        self.assertEqual([m["collected_at"] for m in movies], ["2024-05-01T08:00:00Z"])


if __name__ == "__main__":
    unittest.main()
