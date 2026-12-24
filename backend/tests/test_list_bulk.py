import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from models.base import MediaType
from models.lists import List as ListModel, ListItem
from models.media import Media
from models.users import UserSettings
from core import mdblist as mdblist_client
from core import trakt as trakt_client
from routers import lists


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    """JSONB is PostgreSQL-only and has no SQLite rendering of its own."""
    return "JSON"


def _movie(tmdb_id):
    return SimpleNamespace(tmdb_id=tmdb_id, media_type=MediaType.movie, title=f"M{tmdb_id}")


def _show(tmdb_id):
    return SimpleNamespace(tmdb_id=tmdb_id, media_type=MediaType.series, title=f"S{tmdb_id}")


class PushListChangesTests(unittest.IsolatedAsyncioTestCase):
    """_push_list_changes picks the services from the list, like the
    single-item endpoints did before."""

    def setUp(self) -> None:
        self.mocks = {}
        for name in ("_push_watchlist_items", "_push_list_items_to_trakt"):
            p = patch.object(lists, name, new=AsyncMock())
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)
        self.db = object()
        self.entries = [(_movie(1), None), (_show(2), None)]

    async def test_watchlist_fans_out(self) -> None:
        lst = SimpleNamespace(is_watchlist=True, trakt_slug=None)
        await lists._push_list_changes(self.db, 1, lst, self.entries, remove=True)
        self.mocks["_push_watchlist_items"].assert_awaited_once_with(self.db, 1, self.entries, remove=True)
        self.mocks["_push_list_items_to_trakt"].assert_not_awaited()

    async def test_trakt_list_pushes_to_its_slug(self) -> None:
        lst = SimpleNamespace(is_watchlist=False, trakt_slug="my-list")
        await lists._push_list_changes(self.db, 1, lst, self.entries, remove=False)
        self.mocks["_push_list_items_to_trakt"].assert_awaited_once_with(
            self.db, 1, "my-list", self.entries, remove=False
        )
        self.mocks["_push_watchlist_items"].assert_not_awaited()

    async def test_local_list_pushes_nothing(self) -> None:
        lst = SimpleNamespace(is_watchlist=False, trakt_slug=None)
        await lists._push_list_changes(self.db, 1, lst, self.entries, remove=False)
        for m in self.mocks.values():
            m.assert_not_awaited()

    async def test_no_entries_push_nothing(self) -> None:
        lst = SimpleNamespace(is_watchlist=True, trakt_slug="my-list")
        await lists._push_list_changes(self.db, 1, lst, [], remove=False)
        for m in self.mocks.values():
            m.assert_not_awaited()


class PushWatchlistItemsTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_call_per_service_and_plex_per_item(self) -> None:
        entries = [(_movie(1), None), (_show(2), None), (_show(2), 3)]
        with patch.object(lists, "_push_list_items_to_trakt", new=AsyncMock()) as trakt, \
             patch.object(lists, "_push_watchlist_items_to_mdblist", new=AsyncMock()) as mdb, \
             patch.object(lists, "_push_list_item_to_plex_watchlist", new=AsyncMock()) as plex:
            await lists._push_watchlist_items("db", 1, entries, remove=False)
        trakt.assert_awaited_once_with("db", 1, "__watchlist__", entries, remove=False)
        mdb.assert_awaited_once_with("db", 1, entries, remove=False)
        self.assertEqual(plex.await_count, 3)

    async def test_single_item_wrapper_passes_one_entry(self) -> None:
        media = _movie(1)
        with patch.object(lists, "_push_watchlist_items", new=AsyncMock()) as batch:
            await lists._push_watchlist_item("db", 1, media, season_number=None, remove=True)
        batch.assert_awaited_once_with("db", 1, [(media, None)], remove=True)


class _TraktSettingsFixture(unittest.IsolatedAsyncioTestCase):
    """A db whose UserSettings lookup returns the given settings row."""

    def _db(self, settings):
        result = SimpleNamespace(scalar_one_or_none=lambda: settings)
        return SimpleNamespace(execute=AsyncMock(return_value=result))

    def _settings(self, **overrides):
        values = dict(trakt_push_lists=True, trakt_access_token="tok", trakt_client_id="cid")
        values.update(overrides)
        return SimpleNamespace(**values)

    def setUp(self) -> None:
        self.core = {}
        for name in ("update_list", "update_watchlist"):
            p = patch.object(trakt_client, name, new=AsyncMock(return_value={}))
            self.core[name] = p.start()
            self.addCleanup(p.stop)
        p = patch("routers.trakt.ensure_valid_trakt_token", new=AsyncMock(return_value="tok"))
        p.start()
        self.addCleanup(p.stop)


class PushListItemsToTraktTests(_TraktSettingsFixture):
    async def test_list_slug_is_one_update_list_call(self) -> None:
        entries = [(_movie(1), None), (_movie(2), None), (_show(3), None)]
        await lists._push_list_items_to_trakt(self._db(self._settings()), 1, "my-list", entries, remove=True)
        self.core["update_list"].assert_awaited_once_with(
            "cid", "tok", "my-list",
            {"movies": [{"ids": {"tmdb": 1}}, {"ids": {"tmdb": 2}}], "shows": [{"ids": {"tmdb": 3}}]},
            remove=True,
        )
        self.core["update_watchlist"].assert_not_awaited()

    async def test_watchlist_slug_uses_sync_watchlist(self) -> None:
        for slug in ("__watchlist__", "__watchlist_movies__", "__watchlist_shows__"):
            self.core["update_watchlist"].reset_mock()
            await lists._push_list_items_to_trakt(self._db(self._settings()), 1, slug, [(_movie(1), None)])
            self.core["update_watchlist"].assert_awaited_once_with(
                "cid", "tok", {"movies": [{"ids": {"tmdb": 1}}]}, remove=False
            )
        self.core["update_list"].assert_not_awaited()

    def _seasons(self, ids_by_key, fail=()):
        """Patch the TMDB season lookup: (show tmdb id, season) -> season tmdb id."""
        async def get_season(show_id, season_number, api_key=None):
            if (show_id, season_number) in fail:
                raise RuntimeError("TMDB down")
            return {"id": ids_by_key[(show_id, season_number)]}

        p1 = patch("core.tmdb.get_season", new=AsyncMock(side_effect=get_season))
        p2 = patch("routers.media.get_user_tmdb_key", new=AsyncMock(return_value="key"))
        mock = p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
        return mock

    async def test_seasons_go_in_the_same_request_by_season_tmdb_id(self) -> None:
        self._seasons({(3, 1): 301, (3, 2): 302})
        entries = [(_movie(1), None), (_show(3), 1), (_show(3), 2)]
        await lists._push_list_items_to_trakt(self._db(self._settings()), 1, "my-list", entries, remove=True)
        self.core["update_list"].assert_awaited_once_with(
            "cid", "tok", "my-list",
            {"movies": [{"ids": {"tmdb": 1}}], "seasons": [{"ids": {"tmdb": 301}}, {"ids": {"tmdb": 302}}]},
            remove=True,
        )

    async def test_unresolvable_season_is_logged_and_left_out(self) -> None:
        self._seasons({(3, 1): 301}, fail={(3, 2)})
        with self.assertLogs("routers.lists", level="WARNING"):
            await lists._push_list_items_to_trakt(
                self._db(self._settings()), 1, "my-list", [(_show(3), 1), (_show(3), 2)]
            )
        self.assertEqual(self.core["update_list"].await_args.args[3], {"seasons": [{"ids": {"tmdb": 301}}]})

    async def test_only_unresolvable_seasons_send_nothing(self) -> None:
        self._seasons({}, fail={(3, 1)})
        with self.assertLogs("routers.lists", level="WARNING"):
            await lists._push_list_items_to_trakt(self._db(self._settings()), 1, "my-list", [(_show(3), 1)])
        self.core["update_list"].assert_not_awaited()

    async def test_watchlist_ignores_seasons_without_tmdb_lookups(self) -> None:
        lookup = self._seasons({(3, 1): 301})
        await lists._push_list_items_to_trakt(
            self._db(self._settings()), 1, "__watchlist__", [(_movie(1), None), (_show(3), 1)]
        )
        lookup.assert_not_awaited()
        self.core["update_watchlist"].assert_awaited_once_with(
            "cid", "tok", {"movies": [{"ids": {"tmdb": 1}}]}, remove=False
        )

    async def test_seasons_are_not_looked_up_when_push_is_off(self) -> None:
        lookup = self._seasons({(3, 1): 301})
        await lists._push_list_items_to_trakt(
            self._db(self._settings(trakt_push_lists=False)), 1, "my-list", [(_show(3), 1)]
        )
        lookup.assert_not_awaited()
        self.core["update_list"].assert_not_awaited()

    async def test_titles_without_tmdb_id_or_of_other_types_are_left_out(self) -> None:
        person = SimpleNamespace(tmdb_id=9, media_type=MediaType.person, title="P")
        entries = [(_movie(None), None), (person, None)]
        db = self._db(self._settings())
        await lists._push_list_items_to_trakt(db, 1, "my-list", entries)
        self.core["update_list"].assert_not_awaited()
        db.execute.assert_not_awaited()

    async def test_push_off_or_not_connected_sends_nothing(self) -> None:
        for settings in (
            None,
            self._settings(trakt_push_lists=False),
            self._settings(trakt_access_token=None),
            self._settings(trakt_client_id=None),
        ):
            await lists._push_list_items_to_trakt(self._db(settings), 1, "my-list", [(_movie(1), None)])
        self.core["update_list"].assert_not_awaited()

    async def test_trakt_error_is_logged_not_raised(self) -> None:
        self.core["update_list"].side_effect = RuntimeError("429")
        with self.assertLogs("routers.lists", level="WARNING") as logs:
            await lists._push_list_items_to_trakt(self._db(self._settings()), 1, "my-list", [(_movie(1), None)])
        self.assertIn("count=1", logs.output[0])

    async def test_single_item_wrapper_passes_one_entry(self) -> None:
        media = _movie(1)
        with patch.object(lists, "_push_list_items_to_trakt", new=AsyncMock()) as batch:
            await lists._push_list_item_to_trakt("db", 1, "my-list", media, season_number=2, remove=True)
        batch.assert_awaited_once_with("db", 1, "my-list", [(media, 2)], remove=True)


class PushWatchlistItemsToMdblistTests(unittest.IsolatedAsyncioTestCase):
    async def test_whole_titles_in_one_call_seasons_left_out(self) -> None:
        settings = SimpleNamespace(mdblist_push_watchlist=True, mdblist_api_key="mdb")
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: settings)))
        with patch.object(mdblist_client, "push_watchlist", new=AsyncMock()) as push:
            await lists._push_watchlist_items_to_mdblist(
                db, 1, [(_movie(1), None), (_show(2), None), (_show(2), 1)], remove=False
            )
        push.assert_awaited_once_with("mdb", {
            "movies": [{"ids": {"tmdb": 1}}], "shows": [{"ids": {"tmdb": 2}}], "seasons": [], "episodes": [],
        })


class UpdateListTests(unittest.IsolatedAsyncioTestCase):
    """core.trakt.update_list / update_watchlist over a fake transport;
    asyncio.sleep is recorded instead of waited for."""

    def setUp(self) -> None:
        self.sleeps: list[float] = []

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)

        p = patch.object(trakt_client.asyncio, "sleep", new=fake_sleep)
        p.start()
        self.addCleanup(p.stop)
        # Far in the past: the first POST of a test never waits.
        p = patch.object(trakt_client, "_last_items_post", -1e9)
        p.start()
        self.addCleanup(p.stop)

    async def _run(self, responses, fn=None, **kwargs):
        """responses: list of (status, headers) answered in order."""
        seen = []
        queue = list(responses)

        def handler(request):
            seen.append((request.method, request.url.path, request.content))
            status, headers = queue.pop(0) if len(queue) > 1 else queue[0]
            return httpx.Response(status, headers=headers, json={"added": {}} if status < 400 else {})

        real_client = httpx.AsyncClient
        with patch.object(
            trakt_client.httpx, "AsyncClient",
            new=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ):
            if fn is None:
                result = await trakt_client.update_list("cid", "tok", "my-list", {"movies": [{"ids": {"tmdb": 1}}]}, **kwargs)
            else:
                result = await fn()
        return seen, result

    async def test_add_and_remove_paths(self) -> None:
        seen, result = await self._run([(201, {})])
        self.assertEqual(seen[0][:2], ("POST", "/users/me/lists/my-list/items"))
        self.assertEqual(result, {"added": {}})
        seen, _ = await self._run([(200, {})], remove=True)
        self.assertEqual(seen[0][:2], ("POST", "/users/me/lists/my-list/items/remove"))

    async def test_429_is_retried_once_after_retry_after(self) -> None:
        seen, result = await self._run([(429, {"Retry-After": "3"}), (201, {})])
        self.assertEqual(len(seen), 2)
        self.assertEqual(result, {"added": {}})
        self.assertIn(3.0, self.sleeps)

    async def test_retry_after_defaults_to_1_and_is_capped_at_10(self) -> None:
        for headers, want in (({}, 1.0), ({"Retry-After": "soon"}, 1.0), ({"Retry-After": "120"}, 10.0)):
            self.sleeps.clear()
            await self._run([(429, headers), (201, {})])
            self.assertIn(want, self.sleeps, headers)

    async def test_second_429_raises_so_the_caller_logs_it(self) -> None:
        with self.assertRaises(httpx.HTTPStatusError):
            seen, _ = await self._run([(429, {}), (429, {})])

    async def test_other_errors_raise_without_retry(self) -> None:
        with self.assertRaises(httpx.HTTPStatusError):
            await self._run([(500, {})])

    async def test_watchlist_uses_the_same_retry(self) -> None:
        seen, _ = await self._run(
            [(429, {}), (201, {})],
            fn=lambda: trakt_client.update_watchlist("cid", "tok", {"movies": [{"ids": {"tmdb": 1}}]}, remove=True),
        )
        self.assertEqual([s[1] for s in seen], ["/sync/watchlist/remove", "/sync/watchlist/remove"])

    async def test_back_to_back_posts_are_spaced_one_second_apart(self) -> None:
        async def two():
            await trakt_client.update_list("cid", "tok", "a", {"movies": [{"ids": {"tmdb": 1}}]})
            await trakt_client.update_list("cid", "tok", "b", {"movies": [{"ids": {"tmdb": 1}}]}, remove=True)

        seen, _ = await self._run([(201, {})], fn=two)
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertGreater(self.sleeps[0], 0.9)
        self.assertLessEqual(self.sleeps[0], 1.0)


class _ListDbFixture(unittest.IsolatedAsyncioTestCase):
    """Real SQLite, like ImportTmdbListTests in test_lists.py: the lookups
    and deletes are the kind of WHERE-clause logic a fake DB can't check."""

    mock_pushes = True

    async def asyncSetUp(self) -> None:
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base
        from models.users import User

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

        async with self.Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            db.add(User(id=2, email="b@test.local", username="b", api_key="key-b", password_hash="x"))
            await db.flush()
            self.movies = {}
            for i, name in enumerate("ABC", start=1):
                media = Media(tmdb_id=i, media_type=MediaType.movie, title=name)
                db.add(media)
                self.movies[name] = media
            self.series = Media(tmdb_id=100, media_type=MediaType.series, title="S")
            db.add(self.series)
            await db.flush()
            self.src = ListModel(user_id=1, name="src")
            self.tgt = ListModel(user_id=1, name="tgt")
            self.foreign = ListModel(user_id=2, name="foreign")
            db.add_all([self.src, self.tgt, self.foreign])
            await db.commit()

        if self.mock_pushes:
            p = patch.object(lists, "_push_list_changes", new=AsyncMock())
            self.push = p.start()
            self.addCleanup(p.stop)

    async def _add(self, lst, media, season=None, notes=None) -> int:
        async with self.Session() as db:
            item = ListItem(list_id=lst.id, media_id=media.id, season_number=season, notes=notes)
            db.add(item)
            await db.commit()
            return item.id

    async def _items(self, lst):
        async with self.Session() as db:
            res = await db.execute(select(ListItem).where(ListItem.list_id == lst.id))
            return list(res.scalars().all())

    async def _bulk(self, list_id, ids, action, target=None, user_id=1):
        async with self.Session() as db:
            return await lists.bulk_list_items(
                list_id, lists.ListItemsBulk(action=action, item_ids=ids, target_list_id=target),
                db=db, current_user=SimpleNamespace(id=user_id),
            )

    def _pushes(self):
        """(list id, [(media id, season)], remove) per _push_list_changes call."""
        out = []
        for call in self.push.await_args_list:
            _db, _uid, lst, entries = call.args[:4]
            out.append((lst.id, [(m.id, season) for m, season in entries], call.kwargs["remove"]))
        return out


class BulkListItemsTests(_ListDbFixture):
    async def test_copy_adds_new_counts_existing_and_keeps_the_source(self) -> None:
        a = await self._add(self.src, self.movies["A"], notes="note a")
        b = await self._add(self.src, self.movies["B"])
        await self._add(self.tgt, self.movies["B"])

        res = await self._bulk(self.src.id, [a, b], "copy", self.tgt.id)

        self.assertEqual(
            res, {"added": 1, "already_present": 1, "removed": 0, "skipped": 0, "removed_ids": []}
        )
        self.assertEqual(len(await self._items(self.src)), 2)
        tgt = {i.media_id: i for i in await self._items(self.tgt)}
        self.assertEqual(set(tgt), {self.movies["A"].id, self.movies["B"].id})
        self.assertEqual(tgt[self.movies["A"].id].notes, "note a")
        # Only the new row is pushed; the target already had B.
        self.assertEqual(self._pushes(), [(self.tgt.id, [(self.movies["A"].id, None)], False)])

    async def test_move_removes_copied_and_already_present_from_the_source(self) -> None:
        a = await self._add(self.src, self.movies["A"])
        b = await self._add(self.src, self.movies["B"])
        await self._add(self.tgt, self.movies["B"])

        res = await self._bulk(self.src.id, [a, b], "move", self.tgt.id)

        self.assertEqual((res["added"], res["already_present"], res["removed"]), (1, 1, 2))
        self.assertEqual(sorted(res["removed_ids"]), sorted([a, b]))
        self.assertEqual(await self._items(self.src), [])
        self.assertEqual(len(await self._items(self.tgt)), 2)
        pushes = self._pushes()
        self.assertEqual(len(pushes), 2)
        self.assertEqual(pushes[0], (self.tgt.id, [(self.movies["A"].id, None)], False))
        self.assertEqual(pushes[1][0], self.src.id)
        self.assertEqual(sorted(pushes[1][1]), sorted([(self.movies["A"].id, None), (self.movies["B"].id, None)]))
        self.assertTrue(pushes[1][2])

    async def test_remove_deletes_and_pushes_one_removal(self) -> None:
        a = await self._add(self.src, self.movies["A"])
        b = await self._add(self.src, self.movies["B"])
        c = await self._add(self.src, self.movies["C"])

        res = await self._bulk(self.src.id, [a, b], "remove")

        self.assertEqual((res["removed"], res["added"], res["skipped"]), (2, 0, 0))
        self.assertEqual([i.id for i in await self._items(self.src)], [c])
        self.assertEqual(len(self._pushes()), 1)
        self.assertEqual(self._pushes()[0][0], self.src.id)
        self.assertTrue(self._pushes()[0][2])

    async def test_seasons_are_separate_items(self) -> None:
        whole = await self._add(self.src, self.series)
        s1 = await self._add(self.src, self.series, season=1)
        await self._add(self.tgt, self.series, season=2)

        res = await self._bulk(self.src.id, [whole, s1], "copy", self.tgt.id)

        self.assertEqual((res["added"], res["already_present"]), (2, 0))
        seasons = sorted((i.season_number if i.season_number is not None else -1) for i in await self._items(self.tgt))
        self.assertEqual(seasons, [-1, 1, 2])

    async def test_note_of_an_item_the_target_has_is_appended(self) -> None:
        cases = [
            # (source note, target note, expected target note)
            ("from src", None, "from src"),
            ("from src", "from tgt", "from tgt\n\nfrom src"),
            ("same", "same", "same"),
            (None, "from tgt", "from tgt"),
        ]
        for src_note, tgt_note, want in cases:
            with self.subTest(src_note=src_note, tgt_note=tgt_note):
                async with self.Session() as db:
                    for lst in (self.src, self.tgt):
                        for item in (await db.execute(select(ListItem).where(ListItem.list_id == lst.id))).scalars():
                            await db.delete(item)
                    await db.commit()
                a = await self._add(self.src, self.movies["A"], notes=src_note)
                await self._add(self.tgt, self.movies["A"], notes=tgt_note)
                await self._bulk(self.src.id, [a], "move", self.tgt.id)
                (row,) = await self._items(self.tgt)
                self.assertEqual(row.notes, want)

    async def test_copying_twice_does_not_repeat_the_note(self) -> None:
        a = await self._add(self.src, self.movies["A"], notes="from src")
        await self._add(self.tgt, self.movies["A"], notes="from tgt")
        await self._bulk(self.src.id, [a], "copy", self.tgt.id)
        await self._bulk(self.src.id, [a], "copy", self.tgt.id)
        (row,) = await self._items(self.tgt)
        self.assertEqual(row.notes, "from tgt\n\nfrom src")

    async def test_ids_of_other_lists_and_unknown_ids_are_skipped(self) -> None:
        a = await self._add(self.src, self.movies["A"])
        other = await self._add(self.tgt, self.movies["B"])
        foreign = await self._add(self.foreign, self.movies["C"])

        res = await self._bulk(self.src.id, [a, a, other, foreign, 99999], "remove")

        self.assertEqual((res["removed"], res["skipped"]), (1, 3))
        self.assertEqual(len(await self._items(self.tgt)), 1)
        self.assertEqual(len(await self._items(self.foreign)), 1)

    async def test_nothing_found_pushes_nothing(self) -> None:
        res = await self._bulk(self.src.id, [99999], "move", self.tgt.id)
        self.assertEqual((res["added"], res["removed"], res["skipped"]), (0, 0, 1))
        self.push.assert_not_awaited()

    async def test_foreign_or_missing_lists_are_404(self) -> None:
        a = await self._add(self.src, self.movies["A"])
        for list_id, target in (
            (self.foreign.id, self.tgt.id),   # foreign source
            (self.src.id, self.foreign.id),   # foreign target
            (self.foreign.id, self.foreign.id),  # foreign list as its own target
            (self.src.id, 99999),             # missing target
        ):
            with self.subTest(list_id=list_id, target=target):
                with self.assertRaises(HTTPException) as ctx:
                    await self._bulk(list_id, [a], "copy", target)
                self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(await self._items(self.src)), 1)

    async def test_bad_target_combinations_are_400(self) -> None:
        a = await self._add(self.src, self.movies["A"])
        for action, target in (("copy", None), ("move", None), ("remove", self.tgt.id), ("move", self.src.id)):
            with self.subTest(action=action, target=target):
                with self.assertRaises(HTTPException) as ctx:
                    await self._bulk(self.src.id, [a], action, target)
                self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(len(await self._items(self.src)), 1)

    def test_item_ids_must_be_1_to_1000(self) -> None:
        lists.ListItemsBulk(action="remove", item_ids=list(range(1000)))
        for ids in ([], list(range(1001))):
            with self.assertRaises(ValidationError):
                lists.ListItemsBulk(action="remove", item_ids=ids)
        with self.assertRaises(ValidationError):
            lists.ListItemsBulk(action="delete", item_ids=[1])


class SingleItemEndpointsPushTests(_ListDbFixture):
    """add_list_item / remove_list_item route through _push_list_changes,
    so single and bulk edits share one set of push rules."""

    async def test_remove_list_item(self) -> None:
        a = await self._add(self.src, self.movies["A"], season=None)
        async with self.Session() as db:
            await lists.remove_list_item(self.src.id, a, db=db, current_user=SimpleNamespace(id=1))
        self.assertEqual(self._pushes(), [(self.src.id, [(self.movies["A"].id, None)], True)])

    async def test_add_list_item(self) -> None:
        with patch("routers.media.get_user_tmdb_key", new=AsyncMock(return_value=None)), \
             patch.object(lists, "_attach_season_show_info", new=AsyncMock()), \
             patch.object(lists, "enrich_with_state", new=AsyncMock()):
            async with self.Session() as db:
                await lists.add_list_item(
                    self.src.id,
                    lists.ListItemAdd(media_id=self.movies["A"].id, media_type=MediaType.movie),
                    db=db, current_user=SimpleNamespace(id=1),
                )
        self.assertEqual(self._pushes(), [(self.src.id, [(self.movies["A"].id, None)], False)])


class BulkPushIntegrationTests(_ListDbFixture):
    """Bulk move between two Trakt-linked lists with the real push helpers:
    one Trakt request per list and direction, whatever the item count."""

    mock_pushes = False

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        async with self.Session() as db:
            db.add(UserSettings(
                user_id=1, trakt_push_lists=True, trakt_access_token="tok", trakt_client_id="cid",
                # JSONB server defaults don't parse on SQLite - set them explicitly.
                next_up_hidden_shows=[], dropped_shows=[], dropped_movies=[],
            ))
            (await db.get(ListModel, self.src.id)).trakt_slug = "src-slug"
            (await db.get(ListModel, self.tgt.id)).trakt_slug = "tgt-slug"
            await db.commit()
        self.core = {}
        for name in ("update_list", "update_watchlist"):
            p = patch.object(trakt_client, name, new=AsyncMock(return_value={}))
            self.core[name] = p.start()
            self.addCleanup(p.stop)
        p = patch("routers.trakt.ensure_valid_trakt_token", new=AsyncMock(return_value="tok"))
        p.start()
        self.addCleanup(p.stop)

    async def test_move_is_one_trakt_call_per_list(self) -> None:
        ids = [await self._add(self.src, m) for m in (*self.movies.values(), self.series)]
        await self._bulk(self.src.id, ids, "move", self.tgt.id)

        calls = self.core["update_list"].await_args_list
        self.assertEqual(len(calls), 2)
        by_slug = {c.args[2]: c for c in calls}
        for slug, remove in (("tgt-slug", False), ("src-slug", True)):
            call = by_slug[slug]
            payload = call.args[3]
            self.assertEqual(sorted(e["ids"]["tmdb"] for e in payload["movies"]), [1, 2, 3])
            self.assertEqual(payload["shows"], [{"ids": {"tmdb": 100}}])
            self.assertEqual(call.kwargs, {"remove": remove})
        self.core["update_watchlist"].assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
