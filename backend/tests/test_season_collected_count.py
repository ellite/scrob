"""Show detail season states carry the real number of collected episodes per
season (`collected_count`), so the season card can say "N in collection"
without deriving it from the rounded collection_pct. Covers the three places
that build season states: TMDB aired order, a non-aired episode order, and
the TVDB show page."""
import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

import models  # noqa: F401 - registers every table on Base.metadata
from models.episode_order import ShowEpisodePosition, UserShowEpisodeOrder
from models.base import Base
from models.collection import Collection
from models.media import Media, MediaType
from models.show import Show
from routers import shows

TMDB_ID = 4321
TVDB_ID = 8765
USER = 1
OTHER_USER = 2


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class _DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

    async def _show(self, db, *, tmdb_id=TMDB_ID, tvdb_id=None, canonical="tmdb"):
        """S1 has 3 episodes, S2 has 2. USER collects S1E1, S1E3 and S2E1, plus a
        second Media row for S1E1 (a TVDB-sourced duplicate); OTHER_USER
        collects S2E2."""
        db.add(Show(id=1, tmdb_id=tmdb_id, tvdb_id=tvdb_id, title="Counted", canonical_source=canonical,
                    status="Ended",
                    tmdb_data={"seasons": [{"season_number": 1, "episode_count": 3},
                                           {"season_number": 2, "episode_count": 2}]}))
        ids = {}
        next_id = 10
        for season, count in ((1, 3), (2, 2)):
            for ep in range(1, count + 1):
                db.add(Media(id=next_id, tmdb_id=1000 + next_id, media_type=MediaType.episode,
                             title=f"S{season}E{ep}", show_id=1, season_number=season,
                             episode_number=ep, release_date="2020-01-01"))
                ids[(season, ep)] = next_id
                next_id += 1
        db.add(Media(id=30, tvdb_id=777, media_type=MediaType.episode, title="S1E1 (TVDB)", show_id=1,
                     season_number=1, episode_number=1, release_date="2020-01-01"))
        when = datetime(2026, 1, 1)
        for user, media_id in ((USER, ids[(1, 1)]), (USER, 30), (USER, ids[(1, 3)]), (USER, ids[(2, 1)]),
                               (OTHER_USER, ids[(2, 2)])):
            db.add(Collection(user_id=user, media_id=media_id, added_at=when))
        await db.commit()

    @staticmethod
    def _counts(payload):
        return {int(sn): state["collected_count"] for sn, state in payload["season_states"].items()}


class GetShowCollectedCountTests(_DbCase):
    async def _detail(self, db, user=USER):
        with patch("routers.shows.get_user_tmdb_key", AsyncMock(return_value=None)), \
             patch("routers.shows.check_tmdb_key", lambda k: False):
            return await shows.get_show(TMDB_ID, db, SimpleNamespace(id=user))

    async def test_aired_order_counts_distinct_collected_episodes_per_season(self):
        async with self.Session() as db:
            await self._show(db)
            payload = await self._detail(db)
        # S1E1 is collected through two Media rows but is one episode.
        self.assertEqual(self._counts(payload), {1: 2, 2: 1})
        # The count is real, not re-derived from the rounded percentage (2 of 3 = 66%).
        self.assertEqual(payload["season_states"][1]["collection_pct"], 66)

    async def test_counts_are_per_account(self):
        async with self.Session() as db:
            await self._show(db)
            payload = await self._detail(db, user=OTHER_USER)
        self.assertEqual(self._counts(payload), {1: 0, 2: 1})

    async def test_season_without_collected_episodes_reports_zero(self):
        async with self.Session() as db:
            await self._show(db)
            payload = await self._detail(db, user=99)
        self.assertEqual(self._counts(payload), {1: 0, 2: 0})

    async def test_non_aired_order_counts_by_display_season(self):
        # Display season 1 = S1E1, S1E2; display season 2 = S1E3, S2E1, S2E2.
        layout = {(1, 1): (1, 1), (1, 2): (1, 2), (1, 3): (2, 1), (2, 1): (2, 2), (2, 2): (2, 3)}
        async with self.Session() as db:
            await self._show(db)
            db.add(UserShowEpisodeOrder(user_id=USER, series_tmdb_id=TMDB_ID, episode_order="tvdb:official"))
            for (cs, ce), (ds, de) in layout.items():
                db.add(ShowEpisodePosition(
                    series_tmdb_id=TMDB_ID, order_key="tvdb:official", display_season=ds, display_episode=de,
                    tmdb_episode_id=9000 + cs * 10 + ce, tmdb_season_number=cs, tmdb_episode_number=ce,
                ))
            await db.commit()
            payload = await self._detail(db)
        self.assertEqual(self._counts(payload), {1: 1, 2: 2})


class GetTvdbShowCollectedCountTests(_DbCase):
    async def _detail(self, db):
        show_data = {
            "title": "Counted", "overview": "o", "genres": [], "tmdb_id_cross": None, "imdb_id": None,
            "seasons": [{"season_number": 1, "episode_count": 3}, {"season_number": 2, "episode_count": 2}],
        }
        with patch.object(shows, "get_user_tvdb_key", AsyncMock(return_value="tvdb-key")), \
             patch.object(shows, "get_user_tmdb_key", AsyncMock(return_value=None)), \
             patch.object(shows, "get_user_metadata_language", AsyncMock(return_value="en")), \
             patch.object(shows.tvdb_client, "get_series", AsyncMock(return_value={})), \
             patch.object(shows.tvdb_client, "format_series", MagicMock(return_value=dict(show_data))), \
             patch.object(shows.tvdb_client, "format_cast", MagicMock(return_value=[])), \
             patch.object(shows.tvdb_client, "get_series_episodes", AsyncMock(return_value=[])), \
             patch.object(shows, "_enrich_tvdb_seasons",
                          AsyncMock(side_effect=lambda seasons, *a, **k: (seasons, {}))):
            return await shows.get_tvdb_show(TVDB_ID, db=db, current_user=SimpleNamespace(id=USER))

    async def test_tvdb_show_counts_collected_episodes_per_season(self):
        async with self.Session() as db:
            await self._show(db, tmdb_id=None, tvdb_id=TVDB_ID, canonical="tvdb")
            payload = await self._detail(db)
        self.assertEqual(self._counts(payload), {1: 2, 2: 1})


if __name__ == "__main__":
    unittest.main()
