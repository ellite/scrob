"""Watch-through from a TheTVDB episode page of a show that is also on TMDB:
episodes are numbered TheTVDB's way, and some have no TMDB counterpart."""
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from models.base import Base
from models.episode_order import EpisodeOrderMapping
from models.events import WatchEvent
from models.media import Media
from models.show import Show
from models.users import User
from routers import history


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


def tvdb_episode(number):
    return {"id": 9000 + number, "number": number, "seasonNumber": 2, "name": f"E{number}", "aired": "2020-01-01"}


class TvdbWatchThroughTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401 - registers every table on Base.metadata

        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(engine.dispose)
        self.db = async_sessionmaker(engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.db.close)
        self.user = User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x")
        self.db.add(self.user)
        # TMDB calls TheTVDB's season 2 part of its season 1 (episodes 11-12),
        # and has two episodes of its own season 2.
        self.db.add(Show(id=1, tmdb_id=100, tvdb_id=200, title="Show", tmdb_data={"seasons": [
            {"season_number": 1, "episode_count": 12}, {"season_number": 2, "episode_count": 2},
        ]}))
        for tvdb_number, tmdb_number in ((1, 11), (3, 12)):
            self.db.add(EpisodeOrderMapping(
                series_tmdb_id=100, tmdb_season_number=1, tmdb_episode_number=tmdb_number,
                tmdb_episode_id=500 + tmdb_number, tvdb_id=9000 + tvdb_number,
                tvdb_season_number=2, tvdb_episode_number=tvdb_number,
            ))
        await self.db.commit()

        tmdb_season = {"episodes": [
            {"episode_number": n, "id": 500 + n, "name": f"T{n}", "air_date": "2020-01-01"} for n in (10, 11, 12)
        ]}
        for target, replacement in (
            ("routers.history.get_user_tmdb_key", AsyncMock(return_value="k")),
            ("routers.shows.get_user_tvdb_key", AsyncMock(return_value="k")),
            ("routers.history.get_user_metadata_language", AsyncMock(return_value=None)),
            ("routers.history._push_watch_state", AsyncMock()),
            ("core.tmdb.get_season", AsyncMock(return_value=tmdb_season)),
            ("core.tvdb.get_series_episodes", AsyncMock(return_value=[tvdb_episode(n) for n in (1, 2, 3, 4, 5)])),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _watched_positions(self):
        rows = await self.db.execute(
            select(Media.season_number, Media.episode_number)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
        )
        return sorted(tuple(r) for r in rows)

    async def _watch_through(self, episode):
        body = history.SeasonWatchRequest(
            series_tmdb_id=100, series_tvdb_id=200, season_number=2,
            through_episode=episode, episode_order="tvdb",
        )
        return await history.mark_season_watched(body, db=self.db, current_user=self.user)

    async def test_mapped_episodes_go_to_tmdb_positions_and_tvdb_only_ones_keep_theirs(self):
        # TVDB 1 and 3 are mapped, 2 is unmatched (TMDB has an S2E2), 4 is
        # TVDB-only and 5 is past the cutoff.
        result = await self._watch_through(4)
        self.assertEqual(result["count"], 3)
        self.assertEqual(await self._watched_positions(), [(1, 11), (1, 12), (2, 4)])

    async def test_only_tvdb_only_episodes(self):
        with patch("core.tvdb.get_series_episodes", AsyncMock(return_value=[tvdb_episode(4), tvdb_episode(5)])):
            result = await self._watch_through(5)
        self.assertEqual(result["count"], 2)
        self.assertEqual(await self._watched_positions(), [(2, 4), (2, 5)])

    async def test_repeating_it_adds_nothing(self):
        await self._watch_through(4)
        self.assertEqual((await self._watch_through(4))["count"], 0)


if __name__ == "__main__":
    unittest.main()
