"""#321: /history narrowed to one show, one season, or one list's titles."""
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from models.base import MediaType, PrivacyLevel
from models.events import WatchEvent
from models.lists import List as ListModel, ListItem
from models.media import Media
from models.show import Show
from models.users import User
from routers import history as history_router


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class HistoryScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401
        from models.base import Base

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

        async with self.Session() as db:
            db.add_all([
                User(id=1, username="me", email="me@x", password_hash="x", api_key="k1"),
                User(id=2, username="other", email="o@x", password_hash="x", api_key="k2"),
            ])
            bb = Show(id=10, tmdb_id=1396, tvdb_id=81189, title="Breaking Bad")
            wire = Show(id=11, tmdb_id=1438, title="The Wire")
            db.add_all([bb, wire])
            await db.flush()
            self.bb_s1e1 = Media(media_type=MediaType.episode, title="Pilot", show_id=10, season_number=1, episode_number=1)
            self.bb_s2e1 = Media(media_type=MediaType.episode, title="Seven Thirty-Seven", show_id=10, season_number=2, episode_number=1)
            self.wire_e1 = Media(media_type=MediaType.episode, title="The Target", show_id=11, season_number=1, episode_number=1)
            self.movie = Media(tmdb_id=603, media_type=MediaType.movie, title="The Matrix")
            self.other_movie = Media(tmdb_id=604, media_type=MediaType.movie, title="Reloaded")
            self.bb_series = Media(tmdb_id=1396, media_type=MediaType.series, title="Breaking Bad")
            db.add_all([self.bb_s1e1, self.bb_s2e1, self.wire_e1, self.movie, self.other_movie, self.bb_series])
            await db.flush()
            day = 1
            # The S1 pilot watched twice: a rewatch must show up as its own entry.
            for media in (self.bb_s1e1, self.bb_s1e1, self.bb_s2e1, self.wire_e1, self.movie, self.other_movie):
                db.add(WatchEvent(user_id=1, media_id=media.id, completed=True, watched_at=datetime(2026, 1, day)))
                day += 1
            # Another user's play never leaks in.
            db.add(WatchEvent(user_id=2, media_id=self.bb_s1e1.id, completed=True, watched_at=datetime(2026, 2, 1)))
            self.my_list = ListModel(user_id=1, name="Mine")
            self.private_list = ListModel(user_id=2, name="Theirs", privacy_level=PrivacyLevel.private)
            db.add_all([self.my_list, self.private_list])
            await db.commit()

    async def _history(self, **filters):
        params = dict(page=1, page_size=50, type=None, q=None, my_rating=[], show_tmdb_id=None,
                      show_tvdb_id=None, season=None, list_id=None)
        params.update(filters)
        async with self.Session() as db:
            with patch.object(history_router, "enrich_with_state", AsyncMock()), \
                 patch.object(history_router, "get_user_metadata_language", AsyncMock(return_value=None)):
                return await history_router.get_history(
                    **params, db=db, current_user=SimpleNamespace(id=1, role="user"),
                )

    @staticmethod
    def _titles(out):
        return [r["media"]["title"] for r in out["results"]]

    async def test_show_history_has_every_play_newest_first(self):
        out = await self._history(show_tmdb_id=1396)
        self.assertEqual(self._titles(out), ["Seven Thirty-Seven", "Pilot", "Pilot"])
        self.assertEqual(out["scope"]["kind"], "show")
        self.assertEqual(out["scope"]["title"], "Breaking Bad")
        self.assertEqual(out["scope"]["seasons"], [1, 2])

    async def test_tvdb_id_and_season_narrow_the_show(self):
        out = await self._history(show_tvdb_id=81189, season=1)
        self.assertEqual(self._titles(out), ["Pilot", "Pilot"])
        self.assertEqual(out["total_results"], 2)

    async def test_list_history_covers_movies_whole_shows_and_seasons(self):
        async with self.Session() as db:
            db.add_all([
                ListItem(list_id=self.my_list.id, media_id=self.movie.id),
                ListItem(list_id=self.my_list.id, media_id=self.bb_series.id, season_number=2),
            ])
            await db.commit()
        out = await self._history(list_id=self.my_list.id)
        self.assertEqual(self._titles(out), ["The Matrix", "Seven Thirty-Seven"])
        self.assertEqual(out["scope"], {"kind": "list", "title": "Mine", "list_id": self.my_list.id, "is_watchlist": False})

        async with self.Session() as db:
            await db.execute(
                ListItem.__table__.update()
                .where(ListItem.media_id == self.bb_series.id)
                .values(season_number=None)
            )
            await db.commit()
        out = await self._history(list_id=self.my_list.id)
        self.assertEqual(self._titles(out), ["The Matrix", "Seven Thirty-Seven", "Pilot", "Pilot"])

    async def test_empty_list_has_no_history(self):
        out = await self._history(list_id=self.my_list.id)
        self.assertEqual(out["results"], [])

    async def test_private_and_missing_lists_are_refused(self):
        with self.assertRaises(HTTPException) as private:
            await self._history(list_id=self.private_list.id)
        self.assertEqual(private.exception.status_code, 403)
        with self.assertRaises(HTTPException) as missing:
            await self._history(list_id=99999)
        self.assertEqual(missing.exception.status_code, 404)

    async def test_unscoped_history_has_no_scope(self):
        out = await self._history()
        self.assertEqual(out["total_results"], 6)
        self.assertNotIn("scope", out)
