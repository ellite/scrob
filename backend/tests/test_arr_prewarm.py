"""Radarr/Sonarr library caches are filled once at backend start (core/arr_prewarm.py).

Why: after a container restart the library caches are empty, so the first search waited for the
whole Sonarr library download. Each test pins one branch.
"""
import asyncio
import inspect
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import Boolean
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from core import arr_prewarm, radarr, sonarr
from models.base import Base
from models.global_settings import GlobalSettings
from models.users import UserSettings


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


SECRET = "synthetic-secret-1"
SONARR = dict(sonarr_url="http://sonarr.invalid", sonarr_token=SECRET,
              sonarr_root_folder="/tv", sonarr_quality_profile=1)
RADARR = dict(radarr_url="http://radarr.invalid", radarr_token=SECRET,
              radarr_root_folder="/movies", radarr_quality_profile=1)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class FakeArr:
    """Stands in for httpx.AsyncClient; records every request, fails for chosen hosts."""

    def __init__(self, failing=()):
        self.calls = []
        self.failing = set(failing)
        self.fail_once = set()  # hosts that fail only their first request
        self.active = 0
        self.max_active = 0
        self.gate = None  # asyncio.Event to hold downloads open

    def client(self, *args, **kwargs):
        fake = self

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, headers=None):
                fake.calls.append(url)
                fake.active += 1
                fake.max_active = max(fake.max_active, fake.active)
                try:
                    if fake.gate is not None:
                        await fake.gate.wait()
                    else:
                        await asyncio.sleep(0)
                    if any(host in url for host in fake.failing):
                        raise ConnectionError("unreachable")
                    once = [host for host in fake.fail_once if host in url]
                    if once:
                        fake.fail_once.difference_update(once)
                        raise ConnectionError("still booting")
                    if url.endswith("/api/v3/series"):
                        return FakeResponse([{"tmdbId": 11, "tvdbId": 21, "monitored": True}])
                    return FakeResponse([{"tmdbId": 31, "monitored": True}])
                finally:
                    fake.active -= 1

        return Client()


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        for cache in (sonarr._library, radarr._library):
            cache.clear()
            self.addCleanup(cache.clear)
        self.arr = FakeArr()
        patcher = patch("httpx.AsyncClient", self.arr.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def add_user(self, user_id, **arr):
        async with self.Session() as db:
            db.add(UserSettings(user_id=user_id, next_up_hidden_shows=[], dropped_shows=[],
                                dropped_movies=[], **arr))
            await db.commit()

    async def add_global(self, **arr):
        async with self.Session() as db:
            gs = GlobalSettings(id=1, **arr)
            # Boolean server defaults read back as True on SQLite - set them explicitly.
            for column in GlobalSettings.__table__.columns:
                if isinstance(column.type, Boolean) and getattr(gs, column.name) is None:
                    setattr(gs, column.name, False)
            db.add(gs)
            await db.commit()


class PrewarmTests(_Base):
    async def test_prewarm_fills_the_cache_later_reads_make_no_request(self):
        await self.add_user(1, **SONARR, **RADARR)
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session), 2)
        self.assertEqual(sorted(self.arr.calls), [
            "http://radarr.invalid/api/v3/movie", "http://sonarr.invalid/api/v3/series"])
        self.arr.calls.clear()
        # The same call enrich_with_state makes now comes from the cache.
        self.assertEqual(await sonarr.get_all_series_ids("http://sonarr.invalid", SECRET), ({11}, {21}))
        self.assertEqual(await radarr.get_all_movie_tmdb_ids("http://radarr.invalid", SECRET), {31})
        self.assertEqual(self.arr.calls, [])

    async def test_global_config_is_prewarmed(self):
        await self.add_global(**SONARR)
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session), 1)
        self.assertEqual(self.arr.calls, ["http://sonarr.invalid/api/v3/series"])

    async def test_identical_servers_are_downloaded_once(self):
        # Same server for two users (one with a trailing slash) and the global config.
        await self.add_user(1, **SONARR)
        await self.add_user(2, **{**SONARR, "sonarr_url": "http://sonarr.invalid/"})
        await self.add_global(**SONARR)
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session), 1)
        self.assertEqual(len(self.arr.calls), 1)

    async def test_different_api_key_is_a_different_server(self):
        await self.add_user(1, **SONARR)
        await self.add_user(2, **{**SONARR, "sonarr_token": "synthetic-secret-2"})
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session), 2)

    async def test_one_unreachable_server_does_not_stop_the_others(self):
        self.arr.failing = {"sonarr.invalid"}
        await self.add_user(1, **SONARR, **RADARR)
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session, retry_delay=0), 1)
        self.assertIn("http://radarr.invalid/api/v3/movie", self.arr.calls)

    async def test_failed_prewarm_leaves_no_failure_marker(self):
        # Sonarr still booting: without dropping the marker every request for the next
        # 60 s would skip the download and show no badge.
        self.arr.failing = {"sonarr.invalid"}
        await self.add_user(1, **SONARR)
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session, retry_delay=0), 0)
        self.arr.failing = set()
        self.arr.calls.clear()
        self.assertEqual(await sonarr.get_all_series_ids("http://sonarr.invalid", SECRET), ({11}, {21}))
        self.assertEqual(self.arr.calls, ["http://sonarr.invalid/api/v3/series"])

    async def test_failed_radarr_prewarm_leaves_no_failure_marker(self):
        self.arr.failing = {"radarr.invalid"}
        await self.add_user(1, **RADARR)
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session, retry_delay=0), 0)
        self.arr.failing = set()
        self.arr.calls.clear()
        self.assertEqual(await radarr.get_all_movie_tmdb_ids("http://radarr.invalid", SECRET), {31})
        self.assertEqual(self.arr.calls, ["http://radarr.invalid/api/v3/movie"])

    async def test_request_path_failure_is_still_cached(self):
        # Unchanged behaviour outside the prewarm: a down server is not hit by every list.
        self.arr.failing = {"sonarr.invalid"}
        self.assertIsNone(await sonarr.get_all_series_ids("http://sonarr.invalid", SECRET))
        self.assertIsNone(await sonarr.get_all_series_ids("http://sonarr.invalid", SECRET))
        self.assertEqual(len(self.arr.calls), 1)

    async def test_cached_snapshot_survives_forget_failure(self):
        sonarr._library.store["http://sonarr.invalid|" + SECRET] = (0.0, ({1}, {2}, set(), set()))
        sonarr.forget_failed_library("http://sonarr.invalid/", SECRET)
        self.assertIn("http://sonarr.invalid|" + SECRET, sonarr._library.store)

    async def test_failed_server_is_retried_once(self):
        self.arr.fail_once = {"sonarr.invalid"}  # e.g. Sonarr up a few seconds after scrob
        await self.add_user(1, **SONARR, **RADARR)
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session, retry_delay=0), 2)
        self.assertEqual(self.arr.calls.count("http://sonarr.invalid/api/v3/series"), 2)
        self.assertEqual(self.arr.calls.count("http://radarr.invalid/api/v3/movie"), 1)
        self.assertTrue(any("retry: 1 of 1 server(s) prewarmed" in line for line in logs.output), logs.output)

    async def test_retry_happens_only_once(self):
        self.arr.failing = {"sonarr.invalid"}
        await self.add_user(1, **SONARR)
        await arr_prewarm.prewarm_arr_libraries(self.Session, retry_delay=0)
        self.assertEqual(self.arr.calls.count("http://sonarr.invalid/api/v3/series"), 2)

    async def test_raising_client_is_logged_without_secret_and_others_continue(self):
        await self.add_user(1, **SONARR, **RADARR)
        boom = AsyncMock(side_effect=RuntimeError(f"bad {SECRET}"))
        with patch.object(sonarr, "get_all_series_ids", boom), \
                self.assertLogs("uvicorn.error", level="WARNING") as logs:
            self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session, retry_delay=0), 1)
        self.assertIn("http://radarr.invalid/api/v3/movie", self.arr.calls)
        self.assertTrue(any("Sonarr" in line and "RuntimeError" in line for line in logs.output))
        self.assertFalse(any(SECRET in line for line in logs.output))

    async def test_incomplete_or_missing_config_fetches_nothing(self):
        # A URL and key alone are not enough for enrich_with_state (no root folder/profile).
        await self.add_user(1, sonarr_url="http://sonarr.invalid", sonarr_token=SECRET)
        await self.add_global()
        self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session), 0)
        self.assertEqual(self.arr.calls, [])

    async def test_empty_database_fetches_nothing(self):
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            self.assertEqual(await arr_prewarm.prewarm_arr_libraries(self.Session), 0)
        self.assertEqual(self.arr.calls, [])
        self.assertTrue(any("no Sonarr/Radarr server configured" in line for line in logs.output))

    async def test_unreadable_settings_do_not_raise(self):
        def broken():
            raise OSError("database down")

        with self.assertLogs("uvicorn.error", level="WARNING"):
            self.assertEqual(await arr_prewarm.prewarm_arr_libraries(broken), 0)
        self.assertEqual(self.arr.calls, [])

    async def test_concurrency_is_bounded(self):
        for uid in range(1, 7):
            await self.add_user(uid, **{**SONARR, "sonarr_token": f"synthetic-{uid}"})
        self.arr.gate = asyncio.Event()
        task = asyncio.ensure_future(arr_prewarm.prewarm_arr_libraries(self.Session, concurrency=2))

        # The settings load runs through aiosqlite's thread: wait for the downloads to
        # start instead of counting event loop turns (flaky under full-suite load).
        async def downloads_started():
            while self.arr.active < 2:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(downloads_started(), timeout=10)
        for _ in range(20):  # give a third download the chance to (wrongly) start
            await asyncio.sleep(0)
        self.assertEqual(self.arr.max_active, 2)
        self.arr.gate.set()
        self.assertEqual(await task, 6)
        self.assertEqual(self.arr.max_active, 2)

    async def test_info_line_with_count_and_duration(self):
        await self.add_user(1, **SONARR)
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            await arr_prewarm.prewarm_arr_libraries(self.Session)
        self.assertTrue(any(
            line.startswith("INFO:") and "1 of 1 server(s) prewarmed in" in line for line in logs.output
        ), logs.output)
        self.assertFalse(any(SECRET in line for line in logs.output))


class StartupTests(_Base):
    async def test_start_returns_a_running_task_without_waiting(self):
        await self.add_user(1, **SONARR)
        self.arr.gate = asyncio.Event()
        task = arr_prewarm.start_arr_prewarm(self.Session)
        self.assertIsInstance(task, asyncio.Task)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertFalse(task.done())  # download still held open
        self.arr.gate.set()
        self.assertEqual(await task, 1)

    async def test_lifespan_schedules_the_prewarm_and_does_not_wait_for_it(self):
        import main

        started = []
        never = asyncio.Event()

        def fake_start(session_factory):
            task = asyncio.ensure_future(never.wait())
            started.append((session_factory, task))
            return task

        # Every module-level coroutine function lifespan names (its background loops),
        # found rather than listed, so a new upstream task cannot run for real here.
        names = main.lifespan.__wrapped__.__code__.co_names
        background = [
            name for name in names
            if name.startswith("_") and inspect.iscoroutinefunction(getattr(main, name, None))
        ]
        self.assertIn("_auto_sync_scheduler", background)
        patches = [patch.object(main, name, AsyncMock()) for name in background] + [
            patch.object(main, "engine", self.engine),
            patch.object(main, "prune_old_sync_jobs", AsyncMock()),
            patch.object(main.tmdb, "init_client"),
            patch.object(main.tmdb, "close_client", AsyncMock()),
            patch.object(main.tvdb, "init_client"),
            patch.object(main.tvdb, "close_client", AsyncMock()),
            patch("core.setup_token.announce_setup_token"),
            patch.object(main, "start_arr_prewarm", fake_start),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        async with main.lifespan(main.app):
            self.assertEqual(len(started), 1)
            session_factory, task = started[0]
            self.assertTrue(callable(session_factory))
            self.assertFalse(task.done())  # startup finished while the prewarm still runs
        self.assertTrue(task.cancelled())  # shutdown stops it


if __name__ == "__main__":
    unittest.main()
