import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from models.lists import List as ListModel, ListItem
from routers import lists


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    """JSONB is PostgreSQL-only and has no SQLite rendering of its own."""
    return "JSON"



def _run_imports_inline(case, session_maker) -> None:
    """List imports run as background jobs. Make them finish before the
    endpoint call returns (so the surrounding mocks are still active) and
    refresh the returned payload's item_count from the DB."""
    import asyncio
    from sqlalchemy import func, select

    real_begin = lists._begin_import

    async def settled(db, user, lst, *args, **kwargs):
        out = await real_begin(db, user, lst, *args, **kwargs)
        await asyncio.gather(*list(lists._IMPORT_TASKS))
        out["import"] = lists._public_import_job(lists._IMPORT_JOBS[out["import"]["id"]])
        async with session_maker() as check:
            out["item_count"] = (await check.execute(
                select(func.count()).select_from(ListItem).where(ListItem.list_id == lst.id)
            )).scalar_one()
        return out

    for target, new in (("_begin_import", settled), ("_import_session", session_maker)):
        patcher = patch.object(lists, target, new)
        patcher.start()
        case.addCleanup(patcher.stop)
    case.addCleanup(lists._IMPORT_JOBS.clear)


class ParseTmdbListIdTests(unittest.TestCase):
    def test_bare_digits(self) -> None:
        self.assertEqual(lists._parse_tmdb_list_id("1"), 1)
        self.assertEqual(lists._parse_tmdb_list_id("  8290920  "), 8290920)

    def test_url_with_slug(self) -> None:
        self.assertEqual(
            lists._parse_tmdb_list_id("https://www.themoviedb.org/list/1-the-marvel-universe"), 1
        )

    def test_url_without_slug(self) -> None:
        self.assertEqual(lists._parse_tmdb_list_id("https://www.themoviedb.org/list/42"), 42)

    def test_bare_id_and_slug_without_domain(self) -> None:
        # What someone pastes if they copy just the end of the URL bar.
        self.assertEqual(lists._parse_tmdb_list_id("1-the-marvel-universe"), 1)
        self.assertEqual(lists._parse_tmdb_list_id("  42-some-list  "), 42)

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(lists._parse_tmdb_list_id("not a list at all"))
        self.assertIsNone(lists._parse_tmdb_list_id(""))
        self.assertIsNone(lists._parse_tmdb_list_id("the-marvel-universe"))


class FormatItemTests(unittest.TestCase):
    def _media(self, **fields) -> dict:
        from datetime import datetime
        from models.base import MediaType
        from models.media import Media

        item = ListItem(id=1, list_id=1, added_at=datetime(2027, 1, 1), sort_order=0)
        item.media = Media(id=1, tmdb_id=5, media_type=MediaType.movie, title="A Movie", **fields)
        return lists._format_item(item)["media"]

    def test_carries_what_the_list_filters_need(self) -> None:
        media = self._media(runtime=95, tmdb_data={"genres": ["Action", "Drama"], "status": "Released", "original_language": "fr"})
        self.assertEqual((media["runtime"], media["genres"]), (95, ["Action", "Drama"]))
        self.assertEqual((media["status"], media["original_language"]), ("Released", "fr"))

    def test_items_without_details_have_no_genres(self) -> None:
        for tmdb_data in (None, {}, {"genres": None}):
            media = self._media(tmdb_data=tmdb_data)
            self.assertEqual((media["runtime"], media["genres"]), (None, []))

    def test_an_episode_has_its_shows_genres(self) -> None:
        from datetime import datetime
        from models.base import MediaType
        from models.media import Media
        from models.show import Show

        for genres in (["Drama"], [{"id": 18, "name": "Drama"}]):
            item = ListItem(id=1, list_id=1, added_at=datetime(2027, 1, 1), sort_order=0)
            item.media = Media(id=1, tmdb_id=5, media_type=MediaType.episode, title="Pilot", runtime=50, tmdb_data={"runtime": 50})
            item.media.show = Show(id=1, tmdb_id=7, title="A Show", status="Ended", tmdb_data={"genres": genres})
            media = lists._format_item(item)["media"]
            self.assertEqual((media["genres"], media["status"]), (["Drama"], "Ended"))


MOVIE = {"id": 5, "title": "A Movie", "runtime": 95, "original_language": "fr", "genres": [{"id": 35, "name": "Comedy"}]}


class AddListItemDetailsTests(unittest.IsolatedAsyncioTestCase):
    """Titles on a list need their runtime, genres and language for the list's filters."""

    async def asyncSetUp(self) -> None:
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base
        from models.users import User

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            db.add(ListModel(id=1, user_id=1, name="Mine"))
            await db.commit()

    async def _add(self, media_type, **tmdb_answers) -> dict:
        async with self.Session() as db:
            with patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")), \
                 patch.multiple("core.tmdb", **{name: AsyncMock(**answer) for name, answer in tmdb_answers.items()}):
                item = await lists.add_list_item(
                    1, lists.ListItemAdd(tmdb_id=5, media_type=media_type), db=db, current_user=SimpleNamespace(id=1),
                )
        return item["media"]

    async def test_new_movie(self) -> None:
        media = await self._add("movie", get_movie={"return_value": MOVIE})
        self.assertEqual((media["runtime"], media["genres"]), (95, ["Comedy"]))

    async def test_new_show(self) -> None:
        show = {"id": 5, "name": "A Show", "genres": [{"id": 18, "name": "Drama"}]}
        media = await self._add("series", get_show={"return_value": show})
        self.assertEqual(media["genres"], ["Drama"])

    async def _known_movie_on_the_list(self, listed: bool, tmdb_data: dict | None = None) -> None:
        from models.base import MediaType
        from models.media import Media

        async with self.Session() as db:
            db.add(Media(id=9, tmdb_id=5, media_type=MediaType.movie, title="My Title", tmdb_data=tmdb_data))
            if listed:
                db.add(ListItem(list_id=1, media_id=9))
            await db.commit()

    async def test_known_movie_without_details_gets_them_when_added(self) -> None:
        await self._known_movie_on_the_list(listed=False)
        media = await self._add("movie", get_movie={"return_value": MOVIE})
        self.assertEqual((media["id"], media["runtime"], media["genres"]), (9, 95, ["Comedy"]))

    async def _open_the_list(self) -> dict:
        # The test's sessions share one connection, so the background work waits until this one is closed.
        background = []
        async with self.Session() as db:
            with patch.object(lists.asyncio, "create_task", background.append):
                result = await lists.get_list(1, db=db, current_user=await db.get(lists.User, 1))
        for work in background:
            await work
        return result["items"][0]["media"]

    async def _open_twice(self, get_movie: AsyncMock) -> dict:
        with patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")), \
             patch("routers.media.check_tmdb_key", return_value=True), \
             patch("db.AsyncSessionLocal", self.Session), patch("core.tmdb.get_movie", get_movie):
            self.assertIsNone((await self._open_the_list())["original_language"])
            return await self._open_the_list()

    async def test_opening_a_list_completes_older_titles_once(self) -> None:
        await self._known_movie_on_the_list(listed=True)
        get_movie = AsyncMock(return_value=MOVIE)
        media = await self._open_twice(get_movie)
        self.assertEqual((media["runtime"], media["genres"], media["original_language"]), (95, ["Comedy"], "fr"))
        get_movie.assert_awaited_once()

    async def test_details_that_once_failed_to_load_are_completed_too(self) -> None:
        # Enrichment leaves an empty dict behind when TMDB is down.
        await self._known_movie_on_the_list(listed=True, tmdb_data={})
        media = await self._open_twice(AsyncMock(return_value=MOVIE))
        self.assertEqual((media["runtime"], media["genres"], media["original_language"]), (95, ["Comedy"], "fr"))

    async def test_a_show_whose_row_has_everything_is_not_asked_about(self) -> None:
        from models.base import MediaType
        from models.media import Media
        from models.show import Show

        async with self.Session() as db:
            db.add(Show(id=1, tmdb_id=7, title="A Show", tmdb_data={"genres": ["Drama"], "original_language": "da"}))
            db.add(Media(id=1, tmdb_id=7, media_type=MediaType.series, title="A Show", tmdb_rating=8.0))
            db.add(ListItem(list_id=1, media_id=1))
            await db.commit()
        get_show = AsyncMock()
        with patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")), \
             patch("routers.media.check_tmdb_key", return_value=True), \
             patch("db.AsyncSessionLocal", self.Session), patch("core.tmdb.get_show", get_show):
            self.assertEqual((await self._open_the_list())["original_language"], "da")
        get_show.assert_not_awaited()

    async def test_a_title_that_only_lacks_its_language_keeps_everything_else(self) -> None:
        await self._known_movie_on_the_list(listed=True, tmdb_data={"genres": ["Drama"]})
        media = await self._open_twice(AsyncMock(return_value=MOVIE))
        self.assertEqual((media["title"], media["genres"], media["original_language"]), ("My Title", ["Drama"], "fr"))

    async def test_a_title_tmdb_no_longer_has_is_not_asked_about_again(self) -> None:
        await self._known_movie_on_the_list(listed=True, tmdb_data={"genres": ["Drama"]})
        gone = httpx.HTTPStatusError("gone", request=httpx.Request("GET", "http://tmdb"), response=httpx.Response(404))
        get_movie = AsyncMock(side_effect=gone)
        self.assertIsNone((await self._open_twice(get_movie))["original_language"])
        get_movie.assert_awaited_once()

    async def test_an_outage_is_tried_again_on_the_next_visit(self) -> None:
        await self._known_movie_on_the_list(listed=True, tmdb_data={"genres": ["Drama"]})
        get_movie = AsyncMock(side_effect=[RuntimeError("down"), MOVIE])
        await self._open_twice(get_movie)
        self.assertEqual((await self._open_the_list())["original_language"], "fr")

    async def test_a_show_without_details_of_its_own_has_its_show_rows_genres(self) -> None:
        # Shows known only to TheTVDB keep their details on the Show row.
        from models.base import MediaType
        from models.media import Media
        from models.show import Show

        async with self.Session() as db:
            db.add(Show(id=1, tvdb_id=7, title="A Show", status="Ended", tmdb_data={"genres": ["Drama"], "original_language": "da"}))
            db.add(Media(id=1, tvdb_id=7, media_type=MediaType.series, title="A Show"))
            db.add(ListItem(list_id=1, media_id=1))
            await db.commit()
            user = await db.get(lists.User, 1)
            result = await lists.get_list(1, db=db, current_user=user)
        media = result["items"][0]["media"]
        self.assertEqual((media["genres"], media["status"], media["original_language"]), (["Drama"], "Ended", "da"))


class ImportTmdbListTests(unittest.IsolatedAsyncioTestCase):
    """Real-SQLite regression coverage for #442: TMDB responses/media
    resolution are mocked, but the List/ListItem persistence (the find-or-
    create-by-tmdb_list_id lookup and the dedup-on-re-import logic) runs
    against a real DB, the same reasoning as FindLocalShowForTvdbTests -
    those are exactly the kind of WHERE-clause bugs a fake DB double can't
    catch."""

    async def asyncSetUp(self) -> None:
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        _run_imports_inline(self, self.Session)

        from models.users import User
        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            await db.commit()

    @staticmethod
    def _page(name: str, results: list[dict], total_pages: int = 1) -> dict:
        return {"name": name, "description": "A test list", "total_pages": total_pages, "results": results}

    async def test_creates_list_and_resolves_items(self) -> None:
        from models.media import Media
        from models.base import MediaType

        async def fake_movie(db, tmdb_id, title, api_key):
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
            db.add(m)
            await db.flush()
            return m

        async def fake_series(db, tmdb_id, title, api_key):
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.series, title=title)
            db.add(m)
            await db.flush()
            return m

        page = self._page("The Marvel Universe", [
            {"id": 986056, "title": "Thunderbolts*", "media_type": "movie"},
            {"id": 1396, "name": "Breaking Bad", "media_type": "tv"},
            {"id": 999, "name": "A Person", "media_type": "person"},  # skipped - not movie/tv
        ])

        async with self.Session() as db:
            with patch("core.tmdb.get_list", AsyncMock(return_value=page)), \
                 patch("routers.trakt._get_or_create_movie_media", AsyncMock(side_effect=fake_movie)), \
                 patch("routers.trakt._get_or_create_series_media", AsyncMock(side_effect=fake_series)), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")):
                result = await lists.import_tmdb_list(
                    lists.TmdbListImport(list_id_or_url="https://www.themoviedb.org/list/1-the-marvel-universe"),
                    db=db, current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(result["name"], "The Marvel Universe")
        self.assertEqual(result["item_count"], 2)  # person entry skipped

        async with self.Session() as db:
            from sqlalchemy import select
            lst = (await db.execute(select(ListModel).where(ListModel.tmdb_list_id == 1))).scalar_one()
            self.assertEqual(lst.user_id, 1)
            items = (await db.execute(select(ListItem).where(ListItem.list_id == lst.id))).scalars().all()
            self.assertEqual(len(items), 2)

    async def test_reimport_is_idempotent_and_adds_only_new_items(self) -> None:
        from models.media import Media
        from models.base import MediaType

        async def fake_movie(db, tmdb_id, title, api_key):
            existing = (await db.execute(
                __import__("sqlalchemy").select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.movie)
            )).scalars().first()
            if existing:
                return existing
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
            db.add(m)
            await db.flush()
            return m

        first_page = self._page("List", [{"id": 1, "title": "Movie One", "media_type": "movie"}])
        second_page = self._page("List", [
            {"id": 1, "title": "Movie One", "media_type": "movie"},
            {"id": 2, "title": "Movie Two", "media_type": "movie"},
        ])

        async with self.Session() as db:
            with patch("core.tmdb.get_list", AsyncMock(return_value=first_page)), \
                 patch("routers.trakt._get_or_create_movie_media", AsyncMock(side_effect=fake_movie)), \
                 patch("routers.trakt._get_or_create_series_media", AsyncMock()), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")):
                first = await lists.import_tmdb_list(
                    lists.TmdbListImport(list_id_or_url="1"), db=db, current_user=SimpleNamespace(id=1),
                )

        async with self.Session() as db:
            with patch("core.tmdb.get_list", AsyncMock(return_value=second_page)), \
                 patch("routers.trakt._get_or_create_movie_media", AsyncMock(side_effect=fake_movie)), \
                 patch("routers.trakt._get_or_create_series_media", AsyncMock()), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")):
                second = await lists.import_tmdb_list(
                    lists.TmdbListImport(list_id_or_url="1"), db=db, current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(first["id"], second["id"], "re-import must reuse the same local list")
        self.assertEqual(first["item_count"], 1)
        self.assertEqual(second["item_count"], 2)


    async def test_item_cap_is_configurable_and_truncation_reported(self) -> None:
        from models.media import Media
        from models.base import MediaType

        async def fake_movie(db, tmdb_id, title, api_key):
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
            db.add(m)
            await db.flush()
            return m

        page = self._page("Big", [
            {"id": n, "title": f"Movie {n}", "media_type": "movie"} for n in (1, 2, 3)
        ])
        page["total_results"] = 3

        async with self.Session() as db:
            with patch.dict("os.environ", {"LIST_IMPORT_MAX_ITEMS": "2"}), \
                 patch("core.tmdb.get_list", AsyncMock(return_value=page)), \
                 patch("routers.trakt._get_or_create_movie_media", AsyncMock(side_effect=fake_movie)), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")):
                result = await lists.import_tmdb_list(
                    lists.TmdbListImport(list_id_or_url="1"), db=db, current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(result["item_count"], 2)
        self.assertTrue(result["import"]["truncated"])
        self.assertEqual(result["import"]["limit"], 2)
        self.assertEqual(result["import"]["status"], "completed")

    async def test_job_status_is_private_to_its_owner(self) -> None:
        page = self._page("L", [])
        async with self.Session() as db:
            with patch("core.tmdb.get_list", AsyncMock(return_value=page)), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-key")):
                result = await lists.import_tmdb_list(
                    lists.TmdbListImport(list_id_or_url="1"), db=db, current_user=SimpleNamespace(id=1),
                )
        job_id = result["import"]["id"]
        mine = await lists.get_import_job(job_id, current_user=SimpleNamespace(id=1))
        self.assertEqual(mine["status"], "completed")
        self.assertFalse(mine["truncated"])
        with self.assertRaises(Exception) as ctx:
            await lists.get_import_job(job_id, current_user=SimpleNamespace(id=2))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 404)


class ParseTvdbListRefTests(unittest.TestCase):
    def test_bare_digits(self) -> None:
        self.assertEqual(lists._parse_tvdb_list_ref("13131"), "13131")

    def test_numeric_url(self) -> None:
        self.assertEqual(lists._parse_tvdb_list_ref("https://www.thetvdb.com/lists/13131"), "13131")

    def test_bare_slug(self) -> None:
        # "Official" TVDB lists have no numeric id in their own URL at all.
        self.assertEqual(lists._parse_tvdb_list_ref("marvel-cinematic-universe"), "marvel-cinematic-universe")

    def test_slug_url(self) -> None:
        self.assertEqual(
            lists._parse_tvdb_list_ref("https://www.thetvdb.com/lists/marvel-cinematic-universe"),
            "marvel-cinematic-universe",
        )

    def test_garbage_returns_none(self) -> None:
        self.assertIsNone(lists._parse_tvdb_list_ref("not a list at all"))  # contains spaces
        self.assertIsNone(lists._parse_tvdb_list_ref(""))


class ImportTvdbListTests(unittest.IsolatedAsyncioTestCase):
    """Real-SQLite regression coverage for the TVDB list importer (#442
    follow-up) - same reasoning as ImportTmdbListTests. TVDB entities are
    {seriesId, movieId} with no title/tmdb_id of their own, so each one is
    resolved through a separate (mocked here) TVDB call before it can be
    handed to the same TMDB-keyed media pipeline the TMDB importer uses."""

    async def asyncSetUp(self) -> None:
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        _run_imports_inline(self, self.Session)

        from models.users import User
        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            await db.commit()

    async def test_resolves_series_and_movie_entities_skips_unmatched(self) -> None:
        from models.media import Media
        from models.base import MediaType

        async def fake_movie(db, tmdb_id, title, api_key):
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
            db.add(m)
            await db.flush()
            return m

        async def fake_series(db, tmdb_id, title, api_key):
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.series, title=title)
            db.add(m)
            await db.flush()
            return m

        list_data = {
            "name": "Best of the Best Franchise",
            "overview": "A test list",
            "entities": [
                {"order": 1, "seriesId": 361701, "movieId": None},
                {"order": 2, "seriesId": None, "movieId": 9967},
                {"order": 3, "seriesId": 555, "movieId": None},  # no TMDB cross-id - skipped
            ],
        }

        async def fake_series_cross_id(tvdb_id, api_key):
            return {361701: 17174, 555: None}.get(tvdb_id)

        async def fake_movie_cross_id(tvdb_id, api_key):
            return {9967: 550}.get(tvdb_id)

        async with self.Session() as db:
            with patch("core.tvdb.get_list", AsyncMock(return_value=list_data)), \
                 patch("core.tvdb.get_series_tmdb_cross_id", AsyncMock(side_effect=fake_series_cross_id)), \
                 patch("core.tvdb.get_movie_tmdb_cross_id", AsyncMock(side_effect=fake_movie_cross_id)), \
                 patch("routers.trakt._get_or_create_movie_media", AsyncMock(side_effect=fake_movie)), \
                 patch("routers.trakt._get_or_create_series_media", AsyncMock(side_effect=fake_series)), \
                 patch("routers.shows.get_user_tvdb_key", AsyncMock(return_value="fake-tvdb-key")), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-tmdb-key")):
                result = await lists.import_tvdb_list(
                    lists.TvdbListImport(list_id_or_url="6514"), db=db, current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(result["name"], "Best of the Best Franchise")
        self.assertEqual(result["item_count"], 2)  # the no-cross-id entity was skipped

        async with self.Session() as db:
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            lst = (await db.execute(select(ListModel).where(ListModel.tvdb_list_id == 6514))).scalar_one()
            items = (await db.execute(
                select(ListItem).options(selectinload(ListItem.media)).where(ListItem.list_id == lst.id)
            )).scalars().all()
            tmdb_ids = {item.media.tmdb_id for item in items}
            self.assertEqual(tmdb_ids, {17174, 550})

    async def test_missing_tmdb_key_is_rejected(self) -> None:
        async with self.Session() as db:
            with patch("routers.shows.get_user_tvdb_key", AsyncMock(return_value="fake-tvdb-key")), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value=None)):
                with self.assertRaises(Exception) as ctx:
                    await lists.import_tvdb_list(
                        lists.TvdbListImport(list_id_or_url="6514"), db=db, current_user=SimpleNamespace(id=1),
                    )
                self.assertEqual(getattr(ctx.exception, "status_code", None), 400)

    async def test_slug_only_list_resolves_via_slug_lookup(self) -> None:
        # "Official" TVDB lists (e.g. Marvel Cinematic Universe) have no
        # numeric id in their own URL at all - the importer has to resolve
        # the slug to an id first via a separate TVDB call.
        list_data = {
            "name": "Marvel Cinematic Universe",
            "overview": None,
            "entities": [{"order": 1, "seriesId": 361701, "movieId": None}],
        }

        async def fake_series(db, tmdb_id, title, api_key):
            from models.media import Media
            from models.base import MediaType
            m = Media(tmdb_id=tmdb_id, media_type=MediaType.series, title=title)
            db.add(m)
            await db.flush()
            return m

        async with self.Session() as db:
            with patch("core.tvdb.get_list_id_by_slug", AsyncMock(return_value=4)) as slug_lookup, \
                 patch("core.tvdb.get_list", AsyncMock(return_value=list_data)) as get_list, \
                 patch("core.tvdb.get_series_tmdb_cross_id", AsyncMock(return_value=17174)), \
                 patch("routers.trakt._get_or_create_series_media", AsyncMock(side_effect=fake_series)), \
                 patch("routers.shows.get_user_tvdb_key", AsyncMock(return_value="fake-tvdb-key")), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-tmdb-key")):
                result = await lists.import_tvdb_list(
                    lists.TvdbListImport(list_id_or_url="https://www.thetvdb.com/lists/marvel-cinematic-universe"),
                    db=db, current_user=SimpleNamespace(id=1),
                )

        slug_lookup.assert_awaited_once_with("marvel-cinematic-universe", "fake-tvdb-key")
        get_list.assert_awaited_once_with(4, "fake-tvdb-key")  # resolved id, not the slug
        self.assertEqual(result["name"], "Marvel Cinematic Universe")
        self.assertEqual(result["item_count"], 1)

    async def test_unresolvable_slug_is_404(self) -> None:
        async with self.Session() as db:
            with patch("core.tvdb.get_list_id_by_slug", AsyncMock(return_value=None)), \
                 patch("routers.shows.get_user_tvdb_key", AsyncMock(return_value="fake-tvdb-key")), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-tmdb-key")):
                with self.assertRaises(Exception) as ctx:
                    await lists.import_tvdb_list(
                        lists.TvdbListImport(list_id_or_url="no-such-list"), db=db, current_user=SimpleNamespace(id=1),
                    )
                self.assertEqual(getattr(ctx.exception, "status_code", None), 404)


class ParseImdbListIdTests(unittest.TestCase):
    def test_bare_id(self) -> None:
        self.assertEqual(lists._parse_imdb_list_id("ls055592025"), "ls055592025")
        self.assertEqual(lists._parse_imdb_list_id("  LS055592025  "), "ls055592025")

    def test_list_url(self) -> None:
        self.assertEqual(
            lists._parse_imdb_list_id("https://www.imdb.com/list/ls055592025/?ref_=ext_shr_lnk"),
            "ls055592025",
        )

    def test_other_imdb_ids_and_garbage_are_rejected(self) -> None:
        self.assertIsNone(lists._parse_imdb_list_id("tt0111161"))
        self.assertIsNone(lists._parse_imdb_list_id("https://www.imdb.com/title/tt0111161/"))
        self.assertIsNone(lists._parse_imdb_list_id("not a list"))


class ImportImdbListTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        _run_imports_inline(self, self.Session)

        from models.users import User
        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            await db.commit()

    async def test_paginates_resolves_movies_and_series_and_skips_episodes(self) -> None:
        from models.base import MediaType
        from models.media import Media

        async def fake_movie(db, tmdb_id, title, api_key):
            media = Media(tmdb_id=tmdb_id, imdb_id="tt-movie", media_type=MediaType.movie, title=title)
            db.add(media)
            await db.flush()
            return media

        async def fake_series(db, tmdb_id, title, api_key):
            media = Media(tmdb_id=tmdb_id, imdb_id="tt-series", media_type=MediaType.series, title=title)
            db.add(media)
            await db.flush()
            return media

        page_one = {
            "name": {"originalText": "IMDb Favourites"},
            "description": {"originalText": {"plainText": "A public test list"}},
            "titleListItemSearch": {
                "edges": [
                    {"title": {"id": "tt0137523", "titleText": {"text": "Fight Club"}, "titleType": {"id": "movie"}}},
                    {"title": {"id": "tt0903747", "titleText": {"text": "Breaking Bad"}, "titleType": {"id": "tvSeries"}}},
                ],
                "pageInfo": {"hasNextPage": True, "endCursor": "next-page"},
            },
        }
        page_two = {
            "name": page_one["name"],
            "description": page_one["description"],
            "titleListItemSearch": {
                "edges": [
                    {"title": {"id": "tt0959621", "titleText": {"text": "Pilot"}, "titleType": {"id": "tvEpisode"}}},
                ],
                "pageInfo": {"hasNextPage": False, "endCursor": None},
            },
        }

        async def fake_find(imdb_id, source, api_key=None):
            return {
                "tt0137523": {"movie_results": [{"id": 550}]},
                "tt0903747": {"tv_results": [{"id": 1396}]},
                "tt0959621": {"tv_episode_results": [{"id": 62085}]},
            }[imdb_id]

        async with self.Session() as db:
            with patch("core.imdb.get_public_list_page", AsyncMock(side_effect=[page_one, page_two])) as get_page, \
                 patch("core.tmdb.find_by_external_id", AsyncMock(side_effect=fake_find)), \
                 patch("routers.trakt._get_or_create_movie_media", AsyncMock(side_effect=fake_movie)), \
                 patch("routers.trakt._get_or_create_series_media", AsyncMock(side_effect=fake_series)), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="fake-tmdb-key")):
                result = await lists.import_imdb_list(
                    lists.ImdbListImport(list_id_or_url="https://www.imdb.com/list/ls055592025/"),
                    db=db,
                    current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(result["name"], "IMDb Favourites")
        self.assertEqual(result["item_count"], 2)
        self.assertEqual(get_page.await_count, 2)
        self.assertEqual(get_page.await_args_list[1].kwargs["after"], "next-page")

        async with self.Session() as db:
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            lst = (await db.execute(
                select(ListModel).where(ListModel.imdb_list_id == "ls055592025")
            )).scalar_one()
            items = (await db.execute(
                select(ListItem).options(selectinload(ListItem.media)).where(ListItem.list_id == lst.id)
            )).scalars().all()
            self.assertEqual({item.media.tmdb_id for item in items}, {550, 1396})

    async def test_missing_tmdb_key_is_rejected_before_fetching_imdb(self) -> None:
        async with self.Session() as db:
            with patch("routers.media.get_user_tmdb_key", AsyncMock(return_value=None)), \
                 patch("core.imdb.get_public_list_page", AsyncMock()) as get_page:
                with self.assertRaises(Exception) as ctx:
                    await lists.import_imdb_list(
                        lists.ImdbListImport(list_id_or_url="ls055592025"),
                        db=db,
                        current_user=SimpleNamespace(id=1),
                    )
                self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
                get_page.assert_not_awaited()


class ParseMdblistListRefTests(unittest.TestCase):
    def test_numeric_id(self) -> None:
        self.assertEqual(lists._parse_mdblist_list_ref("12345"), "12345")

    def test_url_and_bare_username_slug(self) -> None:
        self.assertEqual(
            lists._parse_mdblist_list_ref(
                "https://www.mdblist.com/lists/LinasPurinis/most-popular-movies-top-20/"
            ),
            "linaspurinis/most-popular-movies-top-20",
        )
        self.assertEqual(
            lists._parse_mdblist_list_ref("Alice/My-Favourites"),
            "alice/my-favourites",
        )

    def test_non_ascii_and_percent_encoded_slugs(self) -> None:
        self.assertEqual(
            lists._parse_mdblist_list_ref("https://mdblist.com/lists/Alice/Pr\u00e9f\u00e9r\u00e9s"),
            "alice/pr\u00e9f\u00e9r\u00e9s",
        )
        self.assertEqual(
            lists._parse_mdblist_list_ref(
                "https://mdblist.com/lists/alice/pr%C3%A9f%C3%A9r%C3%A9s/?x=1"
            ),
            "alice/pr\u00e9f\u00e9r\u00e9s",
        )
        self.assertEqual(
            lists._parse_mdblist_list_ref("alice/pr\u00e9f\u00e9r\u00e9s"),
            "alice/pr\u00e9f\u00e9r\u00e9s",
        )

    def test_garbage_is_rejected(self) -> None:
        self.assertIsNone(lists._parse_mdblist_list_ref("just-a-slug"))
        self.assertIsNone(lists._parse_mdblist_list_ref("https://mdblist.com/search"))


class ImportMdblistListTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        _run_imports_inline(self, self.Session)

        from models.global_settings import GlobalSettings
        from models.users import User, UserSettings
        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            db.add(UserSettings(
                user_id=1,
                mdblist_api_key=None,
                next_up_hidden_shows=[],
                dropped_shows=[],
                dropped_movies=[],
            ))
            db.add(GlobalSettings(id=1, mdblist_api_key="global-mdb-key"))
            await db.commit()

    async def test_imports_mixed_list_with_global_key(self) -> None:
        from models.base import MediaType
        from models.media import Media

        async def fake_resolve(db, kind, entry, api_key, external_cache):
            media_type = MediaType.movie if kind == "movies" else MediaType.series
            media = Media(
                tmdb_id=entry["id"],
                media_type=media_type,
                title=entry["title"],
            )
            db.add(media)
            await db.flush()
            return media

        list_data = {"id": 42, "name": "Mixed favourites", "private": False}
        items = {
            "movies": [{"id": 550, "title": "Fight Club"}],
            "shows": [{"id": 1396, "title": "Breaking Bad"}],
        }

        async with self.Session() as db:
            with patch("core.mdblist.get_list", AsyncMock(return_value=list_data)) as get_list, \
                 patch("core.mdblist.get_list_items", AsyncMock(return_value=items)) as get_items, \
                 patch("routers.mdblist._resolve_media", AsyncMock(side_effect=fake_resolve)), \
                 patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="tmdb-key")):
                result = await lists.import_mdblist_list(
                    lists.MdblistListImport(
                        list_id_or_url="https://mdblist.com/lists/alice/mixed-favourites"
                    ),
                    db=db,
                    current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(result["name"], "Mixed favourites")
        self.assertEqual(result["item_count"], 2)
        get_list.assert_awaited_once_with("global-mdb-key", "alice/mixed-favourites")
        get_items.assert_awaited_once_with(
            "global-mdb-key", "alice/mixed-favourites", max_items=10001
        )

        async with self.Session() as db:
            from sqlalchemy import select
            lst = (await db.execute(
                select(ListModel).where(ListModel.mdblist_slug == "list:42")
            )).scalar_one()
            self.assertEqual(lst.user_id, 1)
            item_count = len((await db.execute(
                select(ListItem).where(ListItem.list_id == lst.id)
            )).scalars().all())
            self.assertEqual(item_count, 2)


class ClearAllListsTests(unittest.IsolatedAsyncioTestCase):
    async def test_deletes_every_list_owned_by_the_user(self) -> None:
        db = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())

        response = await lists.clear_all_lists(db=db, current_user=SimpleNamespace(id=7))

        self.assertEqual(response["status"], "ok")
        tables = [call.args[0].table.name for call in db.execute.await_args_list]
        self.assertEqual(tables[0], ListModel.__tablename__)
        db.commit.assert_awaited_once()

    async def test_also_resets_watchlist_baselines(self) -> None:
        # The watchlist is gone, so its baselines must be too - or the next
        # reconcile reads every synced title as removed in Scrob.
        db = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())

        await lists.clear_all_lists(db=db, current_user=SimpleNamespace(id=7))

        tables = [call.args[0].table.name for call in db.execute.await_args_list]
        self.assertEqual(tables, ["lists", "user_settings", "media_server_connections"])


class UpdateWatchlistTests(unittest.IsolatedAsyncioTestCase):
    def _db(self, lst):
        found = SimpleNamespace(scalar_one_or_none=lambda: lst, scalar_one=lambda: lst)
        return SimpleNamespace(execute=AsyncMock(return_value=found), commit=AsyncMock())

    def _watchlist(self):
        return SimpleNamespace(
            id=3, user_id=7, name="Watchlist", description=None, privacy_level="private",
            is_watchlist=True, items=[], trakt_slug=None, mdblist_slug=None,
        )

    async def test_watchlist_cannot_be_renamed(self) -> None:
        from fastapi import HTTPException
        from routers.lists import ListUpdate

        lst = self._watchlist()
        with self.assertRaises(HTTPException) as ctx:
            await lists.update_list(3, ListUpdate(name="Mine"), db=self._db(lst), current_user=SimpleNamespace(id=7))

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(lst.name, "Watchlist")

    async def test_watchlist_cannot_be_made_public(self) -> None:
        from fastapi import HTTPException
        from routers.lists import ListUpdate

        lst = self._watchlist()
        with self.assertRaises(HTTPException) as ctx:
            await lists.update_list(3, ListUpdate(privacy_level="public"), db=self._db(lst), current_user=SimpleNamespace(id=7))

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(lst.privacy_level, "private")

    async def test_watchlist_accepts_unchanged_values_and_a_description(self) -> None:
        from routers.lists import ListUpdate

        lst = self._watchlist()
        db = self._db(lst)
        with patch.object(lists, "_format_list", return_value={}):
            await lists.update_list(
                3, ListUpdate(name="Watchlist", privacy_level="private", description="Things to watch"),
                db=db, current_user=SimpleNamespace(id=7),
            )

        self.assertEqual(lst.description, "Things to watch")
        db.commit.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
