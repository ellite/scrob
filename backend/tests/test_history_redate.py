"""POST /history/events/redate (#406): move several plays to one new date,
and keep syncs/imports from adding a moved play back at its old time."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from core.watch_dedup import find_duplicate_watch_event, is_duplicate_watch_time, load_existing_watch_times
from dependencies import get_current_user_or_api_key
from models.base import MediaType
from models.events import WatchEvent
from models.media import Media
from models.users import User
from routers import history, sync


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    """JSONB is PostgreSQL-only and has no SQLite rendering of its own."""
    return "JSON"


MOVIE_EVENT = 901
EPISODE_EVENT = 902
OTHER_USERS_EVENT = 903
MOVIE_AT = datetime(2026, 10, 20, 18, 0)
EPISODE_AT = datetime(2026, 10, 21, 20, 0)


class RedateEventsTests(unittest.IsolatedAsyncioTestCase):
    """Runs against a real (SQLite) session so the stored rows are what is
    checked, not which statements a mock happened to see."""

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            for table in (User.__table__, Media.__table__, WatchEvent.__table__):
                await conn.run_sync(table.create)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.Session() as s:
            s.add(User(id=7, email="a@b.c", username="alice", api_key="k-alice"))
            s.add(User(id=8, email="d@e.f", username="bob", api_key="k-bob"))
            s.add(Media(id=10, tmdb_id=550, media_type=MediaType.movie, title="Fight Club"))
            s.add(Media(id=20, tmdb_id=62085, media_type=MediaType.episode, title="Pilot",
                        season_number=1, episode_number=1))
            s.add(WatchEvent(
                id=MOVIE_EVENT, user_id=7, media_id=10, watched_at=MOVIE_AT,
                created_at=datetime(2026, 10, 22, 18, 0), completed=True,
                source="plex", play_count=1, progress_percent=1.0, provisional=True,
            ))
            s.add(WatchEvent(
                id=EPISODE_EVENT, user_id=7, media_id=20, watched_at=EPISODE_AT,
                created_at=datetime(2026, 10, 22, 18, 0), completed=True,
                source="trakt", play_count=1, progress_percent=1.0,
            ))
            s.add(WatchEvent(
                id=OTHER_USERS_EVENT, user_id=8, media_id=10, watched_at=datetime(2026, 10, 1, 12, 0),
                created_at=datetime(2026, 10, 2, 12, 0), completed=True,
                source="manual", play_count=1, progress_percent=1.0,
            ))
            await s.commit()

    async def _redate(self, ids: list[int], watched_at: str, *, user_id: int = 7) -> dict:
        async with self.Session() as db:
            user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
            with patch("routers.history._push_watch_state", AsyncMock()) as push:
                response = await history.redate_events_bulk(
                    history.BulkRedateEventsRequest(ids=ids, watched_at=watched_at), db, user,
                )
        self.push = push
        return response

    async def _stored(self, event_id: int) -> WatchEvent:
        async with self.Session() as s:
            return (await s.execute(select(WatchEvent).where(WatchEvent.id == event_id))).scalar_one()

    async def test_selected_plays_move_and_keep_their_original_time(self) -> None:
        response = await self._redate([MOVIE_EVENT, EPISODE_EVENT], "2026-10-19T19:30:00")

        self.assertEqual(response, {"status": "ok", "updated": 2})
        movie, episode = await self._stored(MOVIE_EVENT), await self._stored(EPISODE_EVENT)
        self.assertEqual(movie.watched_at, datetime(2026, 10, 19, 19, 30))
        self.assertEqual(episode.watched_at, datetime(2026, 10, 19, 19, 30))
        self.assertEqual(movie.original_watched_at, MOVIE_AT)
        self.assertEqual(episode.original_watched_at, EPISODE_AT)
        self.assertEqual(movie.source, "plex")
        self.assertTrue(movie.completed)
        # Otherwise the next Plex backfill "corrects" the user's date back.
        self.assertFalse(movie.provisional)
        # Still watched either way; a push would add a second play on Trakt.
        self.push.assert_not_awaited()

    async def test_offset_is_stored_as_naive_utc(self) -> None:
        await self._redate([MOVIE_EVENT], "2026-10-19T21:30:00+02:00")

        self.assertEqual((await self._stored(MOVIE_EVENT)).watched_at, datetime(2026, 10, 19, 19, 30))

    async def test_another_users_play_is_ignored(self) -> None:
        response = await self._redate([OTHER_USERS_EVENT, MOVIE_EVENT], "2026-10-19T10:00:00")

        self.assertEqual(response["updated"], 1)
        other = await self._stored(OTHER_USERS_EVENT)
        self.assertEqual(other.watched_at, datetime(2026, 10, 1, 12, 0))
        self.assertIsNone(other.original_watched_at)

    async def test_play_already_at_that_time_is_left_alone(self) -> None:
        response = await self._redate([MOVIE_EVENT], "2026-10-20T18:00:00")

        self.assertEqual(response["updated"], 0)
        stored = await self._stored(MOVIE_EVENT)
        self.assertIsNone(stored.original_watched_at)
        self.assertTrue(stored.provisional)

    async def test_second_move_keeps_the_first_original(self) -> None:
        await self._redate([MOVIE_EVENT], "2026-10-19T10:00:00")
        await self._redate([MOVIE_EVENT], "2026-10-18T10:00:00")

        stored = await self._stored(MOVIE_EVENT)
        self.assertEqual(stored.watched_at, datetime(2026, 10, 18, 10, 0))
        self.assertEqual(stored.original_watched_at, MOVIE_AT)

    async def test_unknown_old_date_leaves_no_original(self) -> None:
        # No source matches a play by an unknown time, so there is nothing to remember.
        async with self.Session() as s:
            (await s.get(WatchEvent, EPISODE_EVENT)).watched_at = None
            await s.commit()

        await self._redate([EPISODE_EVENT], "2026-01-01T10:00:00")

        stored = await self._stored(EPISODE_EVENT)
        self.assertEqual(stored.watched_at, datetime(2026, 1, 1, 10, 0))
        self.assertIsNone(stored.original_watched_at)

    async def test_live_dedup_check_finds_a_moved_play_at_its_original_time(self) -> None:
        # One check for webhooks, the Arvio pull and manual logging alike.
        await self._redate([MOVIE_EVENT], "2026-01-01T10:00:00")

        async with self.Session() as db:
            found = await find_duplicate_watch_event(db, 7, 10, MOVIE_AT + timedelta(minutes=3), 5)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, MOVIE_EVENT)

    async def test_import_preload_counts_the_original_time(self) -> None:
        # Trakt, Simkl and Scrob imports all dedupe through this preload.
        await self._redate([MOVIE_EVENT], "2026-01-01T10:00:00")

        async with self.Session() as db:
            times = await load_existing_watch_times(db, 7)

        self.assertTrue(is_duplicate_watch_time(times, 10, MOVIE_AT, 5))
        self.assertTrue(is_duplicate_watch_time(times, 10, datetime(2026, 1, 1, 10, 0), 5))


class RedateRequestTests(unittest.TestCase):
    def test_request_needs_ids_and_a_date(self) -> None:
        with self.assertRaises(ValidationError):
            history.BulkRedateEventsRequest(ids=[], watched_at="2026-01-01T10:00:00")
        with self.assertRaises(ValidationError):
            history.BulkRedateEventsRequest(ids=[1])

    def test_route_uses_the_scope_checking_dependency(self) -> None:
        # Like the bulk delete: session and API-key auth.
        route = next(
            r for r in history.router.routes
            if r.path == "/events/redate" and "POST" in r.methods
        )
        self.assertIn(get_current_user_or_api_key, {d.call for d in route.dependant.dependencies})


class MovedPlayIsNotAddedBackTests(unittest.IsolatedAsyncioTestCase):
    """A moved play still exists at its original time in the source it came
    from; each sync that recognises plays by time must treat that copy as
    already recorded."""

    ORIGINAL = datetime(2026, 10, 20, 18, 0)
    EDITED = datetime(2026, 10, 1, 12, 0)

    async def _plex_backfill(self, viewed: datetime):
        from tests.test_sync import _PlexHistoryFakeDB

        db = _PlexHistoryFakeDB(
            SimpleNamespace(plex_history_cursor_at=None),
            [(901, 10, self.EDITED, False, self.ORIGINAL)],
        )
        entry = {"type": "movie", "ratingKey": "555",
                 "viewedAt": int(viewed.replace(tzinfo=timezone.utc).timestamp())}
        with (
            patch.object(sync, "async_sessionmaker", return_value=lambda *a, **k: db),
            patch.object(sync.plex, "get_history", AsyncMock(return_value=[entry])),
            patch.object(sync, "record_rewatch_progress", AsyncMock()),
        ):
            new_events, _reconciled, _unmatched = await sync._backfill_plex_watch_history(
                user_id=1, connection_id=1, p_url="http://plex", p_token="token",
                server_username=None, ratingkey_to_media={"555": 10},
            )
        return new_events, db

    async def test_plex_backfill_does_not_re_add_the_original_play(self) -> None:
        new_events, db = await self._plex_backfill(self.ORIGINAL)

        self.assertEqual(new_events, 0)
        self.assertEqual(db.added, [])
        self.assertEqual(db.updates, [])

    async def test_plex_backfill_matches_a_moved_webhook_estimate_within_the_webhook_window(self) -> None:
        # Moved while still provisional: the original is the webhook's
        # receipt time, Plex's own viewedAt is 5 minutes later.
        new_events, db = await self._plex_backfill(self.ORIGINAL + timedelta(minutes=5))

        self.assertEqual(new_events, 0)
        self.assertEqual(db.added, [])
        self.assertEqual(db.updates, [])  # the user's date is not "corrected"

    async def test_plex_backfill_still_adds_a_different_play(self) -> None:
        new_events, db = await self._plex_backfill(self.ORIGINAL + timedelta(days=2))

        self.assertEqual(new_events, 1)
        self.assertEqual(len(db.added), 1)

    async def test_mdblist_import_does_not_re_add_the_original_play(self) -> None:
        from routers.mdblist import _import_watched
        from tests.test_mdblist import _WatchedFakeSessionWithHistory

        db = _WatchedFakeSessionWithHistory([(1, self.EDITED, self.ORIGINAL)])
        payload = {"movies": [{"ids": {"tmdb": 100}, "watched_at": "2026-10-20T18:00:00Z"}], "episodes": []}
        stats = {"watched": 0, "skipped": 0, "errors": 0}

        async def resolve(db, kind, entry, api_key, external_cache):
            return SimpleNamespace(id=1)

        with patch("routers.mdblist._resolve_media", side_effect=resolve):
            changed = await _import_watched(db, user_id=35, payload=payload, api_key=None, external_cache={}, stats=stats)

        self.assertEqual(db.added, [])
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(changed, set())

    async def test_nuvio_pull_does_not_re_add_the_original_play(self) -> None:
        movie = Media(id=10, tmdb_id=603, media_type=MediaType.movie, title="The Matrix")
        db = SimpleNamespace(
            execute=AsyncMock(side_effect=[
                SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [movie])),
                SimpleNamespace(all=lambda: [(10, self.EDITED, self.ORIGINAL)]),
                SimpleNamespace(scalar_one_or_none=lambda: None),  # dedup window setting
            ]),
            add=MagicMock(),
            commit=AsyncMock(),
        )
        row = {"content_id": "tt0133093", "content_type": "movie",
               "watched_at": int(self.ORIGINAL.replace(tzinfo=timezone.utc).timestamp() * 1000)}

        added = await sync._apply_nuvio_watch_history(
            db, user_id=7, rows=[row], show_map={}, tmdb_ids={"tt0133093": 603},
        )

        self.assertEqual(added, set())
        db.add.assert_not_called()

    async def _trakt_push(self, remote_movies: list) -> AsyncMock:
        from routers import trakt as trakt_router
        from tests.test_trakt import _FakeSession

        settings = SimpleNamespace(
            trakt_access_token="access-token", trakt_client_id="client-id",
            trakt_token_expires_at=9_999_999_999, trakt_push_watched=True,
            trakt_push_collection=False, trakt_push_ratings=False, trakt_push_dropped=False,
        )
        movie = Media(id=10, tmdb_id=550, media_type=MediaType.movie, title="Fight Club")
        session = _FakeSession(settings, [(10, self.EDITED, self.ORIGINAL)], [movie], [])
        add_batch = AsyncMock(return_value=None)
        get_movies = AsyncMock(return_value=remote_movies)
        with (
            patch.object(trakt_router, "async_sessionmaker", return_value=lambda: session),
            patch.object(trakt_router.trakt_client, "get_history_movies", get_movies),
            patch.object(trakt_router.trakt_client, "get_history_episodes", AsyncMock(return_value=[])),
            patch.object(trakt_router.trakt_client, "add_to_history_batch", add_batch),
        ):
            await trakt_router._run_trakt_push(user_id=1, job_id=70)
        # The fetched window has to reach the original time.
        self.assertLessEqual(get_movies.await_args.kwargs["start_at"], self.EDITED)
        self.assertGreaterEqual(get_movies.await_args.kwargs["end_at"], self.ORIGINAL)
        return add_batch

    async def test_trakt_push_skips_a_play_trakt_has_at_its_original_time(self) -> None:
        remote = {"id": 1, "watched_at": "2026-10-20T18:00:00.000Z", "movie": {"ids": {"tmdb": 550}}}
        add_batch = await self._trakt_push([remote])
        add_batch.assert_not_awaited()

    async def test_trakt_push_sends_a_moved_play_trakt_never_had(self) -> None:
        add_batch = await self._trakt_push([])
        add_batch.assert_awaited_once_with("client-id", "access-token", [(550, self.EDITED)], [])


if __name__ == "__main__":
    unittest.main()
