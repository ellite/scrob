import io
import json
import os
import struct
import unittest
import zipfile
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import data_export, scrob_import
from core.scrob_import import apply_scrob_import, parse_scrob_export, ScrobImportData
from models.base import MediaType
from models.users import UserSettings
from routers import trakt as trakt_router
from routers import export as export_router
from core import data_export
from models.events import WatchEvent
from models.media import Media, MediaType
from models.show import Show


def _build_zip(files: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, json.dumps(data))
    return buffer.getvalue()


class ParseScrobExportTests(unittest.TestCase):
    def test_rejects_non_zip(self) -> None:
        with self.assertRaises(ValueError):
            parse_scrob_export(b"not a zip")

    def test_rejects_zip_without_user_profile(self) -> None:
        payload = _build_zip({"ratings-movies.json": []})
        with self.assertRaises(ValueError):
            parse_scrob_export(payload)

    def test_parses_every_category_including_secrets(self) -> None:
        payload = _build_zip({
            "user-profile.json": {"username": "alice"},
            "watched-history-1.json": [{"type": "movie", "movie": {"ids": {"tmdb": 1}}}],
            "ratings-movies.json": [{"type": "movie", "rating": 8, "movie": {"ids": {"tmdb": 1}}}],
            "ratings-shows.json": [], "ratings-seasons.json": [], "ratings-episodes.json": [],
            "collection-movies-1.json": [{"type": "movie", "movie": {"ids": {"tmdb": 2}}}],
            "collection-episodes-1.json": [{"type": "episode", "episode": {"season": 1, "number": 1}, "show": {"ids": {"tmdb": 3}}}],
            "lists-watchlist.json": [{"type": "movie", "movie": {"ids": {"tmdb": 4}}}],
            "lists-lists.json": [{"name": "Faves", "ids": {"trakt": 9, "slug": "faves"}}],
            "lists-list-9-faves.json": [{"type": "movie", "movie": {"ids": {"tmdb": 5}}}],
            "comments-movies.json": [{"comment": "great", "movie": {"ids": {"tmdb": 1}}}],
            "comments-shows.json": [], "comments-seasons.json": [], "comments-episodes.json": [],
            "api-keys.json": {"scrob_api_key": "s", "tmdb_api_key": "t", "tvdb_api_key": None},
            "media-connections.json": [{"type": "plex", "url": "http://x", "token": "tok"}],
            "scrobble-connections.json": [],
            "connections.json": {"trakt_access_token": "tok2"},
        })

        data = parse_scrob_export(payload)

        self.assertEqual(len(data.history_movies), 1)
        self.assertEqual(len(data.ratings["movies"]), 1)
        self.assertEqual(len(data.collection_movies), 1)
        self.assertEqual(len(data.collection_episodes), 1)
        self.assertEqual(len(data.watchlist), 1)
        self.assertEqual(data.list_items["faves"][0]["movie"]["ids"]["tmdb"], 5)
        self.assertEqual(len(data.comments["movies"]), 1)
        self.assertEqual(data.api_keys["tmdb_api_key"], "t")
        self.assertEqual(data.media_connections[0]["token"], "tok")
        self.assertEqual(data.scrobble_connections, [])
        self.assertEqual(data.connections["trakt_access_token"], "tok2")

    def test_missing_optional_files_are_none_not_empty(self) -> None:
        # Distinguishes "category wasn't in this export" (None) from "was
        # included but empty" ([]) for the three opt-in list/dict files.
        payload = _build_zip({"user-profile.json": {"username": "alice"}})
        data = parse_scrob_export(payload)
        self.assertIsNone(data.api_keys)
        self.assertIsNone(data.media_connections)
        self.assertIsNone(data.scrobble_connections)
        self.assertIsNone(data.connections)


class ParseScrobExportZipBombTests(unittest.TestCase):
    """Same defense-in-depth as core/trakt_export.py — decompression caps must
    be enforced against bytes actually produced while streaming, never trusted
    from the zip's own (attacker-controllable) declared size metadata."""

    def test_rejects_oversized_export(self) -> None:
        # user-profile.json alone is only ever used as a marker (membership
        # check in the zip's namelist) and is never itself decompressed by
        # the parser, so the payload needs a file that actually gets _load-ed
        # for the running byte-count to have anything to exceed the cap with.
        payload = _build_zip({"user-profile.json": {"username": "alice"}, "watched-history-1.json": [{"type": "movie"}]})
        with patch.object(scrob_import, "MAX_TOTAL_SIZE", 10):
            with self.assertRaises(ValueError):
                parse_scrob_export(payload)

    def test_declared_size_lie_cannot_bypass_the_size_cap(self) -> None:
        # Build an entry whose real (compressible) content is much bigger than
        # what its local header / central directory claim, and confirm the
        # cap still catches it from bytes actually read, not the declared value.
        real_payload = b"0" * (2 * 1024 * 1024)  # 2MB, highly compressible
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("user-profile.json", json.dumps({"username": "alice"}))
            zf.writestr("watched-history-1.json", real_payload)
        raw = bytes(buf.getvalue())

        true_size_bytes = struct.pack("<I", len(real_payload))
        fake_size_bytes = struct.pack("<I", 10)
        self.assertEqual(raw.count(true_size_bytes), 2)  # local header + central directory
        tampered = raw.replace(true_size_bytes, fake_size_bytes)

        with patch.object(scrob_import, "MAX_ENTRY_SIZE", 1024):
            with self.assertRaises(ValueError):
                parse_scrob_export(tampered)

    def test_corrupted_entry_raises_a_clean_error(self) -> None:
        payload = _build_zip({"user-profile.json": {"username": "alice"}, "watched-history-1.json": []})
        with patch.object(zipfile.ZipExtFile, "read", side_effect=zipfile.BadZipFile("Bad CRC-32 for file 'x'")):
            with self.assertRaises(ValueError) as ctx:
                parse_scrob_export(payload)
        self.assertIn("corrupted", str(ctx.exception))


class _NestedTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _Result:
    def __init__(self, items=None):
        self.items = items if items is not None else []

    def scalars(self):
        return self

    def first(self):
        return self.items[0] if self.items else None

    def scalar_one_or_none(self):
        return self.items[0] if self.items else None

    def all(self):
        return self.items

    def __iter__(self):
        return iter(self.items)


class _FakeSession:
    """Generic double: queued results per db.execute() call, in call order,
    plus id-assigning add()/flush() like the other test files in this repo."""

    def __init__(self, results):
        self.execute = AsyncMock(side_effect=[_Result(r) for r in results])
        self.commit = AsyncMock()
        self.added: list = []
        self._next_id = 1000

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = self._next_id
                self._next_id += 1

    def begin_nested(self):
        return _NestedTxn()


_EMPTY_INCLUDE = dict(
    include_watched=False, include_ratings=False, include_collection=False,
    include_lists=False, include_comments=False, include_api_keys=False,
    include_media_connections=False, include_scrobble_connections=False, include_connections=False,
)


class CollectionImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_movie_is_added_to_collection(self) -> None:
        media_stub = SimpleNamespace(id=55, tmdb_id=100)
        data = ScrobImportData(collection_movies=[{"movie": {"ids": {"tmdb": 100}, "title": "X"}}])
        # execute() order: total_items update, select(Collection) [none existing], final processed_items update
        db = _FakeSession([[], [], []])

        with patch.object(trakt_router, "_get_or_create_movie_media", AsyncMock(return_value=media_stub)):
            stats = await apply_scrob_import(
                db, job_id=1, user_id=1, data=data, api_key=None,
                **{**_EMPTY_INCLUDE, "include_collection": True},
            )

        self.assertEqual(stats["collected"], 1)
        collection_files = [o for o in db.added if type(o).__name__ == "CollectionFile"]
        self.assertEqual(collection_files[0].source_id, "100")

    async def test_already_collected_movie_is_skipped(self) -> None:
        media_stub = SimpleNamespace(id=55, tmdb_id=100)
        existing_collection = SimpleNamespace(id=1, media_id=55)
        data = ScrobImportData(collection_movies=[{"movie": {"ids": {"tmdb": 100}, "title": "X"}}])
        db = _FakeSession([[], [existing_collection], []])

        with patch.object(trakt_router, "_get_or_create_movie_media", AsyncMock(return_value=media_stub)):
            stats = await apply_scrob_import(
                db, job_id=1, user_id=1, data=data, api_key=None,
                **{**_EMPTY_INCLUDE, "include_collection": True},
            )

        self.assertEqual(stats["collected"], 0)
        self.assertEqual(stats["skipped"], 1)


class CommentsImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_movie_comment_is_created(self) -> None:
        data = ScrobImportData(comments={
            "movies": [{"comment": "Great flick", "spoiler": False, "created_at": "2026-01-01T00:00:00.000Z",
                        "movie": {"ids": {"tmdb": 42}}}],
            "shows": [], "seasons": [], "episodes": [],
        })
        db = _FakeSession([[], [], []])  # total update, select existing comments, final update

        stats = await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_comments": True},
        )

        self.assertEqual(stats["comments"], 1)
        comments = [o for o in db.added if type(o).__name__ == "Comment"]
        self.assertEqual(comments[0].tmdb_id, 42)
        self.assertEqual(comments[0].content, "Great flick")

    async def test_duplicate_comment_is_skipped(self) -> None:
        existing = SimpleNamespace(media_type="movie", tmdb_id=42, season_number=None, episode_number=None, content="Great flick")
        data = ScrobImportData(comments={
            "movies": [{"comment": "Great flick", "spoiler": False, "movie": {"ids": {"tmdb": 42}}}],
            "shows": [], "seasons": [], "episodes": [],
        })
        db = _FakeSession([[], [existing], []])

        stats = await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_comments": True},
        )

        self.assertEqual(stats["comments"], 0)
        self.assertEqual(stats["skipped"], 1)

    async def test_malformed_created_at_is_skipped_not_fatal(self) -> None:
        # A garbage created_at must only drop that one comment - not raise
        # out of apply_scrob_import and abort every remaining category.
        # Reachable via a hand-edited or third-party CSV (e.g. the Yamtrack
        # importer), unlike Trakt's own well-formed export/API dates.
        data = ScrobImportData(comments={
            "movies": [
                {"comment": "Bad date", "created_at": "not-a-real-date", "movie": {"ids": {"tmdb": 1}}},
                {"comment": "Good date", "created_at": "2026-01-01T00:00:00.000Z", "movie": {"ids": {"tmdb": 2}}},
            ],
            "shows": [], "seasons": [], "episodes": [],
        })
        db = _FakeSession([[], [], []])

        stats = await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_comments": True},
        )

        self.assertEqual(stats["comments"], 1)
        self.assertEqual(stats["errors"], 1)
        comments = [o for o in db.added if type(o).__name__ == "Comment"]
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0].tmdb_id, 2)


class ApiKeysImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_fills_empty_tmdb_key_but_never_touches_scrob_api_key(self) -> None:
        settings = SimpleNamespace(tmdb_api_key=None, tvdb_api_key="existing-tvdb")
        data = ScrobImportData(api_keys={"scrob_api_key": "leaked-key", "tmdb_api_key": "new-tmdb", "tvdb_api_key": "new-tvdb"})
        db = _FakeSession([[], [settings], []])

        await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_api_keys": True},
        )

        self.assertEqual(settings.tmdb_api_key, "new-tmdb")
        # Already had a tvdb key — must not be overwritten by the import.
        self.assertEqual(settings.tvdb_api_key, "existing-tvdb")
        # scrob_api_key was never even an attribute the import touches.
        self.assertFalse(hasattr(settings, "scrob_api_key"))

    async def test_rpdb_import_requires_opt_in_and_never_overwrites(self) -> None:
        for include, existing, expected in ((False, None, None), (True, None, "imported"), (True, "existing", "existing")):
            with self.subTest(include=include, existing=existing):
                settings = SimpleNamespace(rpdb_api_key=existing)
                db = _FakeSession([[], [settings], []] if include else [[], []])
                await apply_scrob_import(
                    db, job_id=1, user_id=1,
                    data=ScrobImportData(api_keys={"rpdb_api_key": "  imported  "}), api_key=None,
                    **{**_EMPTY_INCLUDE, "include_api_keys": include},
                )
                self.assertEqual(settings.rpdb_api_key, expected)

    async def test_rpdb_import_skips_malformed_or_overlong_credentials(self) -> None:
        for value in ("x" * 256, {"key": "not-a-string"}):
            settings = SimpleNamespace(rpdb_api_key=None)
            db = _FakeSession([[], [settings], []])
            stats = await apply_scrob_import(
                db, job_id=1, user_id=1,
                data=ScrobImportData(api_keys={"rpdb_api_key": value}), api_key=None,
                **{**_EMPTY_INCLUDE, "include_api_keys": True},
            )
            self.assertIsNone(settings.rpdb_api_key)
            self.assertEqual(stats["errors"], 1)


class MediaConnectionsImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_creates_new_connection_when_none_matches(self) -> None:
        data = ScrobImportData(media_connections=[{
            "type": "plex", "name": "Plex", "url": "http://x", "token": "tok",
            "server_user_id": None, "server_username": "me",
            "sync_collection": True, "sync_watched": True, "sync_ratings": True, "sync_playback": True,
            "push_watched": False, "push_collection": False, "push_playback": False, "push_ratings": False,
        }])
        db = _FakeSession([[], [], []])  # total update, select existing (none), final update

        stats = await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_media_connections": True},
        )

        self.assertEqual(stats["connections"], 1)
        conns = [o for o in db.added if type(o).__name__ == "MediaServerConnection"]
        self.assertEqual(conns[0].token, "tok")

    async def test_skips_when_a_connection_with_the_same_type_and_url_exists(self) -> None:
        existing = SimpleNamespace(type="plex", url="http://x")
        data = ScrobImportData(media_connections=[{"type": "plex", "url": "http://x", "token": "tok"}])
        db = _FakeSession([[], [existing], []])

        stats = await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_media_connections": True},
        )

        self.assertEqual(stats["connections"], 0)
        self.assertEqual(stats["skipped"], 1)


class _InstanceSession(_FakeSession):
    """An empty target instance: every query finds nothing, and rows the
    import creates are found again by the patched identity lookups below."""

    def __init__(self):
        super().__init__([])
        self.execute = AsyncMock(return_value=_Result([]))

    def find_show(self, tvdb_id=None, **_ids):
        return next((o for o in self.added if isinstance(o, Show) and o.tvdb_id == tvdb_id), None)

    def find_media(self, media_type, tvdb_id=None, **_ids):
        return next((o for o in self.added if isinstance(o, Media) and o.media_type == media_type
                     and tvdb_id and o.tvdb_id == tvdb_id), None)


class TvdbOnlyShowRoundTripTests(unittest.IsolatedAsyncioTestCase):
    """A show created from TheTVDB with no TMDB counterpart has no tmdb_id on
    its Show or Media rows. A backup has to carry its TVDB identities, and the
    restore has to rebuild it from them instead of skipping every entry."""

    async def _export_and_parse(self) -> ScrobImportData:
        user = SimpleNamespace(id=1, username="alice", api_key="k", created_at=datetime(2026, 1, 1))
        show = SimpleNamespace(id=9, tmdb_id=None, tvdb_id=83214, title="Tatort", first_air_date="1970-11-29")
        episode = SimpleNamespace(id=2, tmdb_id=None, tvdb_id=9000001, title="Taxi nach Leipzig", release_date=None,
                                  media_type=MediaType.episode, season_number=3, episode_number=4, show_id=9)
        series = SimpleNamespace(id=3, tmdb_id=None, tvdb_id=83214, title="Tatort", release_date="1970-11-29",
                                 media_type=MediaType.series, season_number=None, episode_number=None, show_id=None)
        rated_at = datetime(2026, 2, 1)
        event = SimpleNamespace(id=1, watched_at=datetime(2026, 1, 5, 20, 15))
        watchlist = SimpleNamespace(id=7, is_watchlist=True, name="Watchlist")
        # execute() order: UserProfileData, history rows, history shows, rating rows,
        # episode-rating shows, collection rows, collection shows, lists, watchlist items
        db = _FakeSession([
            [None],
            [(event, episode)], [show],
            [(SimpleNamespace(rating=8, rated_at=rated_at, season_number=None), series),
             (SimpleNamespace(rating=7, rated_at=rated_at, season_number=3), series),
             (SimpleNamespace(rating=9, rated_at=rated_at, season_number=None), episode)],
            [show],
            [(SimpleNamespace(added_at=datetime(2026, 1, 6)), episode)], [show],
            [watchlist], [(SimpleNamespace(id=1, added_at=rated_at, notes=None), series)],
        ])

        payload = await data_export.build_export_zip(
            db, user, None,
            include_watched=True, include_ratings=True, include_collection=True,
            include_lists=True, include_comments=False,
        )
        return parse_scrob_export(payload)

    async def test_export_keeps_the_tvdb_show_and_episode_ids(self) -> None:
        data = await self._export_and_parse()

        tvdb_show = {"title": "Tatort", "year": 1970, "ids": {"tmdb": None, "tvdb": 83214}}
        self.assertEqual(data.history_episodes[0]["show"], tvdb_show)
        self.assertEqual(data.history_episodes[0]["episode"]["ids"], {"tmdb": None, "tvdb": 9000001})
        self.assertEqual(data.collection_episodes[0]["episode"]["ids"], {"tmdb": None, "tvdb": 9000001})
        self.assertEqual(data.ratings["episodes"][0]["episode"]["ids"], {"tmdb": None, "tvdb": 9000001})
        self.assertEqual(data.ratings["shows"][0]["show"], tvdb_show)
        self.assertEqual(data.ratings["seasons"][0]["show"], tvdb_show)
        self.assertEqual(data.watchlist[0]["show"], tvdb_show)

    async def test_restore_rebuilds_the_show_with_its_tvdb_numbering(self) -> None:
        data = await self._export_and_parse()
        db = _InstanceSession()

        async def find_show(_db, **ids):
            return db.find_show(**ids)

        async def find_media(_db, media_type, **ids):
            return db.find_media(media_type, **ids)

        with patch.object(scrob_import, "find_show", find_show), \
                patch.object(scrob_import, "find_media", find_media), \
                patch("core.identity.find_show", find_show), \
                patch("core.identity.find_media", find_media), \
                patch.object(scrob_import, "load_existing_watch_times", AsyncMock(return_value={})), \
                patch.object(scrob_import, "get_dedup_window_minutes", AsyncMock(return_value=0)), \
                patch.object(scrob_import, "record_rewatch_progress", AsyncMock()), \
                patch.object(scrob_import, "get_or_create_watchlist", AsyncMock(return_value=SimpleNamespace(id=70))), \
                patch.object(trakt_router, "_get_or_create_show", AsyncMock(side_effect=AssertionError("TMDB lookup"))):
            stats = await apply_scrob_import(
                db, job_id=1, user_id=2, data=data, api_key=None,
                **{**_EMPTY_INCLUDE, "include_watched": True, "include_ratings": True,
                   "include_collection": True, "include_lists": True},
            )

        self.assertEqual(stats["errors"], 0)
        self.assertEqual((stats["episodes"], stats["collected"], stats["ratings"], stats["list_items"]), (1, 1, 3, 1))
        shows = [o for o in db.added if isinstance(o, Show)]
        self.assertEqual([(s.tvdb_id, s.tmdb_id, s.canonical_source, s.title) for s in shows],
                         [(83214, None, "tvdb", "Tatort")])
        episodes = [o for o in db.added if isinstance(o, Media) and o.media_type == MediaType.episode]
        self.assertEqual([(e.tvdb_id, e.tmdb_id, e.show_id, e.season_number, e.episode_number, e.title) for e in episodes],
                         [(9000001, None, shows[0].id, 3, 4, "Taxi nach Leipzig")])
        series = [o for o in db.added if isinstance(o, Media) and o.media_type == MediaType.series]
        self.assertEqual([(s.tvdb_id, s.tmdb_id) for s in series], [(83214, None)])
        ratings = {(r.media_id, r.season_number, r.rating) for r in db.added if type(r).__name__ == "Rating"}
        self.assertEqual(ratings, {(series[0].id, None, 8.0), (series[0].id, 3, 7.0), (episodes[0].id, None, 9.0)})
        self.assertEqual([e.media_id for e in db.added if isinstance(e, WatchEvent)], [episodes[0].id])
        # No TMDB id to record, so the manual collection entry points at the row itself.
        self.assertEqual([f.source_id for f in db.added if type(f).__name__ == "CollectionFile"], [str(episodes[0].id)])

    _SHOW = {"title": "Tatort", "year": 1970, "ids": {"tmdb": None, "tvdb": 83214}}
    _EPISODE = {"season": 3, "number": 4, "title": "Taxi nach Leipzig", "ids": {"tmdb": None, "tvdb": 9000001}}

    async def _restore(self, db: "_InstanceSession", data: ScrobImportData, **include) -> dict:
        async def find_show(_db, **ids):
            return db.find_show(**ids)

        async def find_media(_db, media_type, **ids):
            return db.find_media(media_type, **ids)

        with patch.object(scrob_import, "find_show", find_show), \
                patch.object(scrob_import, "find_media", find_media), \
                patch.object(scrob_import, "load_existing_watch_times", AsyncMock(return_value={})), \
                patch.object(scrob_import, "get_dedup_window_minutes", AsyncMock(return_value=0)), \
                patch.object(trakt_router, "_get_or_create_series_media", AsyncMock(return_value=SimpleNamespace(id=900))):
            return await apply_scrob_import(db, job_id=1, user_id=2, data=data, api_key=None, **{**_EMPTY_INCLUDE, **include})

    async def test_tvdb_numbering_is_not_forced_onto_a_tmdb_numbered_show(self) -> None:
        # The target already has this show, matched to TMDB and numbered by it:
        # TheTVDB's S3E4 may be a different episode there, so nothing is guessed.
        db = _InstanceSession()
        db.added.append(Show(id=5, tmdb_id=68595, tvdb_id=83214, canonical_source="tmdb", title="Tatort"))
        data = ScrobImportData(history_episodes=[{
            "type": "episode", "watched_at": "2026-01-05T20:15:00.000Z", "episode": self._EPISODE, "show": self._SHOW,
        }])

        stats = await self._restore(db, data, include_watched=True)

        self.assertEqual((stats["episodes"], stats["skipped"], stats["errors"]), (0, 1, 0))
        self.assertFalse([o for o in db.added if isinstance(o, (Media, WatchEvent))])

    async def test_tvdb_season_rating_is_not_forced_onto_a_tmdb_numbered_show(self) -> None:
        # The show rating carries over to the TMDB series row; TheTVDB's
        # season 3 may not be TMDB's season 3, so that rating is skipped.
        db = _InstanceSession()
        db.added.append(Show(id=5, tmdb_id=68595, tvdb_id=83214, canonical_source="tmdb", title="Tatort"))
        data = ScrobImportData(ratings={
            "movies": [], "episodes": [],
            "shows": [{"rating": 8, "type": "show", "show": self._SHOW}],
            "seasons": [{"rating": 7, "type": "season", "season": {"number": 3}, "show": self._SHOW}],
        })

        stats = await self._restore(db, data, include_ratings=True)

        self.assertEqual((stats["ratings"], stats["skipped"], stats["errors"]), (1, 1, 0))
        self.assertEqual([(r.media_id, r.season_number) for r in db.added if type(r).__name__ == "Rating"], [(900, None)])

    async def test_tvdb_episode_id_owned_by_another_show_is_not_reused(self) -> None:
        db = _InstanceSession()
        db.added.append(Show(id=5, tmdb_id=None, tvdb_id=83214, canonical_source="tvdb", title="Tatort"))
        db.added.append(Media(id=40, tmdb_id=None, tvdb_id=9000001, media_type=MediaType.episode, show_id=6,
                              season_number=1, episode_number=1, title="Someone else's episode"))
        data = ScrobImportData(collection_episodes=[{"type": "episode", "episode": self._EPISODE, "show": self._SHOW}])

        stats = await self._restore(db, data, include_collection=True)

        self.assertEqual((stats["collected"], stats["skipped"], stats["errors"]), (0, 1, 0))
        self.assertEqual([o.id for o in db.added if isinstance(o, Media)], [40])


class ConnectionsImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_fills_currently_unset_fields(self) -> None:
        settings = SimpleNamespace(**{f: None for f in scrob_import._CONNECTIONS_SETTINGS_FIELDS})
        settings.trakt_client_id = "already-set"
        data = ScrobImportData(connections={"trakt_client_id": "imported-value", "mdblist_api_key": "imported-mdblist"})
        db = _FakeSession([[], [settings], []])

        await apply_scrob_import(
            db, job_id=1, user_id=1, data=data, api_key=None,
            **{**_EMPTY_INCLUDE, "include_connections": True},
        )

        self.assertEqual(settings.trakt_client_id, "already-set")
        self.assertEqual(settings.mdblist_api_key, "imported-mdblist")


class DroppedRoundTripTests(unittest.IsolatedAsyncioTestCase):
    """Dropped shows/movies are stored as local row ids in UserSettings, so a
    backup has to carry them by TMDB id and the restore has to map them back
    onto whatever rows the target instance has (#370)."""

    async def _export(self, settings: UserSettings) -> bytes:
        user = SimpleNamespace(id=1, username="alice", api_key="k", created_at=datetime(2026, 1, 1))
        shows = [
            SimpleNamespace(id=8, tmdb_id=1396, tvdb_id=81189, title="Breaking Bad", first_air_date="2008-01-20"),
            SimpleNamespace(id=9, tmdb_id=1399, tvdb_id=121361, title="Game of Thrones", first_air_date="2011-04-17"),
            # TheTVDB-only show: written with its TVDB id, but nothing on import can resolve it yet.
            SimpleNamespace(id=6, tmdb_id=None, tvdb_id=83214, title="Tatort", first_air_date="1970-11-29"),
        ]
        movies = [
            SimpleNamespace(id=3, tmdb_id=550, title="Fight Club", release_date="1999-10-15", media_type=MediaType.movie),
            SimpleNamespace(id=4, tmdb_id=603, title="The Matrix", release_date="1999-03-30", media_type=MediaType.movie),
        ]
        # execute() order: UserProfileData, watch history rows, dropped Show rows, dropped movie Media rows
        db = _FakeSession([[None], [], shows, movies])

        return await data_export.build_export_zip(
            db, user, settings,
            include_watched=True, include_ratings=False, include_collection=False,
            include_lists=False, include_comments=False,
        )

    async def test_dropped_shows_and_movies_survive_export_and_import(self) -> None:
        # Show 7 no longer exists locally; it must not break the export.
        data = parse_scrob_export(await self._export(UserSettings(dropped_shows=[9, 7, 8, 6], dropped_movies=[4, 3])))

        # Drop order, not row order.
        self.assertEqual(data.dropped_shows, [
            {"show": {"title": "Game of Thrones", "year": 2011, "ids": {"tmdb": 1399, "tvdb": 121361}}},
            {"show": {"title": "Breaking Bad", "year": 2008, "ids": {"tmdb": 1396, "tvdb": 81189}}},
            {"show": {"title": "Tatort", "year": 1970, "ids": {"tmdb": None, "tvdb": 83214}}},
        ])
        self.assertEqual(data.dropped_movies, [
            {"movie": {"title": "The Matrix", "year": 1999, "ids": {"tmdb": 603}}},
            {"movie": {"title": "Fight Club", "year": 1999, "ids": {"tmdb": 550}}},
        ])

        # Restore into another instance, where the same titles get different local ids.
        target = UserSettings(user_id=2, dropped_shows=[50], dropped_movies=[])
        # execute() order: total_items update, dropped-shows settings, dropped-movies settings, final update
        db = _FakeSession([[], [target], [target], []])
        get_show = AsyncMock(side_effect=[SimpleNamespace(id=77), SimpleNamespace(id=60)])
        get_movie = AsyncMock(side_effect=[SimpleNamespace(id=88), SimpleNamespace(id=81)])
        with patch.object(scrob_import, "load_existing_watch_times", AsyncMock(return_value={})), \
                patch.object(scrob_import, "get_dedup_window_minutes", AsyncMock(return_value=0)), \
                patch.object(trakt_router, "_get_or_create_show", get_show), \
                patch.object(trakt_router, "_get_or_create_movie_media", get_movie):
            stats = await apply_scrob_import(
                db, job_id=1, user_id=2, data=data, api_key=None,
                **{**_EMPTY_INCLUDE, "include_watched": True},
            )

        self.assertEqual((stats["errors"], stats["skipped"]), (0, 1))
        self.assertEqual([c.args[1:3] for c in get_show.await_args_list], [(1399, "Game of Thrones"), (1396, "Breaking Bad")])
        self.assertEqual([c.args[1:3] for c in get_movie.await_args_list], [(603, "The Matrix"), (550, "Fight Club")])
        # Appended in drop order, so the Dropped page keeps its newest-first order.
        self.assertEqual(target.dropped_shows, [50, 77, 60])
        self.assertEqual(target.dropped_movies, [88, 81])

    async def test_nothing_dropped_writes_empty_files(self) -> None:
        payload = await self._export(UserSettings(dropped_shows=[], dropped_movies=[]))

        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            self.assertEqual(json.loads(archive.read("scrob-dropped-shows.json")), [])
            self.assertEqual(json.loads(archive.read("scrob-dropped-movies.json")), [])


class ImportEndpointValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_upload_is_rejected_without_buffering_it_all(self) -> None:
        chunk = b"0" * (2 * 1024 * 1024)
        read_calls = 0

        class _FakeUploadFile:
            filename = "export.zip"

            async def read(self, size: int = -1) -> bytes:
                nonlocal read_calls
                read_calls += 1
                return chunk

        with patch.object(export_router, "MAX_TOTAL_SIZE", 1024 * 1024):
            with self.assertRaises(HTTPException) as ctx:
                await export_router.import_data(
                    background_tasks=SimpleNamespace(add_task=lambda *a, **k: None),
                    file=_FakeUploadFile(),
                    watched=True, ratings=True, collection=True, lists=True, comments=True,
                    api_keys=False, media_connections=False, scrobble_connections=False, connections=False,
                    db=None, current_user=SimpleNamespace(id=1),
                )

        self.assertEqual(ctx.exception.status_code, 413)
        self.assertEqual(read_calls, 1)

    async def test_non_zip_filename_is_rejected(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await export_router.import_data(
                background_tasks=SimpleNamespace(add_task=lambda *a, **k: None),
                file=SimpleNamespace(filename="export.rar"),
                watched=True, ratings=True, collection=True, lists=True, comments=True,
                api_keys=False, media_connections=False, scrobble_connections=False, connections=False,
                db=None, current_user=SimpleNamespace(id=1),
            )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_no_categories_selected_is_rejected(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            await export_router.import_data(
                background_tasks=SimpleNamespace(add_task=lambda *a, **k: None),
                file=SimpleNamespace(filename="export.zip"),
                watched=False, ratings=False, collection=False, lists=False, comments=False,
                api_keys=False, media_connections=False, scrobble_connections=False, connections=False,
                db=None, current_user=SimpleNamespace(id=1),
            )
        self.assertEqual(ctx.exception.status_code, 400)


class ParseCollectedAtTests(unittest.TestCase):
    """The exporter writes collected_at for every collection entry, so a
    restore should keep those dates instead of restamping the whole
    collection as added today."""

    def test_reads_the_date_the_exporter_writes(self):
        # Format comes from core/data_export.py's _iso().
        entry = {"collected_at": "2019-05-01T08:00:00.000Z"}
        self.assertEqual(scrob_import._parse_collected_at(entry), datetime(2019, 5, 1, 8, 0, 0))

    def test_offsets_are_converted_to_naive_utc(self):
        entry = {"collected_at": "2019-05-01T10:00:00+02:00"}
        self.assertEqual(scrob_import._parse_collected_at(entry), datetime(2019, 5, 1, 8, 0, 0))

    def test_missing_or_malformed_dates_fall_back_to_the_default(self):
        for entry in ({}, {"collected_at": None}, {"collected_at": ""}, {"collected_at": "nonsense"}):
            self.assertIsNone(scrob_import._parse_collected_at(entry), entry)


if __name__ == "__main__":
    unittest.main()
