"""Database-backed behavioral regression tests for webhook progress cleanup (#584, BEL-64).

Verifies that duplicate completion webhooks and pushed-watched echo webhooks:
1. Delete stale playback progress updated on or before completion/push time.
2. Preserve genuine newer rewatch progress (even at >= 85% progress, e.g. 90%)
   updated after the completion/push time.
3. Isolate progress cleanup to the matching user and media item.
"""
import os
import unittest
from datetime import timedelta

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from core.timeutil import utcnow
from models.base import Base, MediaType
from models.events import WatchEvent
from models.media import Media
from models.playback_progress import PlaybackProgress
from models.users import User
from routers.webhooks import _write_watch_event, _recently_pushed_watched

USER, OTHER = 1, 2
MEDIA_1, MEDIA_2 = 1, 2


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class WebhookProgressCleanupBehavioralTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401 - registers every table

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

        async with self.Session() as db:
            db.add_all([
                User(id=USER, email="user@test.com", username="user", api_key="k-user"),
                User(id=OTHER, email="other@test.com", username="other", api_key="k-other"),
                Media(id=MEDIA_1, media_type=MediaType.episode, title="Episode 1"),
                Media(id=MEDIA_2, media_type=MediaType.episode, title="Episode 2"),
            ])
            await db.commit()

        _recently_pushed_watched.clear()
        self.addAsyncCleanup(self._cleanup_recently_pushed)

    async def _cleanup_recently_pushed(self):
        _recently_pushed_watched.clear()

    async def _get_progress(self, user_id=USER, media_id=MEDIA_1):
        async with self.Session() as db:
            res = await db.execute(
                select(PlaybackProgress).where(
                    PlaybackProgress.user_id == user_id,
                    PlaybackProgress.media_id == media_id,
                )
            )
            return res.scalar_one_or_none()

    # --- Duplicate completion webhook tests ---

    async def test_duplicate_webhook_preserves_newer_high_progress_rewatch(self):
        """BEL-64: A genuine rewatch started after completion (e.g. at 90% progress)
        must NOT be deleted when a duplicate completion webhook arrives within the dedup window."""
        t = utcnow() - timedelta(minutes=1)
        async with self.Session() as db:
            # Existing completed watch event at T
            db.add(WatchEvent(
                user_id=USER, media_id=MEDIA_1, watched_at=t,
                completed=True, play_count=1, progress_percent=1.0,
            ))
            # Genuine rewatch updated 10 seconds after completion at 90%
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_1, progress_percent=0.90,
                progress_seconds=1080, updated_at=t + timedelta(seconds=10),
            ))
            await db.commit()

        # Duplicate completion webhook arrives now (within 5-min dedup window of T)
        async with self.Session() as db:
            consumed = await _write_watch_event(
                db, user_id=USER, media_id=MEDIA_1, progress_percent=1.0,
                progress_seconds=1200, completed=True, window_minutes=5,
            )
            await db.commit()
            self.assertTrue(consumed)

        # Confirm duplicate was recognized (no second WatchEvent created)
        async with self.Session() as db:
            events = (await db.execute(select(WatchEvent).where(WatchEvent.user_id == USER, WatchEvent.media_id == MEDIA_1))).all()
            self.assertEqual(len(events), 1)

        # Row must still exist!
        prog = await self._get_progress(USER, MEDIA_1)
        self.assertIsNotNone(prog, "Newer 90% rewatch progress was incorrectly deleted on duplicate webhook!")
        self.assertAlmostEqual(prog.progress_percent, 0.90)

    async def test_duplicate_webhook_deletes_stale_progress(self):
        """A stale progress row updated before the completed event must be deleted."""
        t = utcnow() - timedelta(minutes=1)
        async with self.Session() as db:
            db.add(WatchEvent(
                user_id=USER, media_id=MEDIA_1, watched_at=t,
                completed=True, play_count=1, progress_percent=1.0,
            ))
            # Stale progress recorded before T
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_1, progress_percent=0.90,
                progress_seconds=1080, updated_at=t - timedelta(seconds=10),
            ))
            await db.commit()

        async with self.Session() as db:
            consumed = await _write_watch_event(
                db, user_id=USER, media_id=MEDIA_1, progress_percent=1.0,
                progress_seconds=1200, completed=True, window_minutes=5,
            )
            await db.commit()
            self.assertTrue(consumed)

        prog = await self._get_progress(USER, MEDIA_1)
        self.assertIsNone(prog, "Stale progress row was not deleted on duplicate webhook!")

    async def test_duplicate_webhook_deletes_stale_progress_updated_at_exact_completion_time(self):
        """Stale progress row updated at exactly T must be deleted."""
        t = utcnow() - timedelta(minutes=1)
        async with self.Session() as db:
            db.add(WatchEvent(
                user_id=USER, media_id=MEDIA_1, watched_at=t,
                completed=True, play_count=1, progress_percent=1.0,
            ))
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_1, progress_percent=0.75,
                progress_seconds=900, updated_at=t,
            ))
            await db.commit()

        async with self.Session() as db:
            consumed = await _write_watch_event(
                db, user_id=USER, media_id=MEDIA_1, progress_percent=1.0,
                progress_seconds=1200, completed=True, window_minutes=5,
            )
            await db.commit()
            self.assertTrue(consumed)

        prog = await self._get_progress(USER, MEDIA_1)
        self.assertIsNone(prog)

    # --- Pushed-watched echo webhook tests ---

    async def test_echo_webhook_preserves_newer_high_progress_rewatch(self):
        """BEL-64: A genuine rewatch updated after pushed_at (at 90% progress)
        must NOT be deleted when a pushed-watched echo arrives."""
        pushed_time = utcnow()
        # Simulate pushing watched state at pushed_time
        _recently_pushed_watched.setdefault((USER, MEDIA_1), []).append(pushed_time)

        async with self.Session() as db:
            # Genuine rewatch updated after pushed_at at 90%
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_1, progress_percent=0.90,
                progress_seconds=1080, updated_at=pushed_time + timedelta(seconds=1),
            ))
            await db.commit()

        async with self.Session() as db:
            # Echo webhook arrives
            consumed = await _write_watch_event(
                db, user_id=USER, media_id=MEDIA_1, progress_percent=1.0,
                progress_seconds=1200, completed=True,
            )
            await db.commit()
            self.assertFalse(consumed)  # Echo is consumed, returns False

        prog = await self._get_progress(USER, MEDIA_1)
        self.assertIsNotNone(prog, "Newer 90% rewatch progress was incorrectly deleted on echo webhook!")
        self.assertAlmostEqual(prog.progress_percent, 0.90)

    async def test_echo_webhook_deletes_stale_progress(self):
        """A stale progress row updated at or before pushed_at must be deleted on echo."""
        pushed_time = utcnow()
        _recently_pushed_watched.setdefault((USER, MEDIA_1), []).append(pushed_time)

        async with self.Session() as db:
            # Stale progress updated before push
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_1, progress_percent=0.90,
                progress_seconds=1080, updated_at=pushed_time - timedelta(seconds=1),
            ))
            await db.commit()

        async with self.Session() as db:
            consumed = await _write_watch_event(
                db, user_id=USER, media_id=MEDIA_1, progress_percent=1.0,
                progress_seconds=1200, completed=True,
            )
            await db.commit()
            self.assertFalse(consumed)

        prog = await self._get_progress(USER, MEDIA_1)
        self.assertIsNone(prog, "Stale progress was not deleted on echo webhook!")

    async def test_cleanup_is_isolated_to_user_and_media(self):
        """Ensure other users' progress and other media items are not deleted."""
        t = utcnow() - timedelta(minutes=1)
        async with self.Session() as db:
            db.add(WatchEvent(
                user_id=USER, media_id=MEDIA_1, watched_at=t,
                completed=True, play_count=1, progress_percent=1.0,
            ))
            # Target stale progress
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_1, progress_percent=0.90,
                progress_seconds=1080, updated_at=t - timedelta(seconds=10),
            ))
            # Other user progress
            db.add(PlaybackProgress(
                user_id=OTHER, media_id=MEDIA_1, progress_percent=0.90,
                progress_seconds=1080, updated_at=t - timedelta(seconds=10),
            ))
            # Other media progress
            db.add(PlaybackProgress(
                user_id=USER, media_id=MEDIA_2, progress_percent=0.90,
                progress_seconds=1080, updated_at=t - timedelta(seconds=10),
            ))
            await db.commit()

        async with self.Session() as db:
            await _write_watch_event(
                db, user_id=USER, media_id=MEDIA_1, progress_percent=1.0,
                progress_seconds=1200, completed=True, window_minutes=5,
            )
            await db.commit()

        # Target item should be deleted
        self.assertIsNone(await self._get_progress(USER, MEDIA_1))
        # Other user and other media items must still exist
        self.assertIsNotNone(await self._get_progress(OTHER, MEDIA_1))
        self.assertIsNotNone(await self._get_progress(USER, MEDIA_2))
