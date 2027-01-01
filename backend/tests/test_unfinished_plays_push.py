"""A play that was only started (WatchEvent.completed is False) never reaches WeTrakr or Simkl as "watched"."""
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from models.base import Base, CollectionSource, MediaType
from models.events import WatchEvent
from models.media import Media
from models.ratings import Rating
from models.show import Show
from models.sync import SyncJob, SyncStatus
from models.users import User, UserSettings
from routers import simkl as simkl_router
from routers import sync as sync_router
from routers import wetrakr as wetrakr_router

STARTED, FINISHED = datetime(2026, 1, 20), datetime(2026, 1, 5)


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


class _PushCase(unittest.IsolatedAsyncioTestCase):
    """Movies/shows 1 (only started) and 2 (finished, then started again), each rated 8."""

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
                db.add(Media(id=10 + n, tmdb_id=100 + n, media_type=MediaType.series, title=f"s{n}"))
                db.add(Media(id=20 + n, tmdb_id=200 + n, media_type=MediaType.episode, title="e", show_id=n,
                             season_number=1, episode_number=1))
                for rated in (n, 10 + n):
                    db.add(Rating(user_id=1, media_id=rated, rating=8.0))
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


class WeTrakrPushTests(_PushCase):
    settings = dict(wetrakr_access_token="tok", wetrakr_push_watched=True)

    async def test_only_finished_titles_are_sent(self):
        send = AsyncMock()
        with patch.object(wetrakr_router, "engine", self.engine), \
             patch.object(wetrakr_router, "ensure_valid_wetrakr_token", AsyncMock(return_value="tok")), \
             patch.object(wetrakr_router.wetrakr_client, "add_to_watched_batch", send):
            await wetrakr_router._run_wetrakr_push(1, 1)
        await self._assert_job_completed()
        movies = [m for call in send.await_args_list for m in call.args[1]]
        episodes = [e for call in send.await_args_list for e in call.args[2]]
        self.assertEqual(movies, [(2, FINISHED)])
        self.assertEqual(episodes, [(102, 1, 1, FINISHED)])


class SimklRatingTests(_PushCase):
    settings = dict(simkl_client_id="cid", simkl_access_token="tok", simkl_push_ratings=True)

    async def test_full_push_rates_only_finished_titles(self):
        send = AsyncMock()
        with patch.object(simkl_router, "engine", self.engine), \
             patch.object(simkl_router, "ensure_simkl_token_fresh", AsyncMock()), \
             patch.object(simkl_router.simkl_client, "set_ratings_batch", send):
            await simkl_router._run_simkl_push(1, 1)
        await self._assert_job_completed()
        movies = [tmdb_id for call in send.await_args_list for tmdb_id, _ in call.args[2]]
        shows = [tmdb_id for call in send.await_args_list for tmdb_id, _ in call.args[3]]
        self.assertEqual((movies, shows), ([2], [102]))

    async def test_new_rating_is_sent_only_for_finished_titles(self):
        movie, show = AsyncMock(), AsyncMock()
        ratings = {(media_id, None): 8.0 for media_id in (1, 2, 11, 12)}
        with patch.object(simkl_router.simkl_client, "set_movie_rating", movie), \
             patch.object(simkl_router.simkl_client, "set_show_rating", show):
            async with self.Session() as db:
                settings = await db.get(UserSettings, 1)
                await sync_router._fan_out_changes_to_other_connections(db, 1, None, set(), ratings, settings=settings)
        self.assertEqual([c.args[2] for c in movie.await_args_list], [2])
        self.assertEqual([c.args[2] for c in show.await_args_list], [102])


if __name__ == "__main__":
    unittest.main()
