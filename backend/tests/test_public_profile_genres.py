"""GET /profile/{id} with a profile row whose genre lists are NULL.

A profile row created by saving a single setting (e.g. PATCH /profile/me with
only the metadata language, or an avatar upload) has movie_genres/show_genres
NULL. The endpoint passed that None into the list[str] response fields, so the
whole profile - and the stats page, which loads it first - answered 500.
"""
import os
import unittest
import warnings

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import schemas
from models.base import Base
from models.profile import UserProfileData
from models.users import User
from routers.profile.public_profile import get_public_profile


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class PublicProfileGenreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # The profile query uses DISTINCT ON, which Postgres runs and SQLite ignores
        warnings.filterwarnings("ignore", message="DISTINCT ON is currently supported only by the PostgreSQL dialect")
        self.engine = create_async_engine("sqlite+aiosqlite://")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

    async def _profile(self, **profile_fields):
        async with self.Session() as db:
            db.add(User(id=2, username="viewer", email="v@example.invalid", password_hash="x", api_key="k"))
            db.add(UserProfileData(user_id=2, **profile_fields))
            await db.commit()
            user = await db.get(User, 2)
            out = await get_public_profile(user_id=2, db=db, current_user=user)
        return schemas.PublicProfileResponse.model_validate(out)

    async def test_profile_row_without_genres_is_valid(self):
        got = await self._profile(metadata_language="de")
        self.assertEqual((got.movie_genres, got.show_genres), ([], []))

    async def test_stored_genres_are_returned(self):
        got = await self._profile(movie_genres=["Drama"], show_genres=["Comedy"])
        self.assertEqual((got.movie_genres, got.show_genres), (["Drama"], ["Comedy"]))


if __name__ == "__main__":
    unittest.main()
