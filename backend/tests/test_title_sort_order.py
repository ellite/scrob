"""A-Z sorting without leading articles: stored keys and the sorted pages
(My Movies, My Shows, library search, lists, progress)."""
import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import event, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from core.sort_title import sort_title
from core.translations import upsert_media_translation, upsert_show_translation
from models.base import Base, MediaType
from models.collection import Collection
from models.lists import List as ListModel, ListItem
from models.media import Media
from models.media_translation import MediaTranslation
from models.show import Show
from models.show_translation import ShowTranslation
from routers import history as history_router
from routers import lists as lists_router
from routers import media as media_router
from routers import shows as shows_router


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


class _CapturingSession:
    """Runs reads on a real SQLite session but records PostgreSQL upserts
    (ON CONFLICT ... DO UPDATE cannot run on SQLite) for inspection."""

    def __init__(self, db):
        self.db = db
        self.captured = []

    async def execute(self, stmt, *a, **kw):
        if hasattr(stmt, "on_conflict_do_update"):
            self.captured.append(stmt)
            res = MagicMock()
            res.scalars.return_value.all.return_value = []
            return res
        return await self.db.execute(stmt, *a, **kw)


def _compiled(stmt):
    c = stmt.compile(dialect=postgresql.dialect())
    return str(c), c.params


class _Db(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)


class StoredKeyTests(_Db):
    def test_media_and_show_keys_follow_the_title(self):
        m = Media(title="The Thing", media_type=MediaType.movie)
        self.assertEqual(m.sort_title, "thing")
        m.title = "A Bug's Life"
        self.assertEqual(m.sort_title, "bugs life")
        self.assertEqual(Show(title="The Wire").sort_title, "wire")

    async def test_translation_upserts_store_the_key_in_their_language(self):
        async with self.Session() as db:
            db.add_all([
                Media(id=1, title="The Godfather", media_type=MediaType.movie),
                Media(id=2, title="Die Hard", media_type=MediaType.movie),
                Show(id=1, title="The Wire"),
            ])
            await db.commit()
            cap = _CapturingSession(db)
            await upsert_media_translation(cap, 1, "de", title="Der Pate", overview=None)
            await upsert_media_translation(cap, 2, "de", title="Die Hard", overview=None)
            await upsert_media_translation(cap, 1, "fr", title=None, overview="x")
            await upsert_show_translation(cap, 1, "de", title="Die Drahtzieher", overview=None)
        for stmt, expected in zip(cap.captured, ["pate", "die hard", None, "drahtzieher"]):
            sql, params = _compiled(stmt)
            self.assertEqual(params["sort_title"], expected)
            # Also refreshed when the translation already exists.
            self.assertIn("sort_title = ", sql.split("DO UPDATE SET")[1])

    async def test_bulk_show_insert_stores_the_key(self):
        from routers import sync

        data = {
            "name": "The Wire", "original_name": "The Wire", "overview": "", "poster_path": None,
            "backdrop_path": None, "vote_average": 9, "status": "Ended", "tagline": "",
            "first_air_date": "2002-06-02", "last_air_date": "2008-03-09",
            "genres": [], "external_ids": {}, "seasons": [],
        }
        async with self.Session() as db:
            cap = _CapturingSession(db)
            with patch("routers.sync.tmdb.get_show", AsyncMock(return_value=data)):
                await sync.sync_shows_batch({"s1": 1438}, cap)
        self.assertEqual(len(cap.captured), 1)
        sql, params = _compiled(cap.captured[0])
        self.assertEqual(params["sort_title_m0"], "wire")
        self.assertIn("sort_title = excluded.sort_title", sql)


class CollectionTitleSortTests(_Db):
    async def add_movies(self, titles):
        async with self.Session() as db:
            for mid, title in titles.items():
                db.add(Media(id=mid, tmdb_id=mid, media_type=MediaType.movie, title=title))
            await db.flush()
            db.add_all([Collection(user_id=1, media_id=mid, added_at=datetime(2020, 1, 1)) for mid in titles])
            await db.commit()

    async def add_shows(self, titles):
        async with self.Session() as db:
            for sid, title in titles.items():
                db.add(Show(id=sid, tmdb_id=sid, title=title))
                db.add(Media(id=sid, tmdb_id=sid, media_type=MediaType.series, title=title))
            await db.flush()
            db.add_all([Collection(user_id=1, media_id=sid, added_at=datetime(2020, 1, 1)) for sid in titles])
            await db.commit()

    async def movies(self, lang=None):
        async with self.Session() as db:
            with patch.object(media_router, "enrich_with_state", AsyncMock()), \
                 patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=lang)):
                data = await media_router.list_media(
                    type=MediaType.movie, sort="title", page=1, page_size=30, genre=[], year=[],
                    watched=[], my_rating=[], in_list=None, db=db, current_user=SimpleNamespace(id=1))
        return [r["id"] for r in data["results"]]

    async def shows(self, lang=None, sort="title"):
        async with self.Session() as db:
            with patch.object(shows_router, "enrich_with_state", AsyncMock()), \
                 patch.object(shows_router, "get_user_metadata_language", AsyncMock(return_value=lang)):
                data = await shows_router.list_shows(
                    db=db, current_user=SimpleNamespace(id=1), sort=sort, page=1, page_size=30,
                    genre=[], year=[], status=[], watched=[], my_rating=[], in_list=None)
        return [r["id"] for r in data["results"]]

    async def test_my_movies_ignore_the_article(self):
        await self.add_movies({1: "Continental", 2: "batman", 3: "The Abyss"})
        self.assertEqual(await self.movies(), [3, 2, 1])

    async def test_my_movies_sort_by_the_translated_title(self):
        # "Der Pate" sorts under P in German, "The Godfather" under G otherwise.
        await self.add_movies({1: "Fargo", 2: "The Godfather", 3: "Taxi", 4: "Heat"})
        async with self.Session() as db:
            db.add_all([
                MediaTranslation(media_id=2, language="de", title="Der Pate",
                                 sort_title=sort_title("Der Pate", "de", "The Godfather")),
                # Another language must neither leak in nor duplicate rows.
                MediaTranslation(media_id=2, language="fr", title="Le Parrain",
                                 sort_title=sort_title("Le Parrain", "fr", "The Godfather")),
            ])
            await db.commit()
        self.assertEqual(await self.movies(lang="de"), [1, 4, 2, 3])  # Fargo, Heat, Pate, Taxi
        self.assertEqual(await self.movies(), [1, 2, 4, 3])  # Fargo, Godfather, Heat, Taxi

    async def test_translation_without_a_title_uses_the_english_key(self):
        await self.add_movies({1: "Fargo", 2: "The Godfather", 3: "Taxi"})
        async with self.Session() as db:
            db.add(MediaTranslation(media_id=2, language="de", title=None, sort_title=None))
            await db.commit()
        self.assertEqual(await self.movies(lang="de"), [1, 2, 3])

    async def test_rows_without_a_key_fall_back_to_the_title(self):
        await self.add_movies({1: "Zebra", 2: "Alpha", 3: "Middle"})
        async with self.Session() as db:
            await db.execute(update(Media).where(Media.id.in_([1, 2])).values(sort_title=None))
            await db.commit()
        self.assertEqual(await self.movies(), [2, 3, 1])

    async def test_my_shows_ignore_the_article(self):
        await self.add_shows({1: "Continental", 2: "Batman", 3: "The Abyss"})
        self.assertEqual(await self.shows(), [3, 2, 1])

    async def test_my_shows_sort_by_the_translated_title(self):
        await self.add_shows({1: "Fargo", 2: "The Wire", 3: "Taxi"})
        async with self.Session() as db:
            db.add(ShowTranslation(show_id=2, language="de", title="Die Drahtzieher",
                                   sort_title=sort_title("Die Drahtzieher", "de", "The Wire")))
            await db.commit()
        self.assertEqual(await self.shows(lang="de"), [2, 1, 3])  # Drahtzieher, Fargo, Taxi
        self.assertEqual(await self.shows(), [1, 3, 2])  # Fargo, Taxi, Wire

    async def test_my_shows_equal_keys_are_ordered_by_id(self):
        # "Thing" and "The Thing" share a key; the id must decide, or rows can
        # move between pages. SQLite happens to return ties in id order anyway,
        # so check the ORDER BY itself.
        await self.add_shows({5: "Thing", 3: "The Thing", 4: "Aaa"})
        statements = []

        def capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)

        event.listen(self.engine.sync_engine, "before_cursor_execute", capture)
        try:
            self.assertEqual(await self.shows(), [4, 3, 5])
            # Unknown sorts still fall back to A-Z.
            self.assertEqual(await self.shows(sort="bogus"), [4, 3, 5])
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", capture)
        orders = [s.split("ORDER BY")[1] for s in statements if "FROM shows" in s and "ORDER BY" in s]
        self.assertEqual(len(orders), 2)
        for order in orders:
            last_key = order.split("LIMIT")[0].split(",")[-1].strip()
            self.assertEqual(last_key, "shows.id")

    async def test_library_search_ignores_the_article(self):
        await self.add_movies({1: "The Matrix", 2: "Matrix Reloaded", 3: "A Matrix Story"})
        async with self.Session() as db:
            with patch.object(media_router, "_apply_search_translations", AsyncMock()):
                data = await media_router.search_media(
                    q="matrix", type="movie", year=None, page=1, in_library=True,
                    db=db, current_user=SimpleNamespace(id=1))
        # matrix, matrix reloaded, matrix story
        self.assertEqual([r["id"] for r in data["results"]], [1, 2, 3])


class ListTitleSortKeyTests(_Db):
    async def list_items(self, lang):
        async with self.Session() as db:
            db.add_all([
                Media(id=1, tmdb_id=1, media_type=MediaType.movie, title="The Godfather"),
                Media(id=2, tmdb_id=2, media_type=MediaType.movie, title="Die Hard"),
                Media(id=3, tmdb_id=3, media_type=MediaType.movie, title="The Abyss"),
                MediaTranslation(media_id=1, language="de", title="Der Pate"),
                MediaTranslation(media_id=2, language="de", title="Die Hard"),
                ListModel(id=1, user_id=1, name="L"),
            ])
            await db.flush()
            db.add_all([ListItem(list_id=1, media_id=m, sort_order=m) for m in (1, 2, 3)])
            await db.commit()
        async with self.Session() as db:
            with patch.object(lists_router, "_check_list_access", AsyncMock()), \
                 patch.object(lists_router, "enrich_with_state", AsyncMock()), \
                 patch.object(lists_router, "get_user_metadata_language", AsyncMock(return_value=lang)):
                data = await lists_router.get_list(list_id=1, db=db, current_user=SimpleNamespace(id=1))
        return {i["media"]["id"]: i["media"]["sort_title"] for i in data["items"]}

    async def test_list_items_carry_the_key_of_the_shown_title(self):
        self.assertEqual(await self.list_items("de"), {1: "pate", 2: "die hard", 3: "abyss"})

    async def test_list_items_without_a_language_use_english_rules(self):
        self.assertEqual(await self.list_items(None), {1: "godfather", 2: "die hard", 3: "abyss"})


class ProgressTitleSortTests(_Db):
    async def test_progress_a_z_ignores_the_article(self):
        seasons = {"seasons": [{"season_number": 1, "episode_count": 2, "air_date": "2000-01-01"}]}
        async with self.Session() as db:
            for sid, title in {1: "The Wire", 2: "Fargo", 3: "Westworld"}.items():
                db.add(Show(id=sid, tmdb_id=sid, title=title, status="Ended", tmdb_data=seasons))
                db.add(Media(id=10 + sid, media_type=MediaType.episode, title="Pilot",
                             show_id=sid, season_number=1, episode_number=1))
            await db.flush()
            db.add_all([Collection(user_id=1, media_id=10 + sid, added_at=datetime(2020, 1, 1))
                        for sid in (1, 2, 3)])
            await db.commit()
        async with self.Session() as db:
            data = await history_router.get_progress(
                type="collection", sort="title", hide_complete=False, page=1, page_size=60,
                db=db, current_user=SimpleNamespace(id=1))
        self.assertEqual([s["title"] for s in data["shows"]], ["Fargo", "Westworld", "The Wire"])


if __name__ == "__main__":
    unittest.main()
