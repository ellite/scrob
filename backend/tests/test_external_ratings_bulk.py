"""GET /external-ratings/bulk: third-party ratings of many titles for API clients."""
import asyncio
import os
import time
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core import external_ratings as store
from core.timeutil import utcnow
from models.base import Base
from models.external_rating import ExternalRating


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw): return "JSON"


IMDB = lambda v: {"imdb": {"value": v, "votes": 10, "url": None}}  # noqa: E731


def mdb_error(message):
    return store.mdblist_client.MDBListAPIError(message)


class _DbCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        store._paused_until = 0.0
        store._inflight.clear()
        store._bulk_failed_at.clear()
        self.addCleanup(store._bulk_failed_at.clear)
        store._bulk_gate_sem = None  # created afresh with BULK_CONCURRENCY as patched by a test
        self.engine = create_async_engine("sqlite+aiosqlite://")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

    async def rows(self, *rows):
        """rows: (tmdb_id, age, ratings[, media_type])"""
        async with self.Session() as db:
            for tmdb_id, age, ratings, *kind in rows:
                db.add(ExternalRating(media_type=kind[0] if kind else "movie", tmdb_id=tmdb_id,
                                      ratings=ratings, fetched_at=utcnow() - age))
            await db.commit()

    async def call(self, ids, api_key="key", media_type="movie"):
        async with self.Session() as db:
            self.db = db
            return await store.bulk_ratings(db, api_key, media_type, ids)


class BulkRatingsTests(_DbCase):
    async def test_no_ids_is_empty_without_fetch(self):
        fetch = AsyncMock()
        with patch.object(store, "_fetch_and_store", fetch):
            self.assertEqual(await self.call([]), {"titles": {}, "pending": [], "has_api_key": True})
        fetch.assert_not_called()

    async def test_rows_younger_than_seven_days_are_served_without_fetching(self):
        # Two days old is stale for a page view (24 h) but current for a bulk call.
        await self.rows((1, timedelta(hours=1), IMDB(7.0)), (2, timedelta(days=2), IMDB(6.0)), (3, timedelta(days=1), {}))
        fetch = AsyncMock()
        with patch.object(store, "_fetch_and_store", fetch):
            out = await self.call([3, 1, 2, 1])
        fetch.assert_not_called()
        self.assertEqual(out["pending"], [])
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 7.0)
        self.assertEqual(out["titles"]["2"]["ratings"]["imdb"]["value"], 6.0)
        self.assertEqual(out["titles"]["3"]["ratings"], {})  # MDBList knew nothing: cached as empty
        self.assertTrue(out["titles"]["1"]["fetched_at"].endswith("Z"))

    async def test_other_media_type_rows_do_not_count(self):
        await self.rows((1, timedelta(hours=1), IMDB(7.0), "show"))
        with patch.object(store, "_fetch_and_store", AsyncMock(return_value=IMDB(5.0))) as fetch:
            out = await self.call([1])
        fetch.assert_awaited_once_with("key", "movie", 1)
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 5.0)

    async def test_missing_and_week_old_titles_are_fetched(self):
        await self.rows((1, timedelta(days=8), IMDB(7.0)), (2, timedelta(hours=1), IMDB(6.0)))
        fresh = {1: IMDB(7.5), 3: IMDB(8.0)}
        with patch.object(store, "_fetch_and_store", AsyncMock(side_effect=lambda _k, _t, i: fresh[i])) as fetch:
            out = await self.call([1, 2, 3])
        self.assertEqual(sorted(c.args[2] for c in fetch.await_args_list), [1, 3])
        self.assertEqual(out["pending"], [])
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 7.5)
        self.assertEqual(out["titles"]["3"]["ratings"]["imdb"]["value"], 8.0)

    async def test_fetches_at_most_the_limit_missing_first_then_oldest(self):
        # Low ids are old rows, high ids are missing: plain id order would pick 1 and 2 first.
        await self.rows((1, timedelta(days=9), IMDB(1.0)), (2, timedelta(days=20), IMDB(1.0)))
        with patch.object(store, "BULK_FETCH_LIMIT", 3), \
             patch.object(store, "_fetch_and_store", AsyncMock(return_value=IMDB(9.0))) as fetch:
            out = await self.call([60, 1, 50, 2])
        self.assertEqual(sorted(c.args[2] for c in fetch.await_args_list), [2, 50, 60])
        self.assertEqual(out["pending"], [1])
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 1.0)  # old values meanwhile

    async def test_without_api_key_nothing_is_fetched_or_pending(self):
        await self.rows((1, timedelta(days=30), IMDB(7.0)))
        with patch.object(store, "_fetch_and_store", AsyncMock()) as fetch:
            out = await self.call([1, 2], api_key=None)
        fetch.assert_not_called()
        self.assertEqual(out["pending"], [])
        self.assertFalse(out["has_api_key"])
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 7.0)

    async def test_paused_after_daily_limit_fetches_nothing_and_reports_pending(self):
        store._paused_until = time.monotonic() + 60
        with patch.object(store, "_fetch_and_store", AsyncMock()) as fetch:
            out = await self.call([2, 1])
        fetch.assert_not_called()
        self.assertEqual(out, {"titles": {}, "pending": [1, 2], "has_api_key": True})
        self.assertEqual(store._bulk_failed_at, {})  # a pause is no failure of the title

    async def test_title_mdblist_does_not_know_is_answered_not_pending(self):
        with patch.object(store, "_fetch_and_store", AsyncMock(return_value={})):
            out = await self.call([1])
        self.assertEqual(out["pending"], [])
        self.assertEqual(out["titles"]["1"]["ratings"], {})

    async def test_failed_title_waits_an_hour_so_others_get_their_turn(self):
        calls = []

        async def only_2_works(_key, _type, tmdb_id):
            calls.append(tmdb_id)
            return IMDB(8.0) if tmdb_id == 2 else None
        with patch.object(store, "BULK_FETCH_LIMIT", 1), \
             patch.object(store, "_fetch_and_store", AsyncMock(side_effect=only_2_works)):
            first = await self.call([1, 2])
            second = await self.call([1, 2])
            third = await self.call([1])   # only the failed title left: nothing fetched
            self.assertEqual(calls, [1, 2])
            self.assertEqual([first["pending"], second["pending"], third["pending"]], [[1, 2], [1], [1]])
            # After BULK_RETRY_AFTER_SECONDS the title is tried again.
            with patch.object(store, "BULK_RETRY_AFTER_SECONDS", 0):
                await self.call([1])
        self.assertEqual(calls, [1, 2, 1])
        self.assertEqual(second["titles"]["2"]["ratings"]["imdb"]["value"], 8.0)

    async def test_failures_are_kept_per_media_type(self):
        with patch.object(store, "_fetch_and_store", AsyncMock(return_value=None)):
            await self.call([1], media_type="show")
        with patch.object(store, "_fetch_and_store", AsyncMock(return_value=IMDB(7.0))) as fetch:
            out = await self.call([1])
        fetch.assert_awaited_once_with("key", "movie", 1)
        self.assertEqual(out["pending"], [])

    async def test_database_transaction_is_released_while_waiting_for_mdblist(self):
        seen = []

        async def fetch(_key, _type, _id):
            seen.append(self.db.in_transaction())
            return IMDB(7.0)
        await self.rows((1, timedelta(days=8), IMDB(6.0)))
        with patch.object(store, "_fetch_and_store", AsyncMock(side_effect=fetch)):
            out = await self.call([1])
        self.assertEqual(seen, [False])
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 7.0)

    async def test_limit_hit_during_the_batch_stops_the_remaining_fetches(self):
        async def first_hits_limit(_key, _type, tmdb_id):
            store._paused_until = time.monotonic() + 60  # what _fetch_and_store does on a 429
            return None
        with patch.object(store, "BULK_CONCURRENCY", 1), \
             patch.object(store, "_fetch_and_store", AsyncMock(side_effect=first_hits_limit)) as fetch:
            out = await self.call([1, 2, 3])
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(out["pending"], [1, 2, 3])

    async def test_failed_fetch_keeps_old_values_and_stays_pending(self):
        await self.rows((1, timedelta(days=8), IMDB(7.0)))
        with patch.object(store, "_fetch_and_store", AsyncMock(return_value=None)):
            out = await self.call([1])
        self.assertEqual(out["pending"], [1])
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 7.0)

    async def test_fetch_raising_is_logged_and_pending(self):
        with patch.object(store, "_fetch_and_store", AsyncMock(side_effect=RuntimeError("db down"))), \
             self.assertLogs("core.external_ratings", "WARNING") as logs:
            out = await self.call([1])
        self.assertEqual(out, {"titles": {}, "pending": [1], "has_api_key": True})
        self.assertIn("RuntimeError", logs.output[0])

    async def test_slow_fetch_is_pending_and_finishes_in_the_background(self):
        done = asyncio.Event()

        async def slow(_key, _type, _id):
            await asyncio.sleep(0.3)
            done.set()
            return IMDB(9.0)
        with patch.object(store, "BULK_WAIT_SECONDS", 0.05), \
             patch.object(store, "_fetch_and_store", AsyncMock(side_effect=slow)):
            out = await self.call([1])
            self.assertEqual(out["pending"], [1])
            await asyncio.wait_for(done.wait(), 2)
            await asyncio.sleep(0)  # let the done callbacks run
        self.assertTrue(done.is_set())
        self.assertEqual(store._inflight, {})

    async def test_joins_a_fetch_already_running_for_the_title(self):
        running = asyncio.get_running_loop().create_future()
        running.set_result(IMDB(6.5))
        store._inflight[("movie", 1)] = running
        with patch.object(store, "_fetch_and_store", AsyncMock()) as fetch:
            out = await self.call([1])
        fetch.assert_not_called()
        self.assertEqual(out["titles"]["1"]["ratings"]["imdb"]["value"], 6.5)

    async def test_failure_after_the_request_returned_still_counts(self):
        # MDBList may take up to 60 s to fail, far beyond BULK_WAIT_SECONDS.
        async def late_failure(_key, _type, _id):
            await asyncio.sleep(0.05)
            return None
        with patch.object(store, "BULK_WAIT_SECONDS", 0.01), \
             patch.object(store, "_fetch_and_store", AsyncMock(side_effect=late_failure)) as fetch:
            first = await self.call([1])
            self.assertEqual(first["pending"], [1])
            await asyncio.sleep(0.2)  # the fetch fails in the background
            second = await self.call([1])
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(second["pending"], [1])

    async def test_rejected_key_does_not_block_the_title_for_everyone(self):
        rejected = mdb_error("MDBList GET /tmdb/movie/1 failed (401): invalid key")
        with patch.object(store.mdblist_client, "_request_json", AsyncMock(side_effect=rejected)) as req:
            first = await self.call([1], api_key="bad-key")
            second = await self.call([1], api_key="other-key")
        self.assertEqual(store._bulk_failed_at, {})
        self.assertEqual(req.await_count, 2)
        self.assertEqual([first["pending"], second["pending"]], [[1], [1]])

    async def test_mdblist_server_error_is_remembered(self):
        broken = mdb_error("MDBList GET /tmdb/movie/1 failed (502)")
        with patch.object(store.mdblist_client, "_request_json", AsyncMock(side_effect=broken)) as req:
            await self.call([1])
            await self.call([1])
        self.assertEqual(req.await_count, 1)
        self.assertIn(("movie", 1), store._bulk_failed_at)

    async def test_concurrency_limit_holds_across_requests(self):
        # While MDBList hangs, repeated calls must not open more and more requests.
        release = asyncio.Event()
        active = peak = 0

        async def hang(_key, _type, _id):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await release.wait()
            active -= 1
            return IMDB(7.0)
        with patch.object(store, "BULK_CONCURRENCY", 2), patch.object(store, "BULK_WAIT_SECONDS", 0.01), \
             patch.object(store, "_fetch_and_store", AsyncMock(side_effect=hang)):
            await self.call([1, 2, 3])
            await self.call([4, 5, 6])
            await asyncio.sleep(0.05)
            self.assertEqual(peak, 2)
            release.set()
            await asyncio.wait_for(asyncio.gather(*store._inflight.values()), 2)
        self.assertEqual(peak, 2)

    async def test_page_view_joins_a_running_bulk_fetch(self):
        release = asyncio.Event()

        async def slow(_key, _type, _id):
            await release.wait()
            return IMDB(7.7)
        with patch.object(store, "BULK_WAIT_SECONDS", 0.01), \
             patch.object(store, "_fetch_and_store", AsyncMock(side_effect=slow)) as fetch:
            out = await self.call([1])
            self.assertEqual(out["pending"], [1])
            async with self.Session() as db:
                page_view = asyncio.ensure_future(store.get_ratings(db, "key", "movie", 1))
                await asyncio.sleep(0.05)  # the page view is now waiting on the running fetch
                release.set()
                page = await page_view
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(page["imdb"]["value"], 7.7)

    async def test_stored_links_are_revalidated(self):
        await self.rows((1, timedelta(hours=1), {"imdb": {"value": 7.0, "votes": 1, "url": "https://evil.example/x"},
                                                  "unknown": {"value": 1}}))
        out = await self.call([1])
        self.assertEqual(out["titles"]["1"]["ratings"], {"imdb": {"value": 7.0, "votes": 1, "url": None}})


class BulkEndpointTests(_DbCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        import httpx
        from fastapi import FastAPI
        from db import get_db
        from models.users import User
        from routers import external_ratings

        async with self.Session() as db:
            db.add(User(id=1, email="a@b.c", username="alice", api_key="k-alice"))
            await db.commit()
        app = FastAPI()
        app.include_router(external_ratings.router, prefix="/external-ratings")

        async def db():
            async with self.Session() as session:
                yield session
        app.dependency_overrides[get_db] = db
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        self.addAsyncCleanup(self.client.aclose)

    async def _device_token(self):
        from core.security import create_access_token
        from dependencies import DEVICE_TOKEN_TYPE
        from models.oauth_device import OAuthDeviceGrant
        async with self.Session() as db:
            grant = OAuthDeviceGrant(device_code_hash="h", user_code="U", client_name="Some app", scope="write",
                                     status="approved", user_id=1, expires_at=utcnow() + timedelta(minutes=15))
            db.add(grant)
            await db.commit()
            await db.refresh(grant)
        return create_access_token(subject=1, expires_delta=timedelta(hours=1),
                                   extra_claims={"type": DEVICE_TOKEN_TYPE, "scope": "write", "jti": str(grant.id)})

    async def test_device_token_gets_ratings(self):
        await self.rows((550, timedelta(hours=1), IMDB(8.8)))
        token = await self._device_token()
        with patch.object(store, "resolve_api_key", AsyncMock(return_value=None)):
            r = await self.client.get("/external-ratings/bulk", params=[("type", "movie"), ("tmdb_id", 550)],
                                      headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["titles"]["550"]["ratings"]["imdb"]["value"], 8.8)

    async def test_api_key_works_and_show_type_is_accepted(self):
        await self.rows((1396, timedelta(hours=1), IMDB(9.5), "show"))
        with patch.object(store, "resolve_api_key", AsyncMock(return_value=None)):
            r = await self.client.get("/external-ratings/bulk", params=[("type", "show"), ("tmdb_id", 1396)],
                                      headers={"X-Api-Key": "k-alice"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["titles"]["1396"]["ratings"]["imdb"]["value"], 9.5)

    async def test_rejects_bad_type_too_many_ids_and_missing_credentials(self):
        key = {"X-Api-Key": "k-alice"}
        bad_type = await self.client.get("/external-ratings/bulk", params=[("type", "person"), ("tmdb_id", 1)], headers=key)
        too_many = await self.client.get("/external-ratings/bulk",
                                         params=[("type", "movie")] + [("tmdb_id", i) for i in range(201)], headers=key)
        anonymous = await self.client.get("/external-ratings/bulk", params=[("type", "movie"), ("tmdb_id", 1)])
        self.assertEqual([bad_type.status_code, too_many.status_code, anonymous.status_code], [400, 422, 401])

    async def test_rejects_ids_outside_the_tmdb_range(self):
        key = {"X-Api-Key": "k-alice"}
        codes = [(await self.client.get("/external-ratings/bulk", params=[("type", "movie"), ("tmdb_id", bad)],
                                        headers=key)).status_code for bad in (0, -5, 2**31)]
        self.assertEqual(codes, [422, 422, 422])

    async def test_single_title_route_still_needs_a_session(self):
        # The bulk route opens API-key access only for itself.
        r = await self.client.get("/external-ratings/movie/550", headers={"X-Api-Key": "k-alice"})
        self.assertEqual(r.status_code, 401)


class WiringTests(unittest.TestCase):
    def test_main_app_serves_the_bulk_route(self):
        import main
        paths = {getattr(r, "path", None) for r in main.app.routes}
        self.assertIn("/external-ratings/bulk", paths)


if __name__ == "__main__":
    unittest.main()
