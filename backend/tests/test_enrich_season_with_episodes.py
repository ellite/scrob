"""Season list items next to episode items in one enrich_with_state call. The
episode block used to reuse the show block's non_rewatching_tmdb_ids for
episode TMDB ids, so the later season/show count query filtered ShowModel.tmdb_id by
episode ids: season items in mixed lists came out with watch_pct 0 and watched /
watch_started False, while the show level (computed earlier) stayed correct."""
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from models.base import Base, MediaType
from models.events import WatchEvent
from models.media import Media
from models.show import Show as ShowModel
from models.users import User
from routers import media


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


UID = 1
SHOW_A, SHOW_B = 100, 200
SEASONS = [
    {"season_number": 1, "episode_count": 3},
    {"season_number": 2, "episode_count": 3},
]


def ep_tmdb(show, sn, en):
    return show * 100 + sn * 10 + en


class SeasonItemsWithEpisodeItemsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        key = patch.object(media, "get_user_tmdb_key", AsyncMock(return_value=None))
        key.start()
        self.addCleanup(key.stop)

        # Show A: S1 2 of 3 watched, S2 complete. Show B: S1E1 watched.
        shows = [
            (SHOW_A, [(1, 1), (1, 2), (2, 1), (2, 2), (2, 3)]),
            (SHOW_B, [(1, 1)]),
        ]
        async with self.Session() as db:
            db.add(User(id=UID, username="u", email="u@example.com", api_key="key-u"))
            for tmdb_id, watched in shows:
                show = ShowModel(tmdb_id=tmdb_id, title=f"s{tmdb_id}", status="Ended",
                                 tmdb_data={"seasons": SEASONS})
                db.add(show)
                await db.flush()
                for sn, en in watched:
                    ep = Media(tmdb_id=ep_tmdb(tmdb_id, sn, en), media_type=MediaType.episode,
                               title="e", show_id=show.id, season_number=sn, episode_number=en, adult=False)
                    db.add(ep)
                    await db.flush()
                    db.add(WatchEvent(user_id=UID, media_id=ep.id, completed=True))
            await db.commit()

    async def enrich(self, items):
        async with self.Session() as db:
            await media.enrich_with_state(db, UID, items)
        return items

    def assert_seasons_of_a(self, s1, s2):
        self.assertEqual(s1["watch_pct"], 66)
        self.assertFalse(s1["watched"])
        self.assertTrue(s1["watch_started"])
        self.assertEqual(s2["watch_pct"], 100)
        self.assertTrue(s2["watched"])

    async def test_seasons_alone_baseline(self):
        s1, s2 = await self.enrich([
            {"tmdb_id": SHOW_A, "type": "series", "season_number": 1},
            {"tmdb_id": SHOW_A, "type": "series", "season_number": 2},
        ])
        self.assert_seasons_of_a(s1, s2)

    async def test_seasons_next_to_episode_of_other_show(self):
        s1, s2, ep = await self.enrich([
            {"tmdb_id": SHOW_A, "type": "series", "season_number": 1},
            {"tmdb_id": SHOW_A, "type": "series", "season_number": 2},
            {"tmdb_id": ep_tmdb(SHOW_B, 1, 1), "type": "episode"},
        ])
        self.assert_seasons_of_a(s1, s2)
        self.assertTrue(ep["watched"])

    async def test_seasons_next_to_episode_of_same_show_and_whole_show(self):
        s1, s2, ep, show = await self.enrich([
            {"tmdb_id": SHOW_A, "type": "series", "season_number": 1},
            {"tmdb_id": SHOW_A, "type": "series", "season_number": 2},
            {"tmdb_id": ep_tmdb(SHOW_A, 1, 1), "type": "episode"},
            {"tmdb_id": SHOW_A, "type": "series"},
        ])
        self.assert_seasons_of_a(s1, s2)
        self.assertTrue(ep["watched"])
        self.assertEqual(show["watch_pct"], 83)  # 5 of 6


if __name__ == "__main__":
    unittest.main()
