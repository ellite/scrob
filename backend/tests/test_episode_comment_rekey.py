"""Merging two episode rows moves that episode's comments, which are keyed by
the show's id and never the episode's."""
import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from core.episode_order import rekey_episode_comments
from models.base import Base
from models.comments import Comment
from models.show import Show
from models.users import User


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class RekeyEpisodeCommentsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401 - registers every table on Base.metadata

        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.addAsyncCleanup(engine.dispose)
        self.db = async_sessionmaker(engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.db.close)
        self.db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
        self.db.add(Show(id=1, tmdb_id=100, title="Show"))
        self.db.add(Show(id=2, tvdb_id=200, title="TVDB-only show"))
        # A show whose own id is what an episode of show 1 might use.
        self.db.add(Show(id=3, tmdb_id=555, title="Unrelated"))
        await self.db.commit()

    async def _add(self, content, media_type, *, tmdb_id=None, tvdb_id=None, season=1, episode=2):
        self.db.add(Comment(
            user_id=1, content=content, media_type=media_type, tmdb_id=tmdb_id, tvdb_id=tvdb_id,
            season_number=season, episode_number=episode,
        ))
        await self.db.commit()

    async def _keys(self):
        rows = await self.db.execute(select(
            Comment.content, Comment.tmdb_id, Comment.tvdb_id, Comment.season_number, Comment.episode_number,
        ))
        return {r[0]: tuple(r[1:]) for r in rows}

    async def test_moves_both_kinds_of_episode_comment_and_nothing_else(self):
        await self._add("web", "series", tmdb_id=100)
        await self._add("imported", "episode", tmdb_id=100)
        await self._add("season", "series", tmdb_id=100, episode=None)
        await self._add("other show", "series", tmdb_id=555)

        await rekey_episode_comments(self.db, (1, 1, 2), (1, 1, 4))

        self.assertEqual(await self._keys(), {
            "web": (100, None, 1, 4),
            "imported": (100, None, 1, 4),
            "season": (100, None, 1, None),
            "other show": (555, None, 1, 2),
        })

    async def test_follows_the_episode_to_another_show(self):
        await self._add("tvdb", "series", tvdb_id=200)
        await rekey_episode_comments(self.db, (2, 1, 2), (1, 3, 7))
        self.assertEqual(await self._keys(), {"tvdb": (100, None, 3, 7)})

    async def test_unknown_position_moves_nothing(self):
        await self._add("web", "series", tmdb_id=100)
        await rekey_episode_comments(self.db, (None, 1, 2), (1, 1, 4))
        self.assertEqual(await self._keys(), {"web": (100, None, 1, 2)})


if __name__ == "__main__":
    unittest.main()
