"""#187: hide single titles from Explore, and only from Explore."""
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from models.base import MediaType
from models.events import WatchEvent
from models.media import Media
from models.users import User, UserSettings
from routers import history as history_router
from routers import media as media_router
from routers import shows as shows_router


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


def _tmdb_page(*ids, total_pages=1):
    return {
        "page": 1,
        "total_pages": total_pages,
        "total_results": len(ids),
        "results": [{"id": i, "title": f"Movie {i}", "original_language": "en"} for i in ids],
    }


class ExploreHiddenTests(unittest.IsolatedAsyncioTestCase):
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
            await db.flush()
            # These older columns' quoted JSONB server defaults don't parse on
            # SQLite; the explore_hidden_* ones are left to their default.
            empty = dict(next_up_hidden_shows=[], dropped_shows=[], dropped_movies=[])
            db.add_all([UserSettings(user_id=1, **empty), UserSettings(user_id=2, **empty)])
            await db.commit()

    async def _settings(self, user_id):
        async with self.Session() as db:
            return (await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))).scalar_one()

    async def _hide(self, tmdb_id, media_type=MediaType.movie, user_id=1):
        async with self.Session() as db:
            await media_router.hide_from_explore(
                body=media_router.ExploreHideRequest(tmdb_id=tmdb_id, media_type=media_type),
                db=db, current_user=SimpleNamespace(id=user_id),
            )

    async def _explore(self, user_id=1, tmdb=None, **filters):
        params = dict(
            type=MediaType.movie, category="popular", page=1, genre=[], year=[], min_rating=None,
            status=None, original_language=None, exclude_language=[], exclude_genre=[],
            network=None, company=None, collection=[], watch=[], arr=[], in_list=[],
            my_rating=[], dropped=[], hidden=[],
        )
        params.update(filters)
        tmdb = tmdb or {}
        async with self.Session() as db:
            with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="key")), \
                 patch.object(media_router, "check_tmdb_key", return_value=True), \
                 patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
                 patch.object(media_router, "enrich_with_state", AsyncMock()), \
                 patch.object(media_router.tmdb, "get_popular_movies", AsyncMock(return_value=tmdb.get("popular", _tmdb_page()))), \
                 patch.object(media_router.tmdb, "discover_movies", AsyncMock(return_value=tmdb.get("discover", _tmdb_page()))):
                data = await media_router.get_tmdb_list(**params, db=db, current_user=SimpleNamespace(id=user_id))
        return [item["tmdb_id"] for item in data["results"]]

    async def test_hide_stores_the_tmdb_id_once_per_type(self):
        await self._hide(550)
        await self._hide(550)
        await self._hide(1396, MediaType.series)
        settings = await self._settings(1)
        self.assertEqual(settings.explore_hidden_movies, [550])
        self.assertEqual(settings.explore_hidden_shows, [1396])

    async def test_unhide_removes_only_that_title(self):
        await self._hide(550)
        await self._hide(551)
        async with self.Session() as db:
            await media_router.unhide_from_explore(
                tmdb_id=550, media_type=MediaType.movie, db=db, current_user=SimpleNamespace(id=1),
            )
        self.assertEqual((await self._settings(1)).explore_hidden_movies, [551])

    async def test_episodes_cannot_be_hidden(self):
        with self.assertRaises(HTTPException) as ctx:
            await self._hide(62085, MediaType.episode)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_hiding_stays_with_the_account(self):
        await self._hide(550)
        self.assertEqual((await self._settings(2)).explore_hidden_movies, [])
        page = {"popular": _tmdb_page(550, 551)}
        self.assertEqual(await self._explore(user_id=1, tmdb=page), [551])
        self.assertEqual(await self._explore(user_id=2, tmdb=page), [550, 551])

    async def test_explore_leaves_hidden_titles_out(self):
        await self._hide(550)
        self.assertEqual(await self._explore(tmdb={"popular": _tmdb_page(550, 551, 552)}), [551, 552])

    async def test_hidden_titles_stay_out_under_local_filters(self):
        # Local filters scan several TMDB pages and rebuild the pages.
        await self._hide(550)
        ids = await self._explore(tmdb={"popular": _tmdb_page(550, 551)}, collection=["out"])
        self.assertEqual(ids, [551])

    async def test_hidden_in_lists_only_the_hidden_titles(self):
        await self._hide(551)
        ids = await self._explore(tmdb={"popular": _tmdb_page(550, 551, 552)}, hidden=["in"])
        self.assertEqual(ids, [551])

    async def test_hidden_in_with_nothing_hidden_skips_tmdb(self):
        popular = AsyncMock(return_value=_tmdb_page(550))
        with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="key")), \
             patch.object(media_router, "check_tmdb_key", return_value=True), \
             patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
             patch.object(media_router, "enrich_with_state", AsyncMock()), \
             patch.object(media_router.tmdb, "get_popular_movies", popular):
            async with self.Session() as db:
                data = await media_router.get_tmdb_list(
                    type=MediaType.movie, category="popular", page=1, genre=[], year=[], min_rating=None,
                    status=None, original_language=None, exclude_language=[], exclude_genre=[],
                    network=None, company=None, collection=[], watch=[], arr=[], in_list=[],
                    my_rating=[], dropped=[], hidden=["in"], db=db, current_user=SimpleNamespace(id=1),
                )
        self.assertEqual(data["results"], [])
        popular.assert_not_awaited()

    async def test_show_detail_reports_the_hidden_state(self):
        await self._hide(1396, MediaType.series)

        async def detail(user_id):
            async with self.Session() as db:
                with patch.object(shows_router, "get_user_tmdb_key", AsyncMock(return_value="key")), \
                     patch.object(shows_router, "check_tmdb_key", return_value=True), \
                     patch.object(shows_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
                     patch.object(shows_router, "enrich_with_state", AsyncMock()), \
                     patch.object(shows_router, "get_where_to_watch", AsyncMock(return_value=[])), \
                     patch.object(shows_router.tmdb, "get_show", AsyncMock(return_value={"name": "Breaking Bad"})):
                    return await shows_router.get_show(1396, db=db, current_user=SimpleNamespace(id=user_id))

        self.assertTrue((await detail(1))["explore_hidden"])
        self.assertFalse((await detail(2))["explore_hidden"])

    async def test_a_movie_hidden_as_a_show_id_is_not_hidden(self):
        # Movie and show TMDB ids share one number space.
        await self._hide(550, MediaType.series)
        self.assertEqual(await self._explore(tmdb={"popular": _tmdb_page(550)}), [550])

    async def test_studio_pages_still_show_hidden_titles(self):
        await self._hide(550)
        ids = await self._explore(tmdb={"discover": _tmdb_page(550, 551)}, company=420)
        self.assertEqual(ids, [550, 551])

    async def test_history_still_shows_a_hidden_title(self):
        async with self.Session() as db:
            movie = Media(tmdb_id=550, media_type=MediaType.movie, title="Fight Club")
            db.add(movie)
            await db.flush()
            db.add(WatchEvent(user_id=1, media_id=movie.id, completed=True, watched_at=datetime(2026, 1, 1)))
            await db.commit()
        await self._hide(550)
        async with self.Session() as db:
            with patch.object(history_router, "enrich_with_state", AsyncMock()), \
                 patch.object(history_router, "get_user_metadata_language", AsyncMock(return_value=None)):
                data = await history_router.get_history(
                    page=1, page_size=50, type=None, q=None, show_tmdb_id=None,
                    show_tvdb_id=None, season=None, list_id=None,
                    db=db, current_user=SimpleNamespace(id=1, role="user"),
                )
        self.assertIn(550, [entry["media"]["tmdb_id"] for entry in data["results"]])


if __name__ == "__main__":
    unittest.main()
