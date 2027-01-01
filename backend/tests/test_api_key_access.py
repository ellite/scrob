"""Which credentials reach the collection writes and the data export (#180)."""
import os
import unittest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from fastapi import FastAPI
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from core.security import create_access_token
from db import get_db
from models.users import User
from routers import export, media

SECRET_FLAGS = ("api_keys", "media_connections", "scrobble_connections", "connections")
COLLECT_WRITES = (
    ("POST", "/media/collect"),
    ("POST", "/media/collect-season"),
    ("POST", "/media/collect-show"),
    ("DELETE", "/media/collect"),
    ("DELETE", "/media/collect/all"),
    ("DELETE", "/media/collect-season"),
    ("DELETE", "/media/collect-show"),
)


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class ApiKeyAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401 - registers every table on Base.metadata
        from models.base import Base

        engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        self.addAsyncCleanup(engine.dispose)

        async with Session() as db:
            db.add(User(id=1, email="a@test.local", username="a", api_key="key-a", password_hash="x"))
            await db.commit()

        app = FastAPI()
        app.include_router(media.router, prefix="/media")
        app.include_router(export.router, prefix="/export")

        async def _override_db():
            async with Session() as db:
                yield db

        app.dependency_overrides[get_db] = _override_db
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.session = {"Authorization": f"Bearer {create_access_token(1)}"}
        self.key = {"X-Api-Key": "key-a"}

    async def _export(self, headers=None, **params):
        return await self.client.get("/export/data", headers=headers, params=params)

    async def test_key_clears_the_collection(self):
        res = await self.client.delete("/media/collect/all", headers=self.key)
        self.assertEqual(res.status_code, 200, res.text)

    async def test_collection_writes_need_a_valid_credential(self):
        for method, path in COLLECT_WRITES:
            for headers in (None, {"X-Api-Key": "wrong"}):
                with self.subTest(method=method, path=path, headers=headers):
                    res = await self.client.request(method, path, headers=headers, json={})
                    self.assertEqual(res.status_code, 401, res.text)

    async def test_key_is_accepted_on_every_collection_write(self):
        for method, path in COLLECT_WRITES:
            with self.subTest(method=method, path=path):
                # No parameters, so anything past auth is a 422 (or the 200 of clear-all).
                res = await self.client.request(method, path, headers=self.key)
                self.assertIn(res.status_code, (200, 422), res.text)

    async def test_key_exports_data_by_header_or_query(self):
        for res in (await self._export(self.key), await self._export(api_key="key-a")):
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.headers["content-type"], "application/zip")

    async def test_key_cannot_export_secrets(self):
        for flag in SECRET_FLAGS:
            with self.subTest(flag=flag):
                self.assertEqual((await self._export(self.key, **{flag: True})).status_code, 403)

    async def test_session_can_export_secrets(self):
        res = await self._export(self.session, **dict.fromkeys(SECRET_FLAGS, True))
        self.assertEqual(res.status_code, 200, res.text)

    async def test_stale_token_falls_back_to_the_key(self):
        stale = {"Authorization": "Bearer junk", **self.key}
        self.assertEqual((await self._export(stale)).status_code, 200)
        self.assertEqual((await self._export(stale, api_keys=True)).status_code, 403)

    async def test_device_token_cannot_export(self):
        for scope in ("read", "write"):
            with self.subTest(scope=scope):
                token = create_access_token(1, extra_claims={"type": "device", "scope": scope, "jti": "1"})
                res = await self._export({"Authorization": f"Bearer {token}"})
                self.assertEqual(res.status_code, 403, res.text)


if __name__ == "__main__":
    unittest.main()
