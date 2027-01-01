"""A play that was only started (WatchEvent.completed is False) is not "watched" for Bingebase and Kodi."""
import json
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from starlette.requests import Request

import db as db_module
from models.base import Base, CollectionSource, MediaType
from models.events import WatchEvent
from models.media import Media
from models.show import Show
from models.sync import SyncJob, SyncStatus
from models.users import User, UserSettings
from routers import bingebase as bingebase_router
from routers import webhooks as webhooks_router

STARTED, FINISHED = datetime(2026, 1, 20), datetime(2026, 1, 5)


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


class _PlaysCase(unittest.IsolatedAsyncioTestCase):
    """Movies/shows 1 (only started) and 2 (finished, then started again)."""

    settings: dict = {}

    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.Session() as db:
            db.add(User(id=1, username="alice", email="a@example.com", api_key="key-alice"))
            # The JSON server defaults are PostgreSQL literals, SQLite cannot read them back.
            db.add(UserSettings(user_id=1, next_up_hidden_shows=[], dropped_shows=[], dropped_movies=[], **self.settings))
            db.add(SyncJob(id=1, user_id=1, source=CollectionSource.trakt, status=SyncStatus.pending, job_type="push"))
            for n in (1, 2):
                db.add(Media(id=n, tmdb_id=n, media_type=MediaType.movie, title=f"m{n}"))
                db.add(Show(id=n, tmdb_id=100 + n, title=f"s{n}"))
                db.add(Media(id=20 + n, tmdb_id=200 + n, media_type=MediaType.episode, title="e", show_id=n,
                             season_number=1, episode_number=1))
                for played in (n, 20 + n):
                    db.add(WatchEvent(user_id=1, media_id=played, watched_at=STARTED, completed=False))
                    if n == 2:
                        db.add(WatchEvent(user_id=1, media_id=played, watched_at=FINISHED, completed=True))
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _assert_job_completed(self):
        async with self.Session() as db:
            job = await db.get(SyncJob, 1)
        self.assertEqual((job.status, job.error_message), (SyncStatus.completed, None))


class BingebasePushTests(_PlaysCase):
    settings = dict(bingebase_scrobble=True, bingebase_webhook_url="https://bingebase.example/hook")

    async def test_only_finished_plays_are_sent(self):
        send = AsyncMock()
        with patch.object(db_module, "AsyncSessionLocal", self.Session), \
             patch.object(webhooks_router, "_maybe_bingebase_scrobble", send), \
             patch.object(bingebase_router.asyncio, "sleep", AsyncMock()):
            await bingebase_router.run_bingebase_push(1, 1)
        await self._assert_job_completed()
        self.assertEqual(sorted(c.args[1].id for c in send.await_args_list), [2, 22])


class KodiTests(_PlaysCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Other test files leave pushed marks for user 1 / media 1 in this module-wide
        # cache; the mark under test would then be taken for an echo.
        pushed = patch.dict(webhooks_router._recently_pushed_watched, clear=True)
        pushed.start()
        self.addCleanup(pushed.stop)

    async def test_history_counts_only_finished_plays(self):
        async with self.Session() as db:
            result = await webhooks_router.kodi_library_history(db=db, user=await db.get(User, 1))
        self.assertEqual(result, {
            "movies": [{"tmdb_id": 2, "play_count": 1}],
            "episodes": [{"show_tmdb_id": 102, "season_number": 1, "episode_number": 1, "play_count": 1}],
        })

    async def _mark_watched(self, media_id: int) -> dict:
        """Send the add-on's library "mark as watched" for movie `media_id`."""
        body = json.dumps({
            "method": "Player.OnStop", "source": "library_update",
            "position_seconds": 6000, "total_seconds": 6000,
            "item": {"type": "movie", "id": media_id, "title": f"m{media_id}", "uniqueid": {"tmdb": str(media_id)}},
        }).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async with self.Session() as db:
            with patch.object(webhooks_router, "find_or_create_media_kodi",
                              AsyncMock(return_value=await db.get(Media, media_id))), \
                 patch.object(webhooks_router, "_backfill_kodi_runtime", AsyncMock()), \
                 patch.object(webhooks_router, "_get_tmdb_key", AsyncMock(return_value=None)):
                request = Request({"type": "http", "method": "POST", "headers": []}, receive)
                return await webhooks_router._handle_kodi_webhook(request, db, await db.get(User, 1))

    async def _finished(self, media_id: int) -> int:
        async with self.Session() as db:
            rows = await db.execute(select(WatchEvent.id).where(
                WatchEvent.media_id == media_id, WatchEvent.completed.is_(True)))
            return len(rows.all())

    async def test_mark_watched_counts_for_a_title_that_was_only_started(self):
        self.assertEqual((await self._mark_watched(1))["status"], "ok")
        self.assertEqual(await self._finished(1), 1)
        # Kodi echoing the same state back must still add nothing.
        self.assertEqual((await self._mark_watched(1))["status"], "ignored")
        self.assertEqual(await self._finished(1), 1)

    async def test_mark_watched_is_ignored_for_a_finished_title(self):
        self.assertEqual((await self._mark_watched(2))["status"], "ignored")
        self.assertEqual(await self._finished(2), 1)


if __name__ == "__main__":
    unittest.main()
