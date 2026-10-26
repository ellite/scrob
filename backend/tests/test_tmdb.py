import asyncio
import os
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import tmdb
from core.timeutil import utcnow


_REAL_ASYNC_CLIENT = httpx.AsyncClient


class GetShowCacheBypassTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for: "Refresh Metadata" calling tmdb.get_show/get_season/
    get_movie/get_episode with no cache_ttl override meant a user-initiated
    refresh could silently return whatever response was already sitting in
    the shared 30-minute cache (e.g. from just browsing the same title
    moments earlier), making the button appear to work while doing nothing."""

    def setUp(self) -> None:
        tmdb._cache._store.clear()

    def _counting_handler(self, request_count: list[int]):
        def handler(request: httpx.Request) -> httpx.Response:
            request_count.append(1)
            return httpx.Response(200, json={"name": "Show", "id": 1})
        return handler

    async def test_default_cache_ttl_serves_second_call_from_cache(self) -> None:
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.get_show(1399, api_key="key")
            await tmdb.get_show(1399, api_key="key")

        self.assertEqual(len(requests), 1)

    async def test_cache_ttl_none_always_hits_the_network(self) -> None:
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.get_show(1399, api_key="key")  # populates the cache
            await tmdb.get_show(1399, api_key="key", cache_ttl=None)  # must not read it
            await tmdb.get_show(1399, api_key="key", cache_ttl=None)  # must not populate it either

        self.assertEqual(len(requests), 3)

    async def test_get_season_and_get_movie_and_get_episode_accept_cache_ttl(self) -> None:
        # Confirms all three TMDB wrappers used by the refresh paths accept
        # cache_ttl and actually reach the network on every call when None,
        # not just get_show.
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.get_season(1399, 1, api_key="key", cache_ttl=None)
            await tmdb.get_season(1399, 1, api_key="key", cache_ttl=None)
            await tmdb.get_movie(550, api_key="key", cache_ttl=None)
            await tmdb.get_movie(550, api_key="key", cache_ttl=None)
            await tmdb.get_episode(1399, 1, 1, api_key="key", cache_ttl=None)
            await tmdb.get_episode(1399, 1, 1, api_key="key", cache_ttl=None)

        self.assertEqual(len(requests), 6)


class CircuitBreakerTests(unittest.IsolatedAsyncioTestCase):
    """After a run of connection failures, _get should short-circuit instead of
    making every subsequent caller re-discover that TMDB is down (one slow
    failure per page load instead of dozens)."""

    def setUp(self) -> None:
        tmdb._cache._store.clear()
        tmdb._breaker_fail_count = 0
        tmdb._breaker_open_until = 0.0

    tearDown = setUp

    def _transport(self, *, fail: bool, count: list[int]):
        def handler(request: httpx.Request) -> httpx.Response:
            count.append(1)
            if fail:
                raise httpx.ConnectError("boom", request=request)
            return httpx.Response(200, json={"id": 1})
        return httpx.MockTransport(handler)

    async def _run(self, transport, coro_factory):
        with patch.object(tmdb.httpx, "AsyncClient",
                          side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw)), \
             patch.object(tmdb.asyncio, "sleep", new_callable=AsyncMock):
            return await coro_factory()

    async def test_opens_after_threshold_then_short_circuits(self) -> None:
        calls: list[int] = []
        transport = self._transport(fail=True, count=calls)
        for _ in range(tmdb._BREAKER_THRESHOLD):
            with self.assertRaises(httpx.ConnectError):
                await self._run(transport, lambda: tmdb.get_show(1, api_key="k", cache_ttl=None))
        calls_before = len(calls)

        # Breaker is now open: no HTTP attempt, distinct exception type.
        with self.assertRaises(tmdb.TMDBUnavailable):
            await self._run(transport, lambda: tmdb.get_show(2, api_key="k", cache_ttl=None))
        self.assertEqual(len(calls), calls_before)

    async def test_success_resets_the_breaker(self) -> None:
        tmdb._breaker_fail_count = tmdb._BREAKER_THRESHOLD - 1
        ok: list[int] = []
        await self._run(self._transport(fail=False, count=ok), lambda: tmdb.get_show(1, api_key="k", cache_ttl=None))
        self.assertEqual(tmdb._breaker_fail_count, 0)

    async def test_429_does_not_trip_the_breaker(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={})
        transport = httpx.MockTransport(handler)
        with self.assertRaises(httpx.HTTPStatusError):
            await self._run(transport, lambda: tmdb.get_show(1, api_key="k", cache_ttl=None))
        self.assertEqual(tmdb._breaker_fail_count, 0)
        self.assertFalse(tmdb._breaker_blocked())


class StaleConnectionRetryTests(unittest.IsolatedAsyncioTestCase):
    """A reused keep-alive connection can be reset under us; that must be
    retried on a fresh connection, not surface as an error."""

    def setUp(self) -> None:
        tmdb._cache._store.clear()
        tmdb._breaker_fail_count = 0
        tmdb._breaker_open_until = 0.0

    tearDown = setUp

    async def test_a_reset_connection_is_retried_and_then_succeeds(self) -> None:
        calls: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            if len(calls) == 1:
                raise httpx.ReadError("connection reset by peer", request=request)
            return httpx.Response(200, json={"id": 1})

        transport = httpx.MockTransport(handler)
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ), patch.object(tmdb.asyncio, "sleep", new_callable=AsyncMock):
            result = await tmdb.get_show(1, api_key="k", cache_ttl=None)

        self.assertEqual(result, {"id": 1})
        self.assertEqual(len(calls), 2)


class SharedClientTests(unittest.IsolatedAsyncioTestCase):
    """Inside the app lifespan every call reuses one pooled client (and its
    keep-alive connections); after shutdown _get falls back to a client per call."""

    async def asyncTearDown(self) -> None:
        await tmdb.close_client()

    async def test_calls_share_the_lifespan_client_then_fall_back_after_close(self) -> None:
        requests: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(1)
            return httpx.Response(200, json={"id": 1})

        transport = httpx.MockTransport(handler)
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ) as client_cls:
            tmdb.init_client()
            await tmdb.get_show(1, api_key="k", cache_ttl=None)
            await tmdb.get_show(2, api_key="k", cache_ttl=None)
            self.assertEqual(client_cls.call_count, 1)

            await tmdb.close_client()
            await tmdb.get_show(3, api_key="k", cache_ttl=None)
            self.assertEqual(client_cls.call_count, 2)

        self.assertEqual(len(requests), 3)

    async def test_lifespan_client_negotiates_http2(self) -> None:
        # Built for real (no mock) so a missing h2 package fails here instead
        # of at app startup.
        tmdb.init_client()
        self.assertTrue(tmdb._client._transport._pool._http2)


class StaleWhileRevalidateTests(unittest.IsolatedAsyncioTestCase):
    """An expired entry is served at once and refreshed in the background, one
    fetch per key is shared by concurrent callers, and a failed refresh keeps
    serving the old entry instead of turning a TMDB hiccup into an error."""

    URL = f"{tmdb.TMDB_BASE}/movie/1"

    def setUp(self) -> None:
        tmdb._cache._store.clear()
        tmdb._inflight.clear()
        self.requests: list[int] = []
        self.fail = False
        self.gate: asyncio.Event | None = None

        async def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(1)
            if self.gate is not None:
                await self.gate.wait()
            if self.fail:
                return httpx.Response(500, json={})
            return httpx.Response(200, json={"v": len(self.requests)})

        transport = httpx.MockTransport(handler)
        patcher = patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await asyncio.gather(*tmdb._inflight.values(), return_exceptions=True)

    def _age(self, seconds: float) -> None:
        for key, (expires_at, value) in tmdb._cache._store.items():
            tmdb._cache._store[key] = (expires_at - seconds, value)

    async def test_stale_entry_is_served_at_once_and_refreshed_once(self) -> None:
        await tmdb._get(self.URL)
        self._age(tmdb.DEFAULT_CACHE_TTL + 1)

        results = await asyncio.gather(*(tmdb._get(self.URL) for _ in range(10)))
        self.assertEqual(results, [{"v": 1}] * 10)

        await asyncio.gather(*tmdb._inflight.values())
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(await tmdb._get(self.URL), {"v": 2})

    async def test_concurrent_misses_share_one_fetch(self) -> None:
        results = await asyncio.gather(*(tmdb._get(self.URL) for _ in range(10)))

        self.assertEqual(results, [{"v": 1}] * 10)
        self.assertEqual(len(self.requests), 1)

    async def test_a_failed_fetch_reaches_every_waiter(self) -> None:
        self.fail = True
        results = await asyncio.gather(*(tmdb._get(self.URL) for _ in range(3)), return_exceptions=True)

        self.assertTrue(all(isinstance(r, httpx.HTTPStatusError) for r in results))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(tmdb._inflight, {})

    async def test_a_cancelled_caller_does_not_cancel_the_shared_fetch(self) -> None:
        self.gate = asyncio.Event()
        first = asyncio.create_task(tmdb._get(self.URL))
        second = asyncio.create_task(tmdb._get(self.URL))
        while not self.requests:
            await asyncio.sleep(0)

        first.cancel()
        self.gate.set()

        self.assertEqual(await second, {"v": 1})
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(await tmdb._get(self.URL), {"v": 1})
        self.assertEqual(len(self.requests), 1)

    async def test_a_failed_refresh_keeps_serving_the_stale_entry(self) -> None:
        await tmdb._get(self.URL)
        self._age(tmdb.DEFAULT_CACHE_TTL + 1)
        self.fail = True

        self.assertEqual(await tmdb._get(self.URL), {"v": 1})
        await asyncio.gather(*tmdb._inflight.values(), return_exceptions=True)
        self.assertEqual(await tmdb._get(self.URL), {"v": 1})

    async def test_an_entry_beyond_max_stale_is_fetched_inline(self) -> None:
        await tmdb._get(self.URL)
        self._age(tmdb.DEFAULT_CACHE_TTL + tmdb._MAX_STALE + 1)

        self.assertEqual(await tmdb._get(self.URL), {"v": 2})

    def test_reads_and_refreshes_protect_an_entry_from_eviction(self) -> None:
        for touch in (lambda c: c.get("a"), lambda c: c.set("a", {}, 60)):
            cache = tmdb._TTLCache(maxsize=3)
            cache.set("a", {}, 60)
            cache.set("b", {}, 60)
            touch(cache)
            cache.set("c", {}, 60)
            cache.set("d", {}, 60)

            self.assertIsNotNone(cache.get("a"))
            self.assertIsNone(cache.get("b"))


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class PersistedCacheTests(unittest.IsolatedAsyncioTestCase):
    URL = f"{tmdb.TMDB_BASE}/movie/1"
    KEY = (URL, ())

    async def asyncSetUp(self):
        tmdb._cache._store.clear()
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(tmdb.TmdbCache.__table__.create)
        self.session = async_sessionmaker(engine, expire_on_commit=False)
        self.fetch = AsyncMock(return_value={"v": 2})
        for patcher in (
            patch.object(tmdb, "AsyncSessionLocal", self.session),
            patch.object(tmdb, "_fetch", self.fetch),
            patch.object(tmdb.settings, "tmdb_cache_persist", True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self._drain()
        tmdb._cache._store.clear()

    async def _drain(self):
        await asyncio.gather(*tmdb._inflight.values())
        await asyncio.gather(*tmdb._db_writes)

    async def _seed(self, age):
        async with self.session() as db:
            db.add(tmdb.TmdbCache(key=tmdb._db_key(self.KEY), value={"v": 1},
                                  fetched_at=utcnow() - timedelta(seconds=age)))
            await db.commit()

    async def test_restart_shares_one_lookup_and_keeps_languages_separate(self):
        await tmdb._get(self.URL)
        await self._drain()
        tmdb._cache._store.clear()
        with patch.object(tmdb, "_db_load", wraps=tmdb._db_load) as load:
            results = await asyncio.gather(*(tmdb._get(self.URL) for _ in range(10)))
            self.assertEqual(results, [{"v": 2}] * 10)
            await tmdb._get(self.URL)
            load.assert_called_once()
        self.fetch.assert_awaited_once()
        await tmdb._get(self.URL, params={"language": "fr"})
        self.assertEqual(self.fetch.await_count, 2)

    async def test_stale_row_refreshes_in_background_and_replaces_stored_copy(self):
        await self._seed(tmdb.DEFAULT_CACHE_TTL + 60)
        self.assertEqual(await tmdb._get(self.URL), {"v": 1})
        await self._drain()
        tmdb._cache._store.clear()
        self.assertEqual(await tmdb._get(self.URL), {"v": 2})
        self.fetch.assert_awaited_once()

    async def test_expired_row_is_not_served_and_is_pruned(self):
        await self._seed(tmdb.DEFAULT_CACHE_TTL + tmdb._MAX_STALE + 1)
        with patch.object(tmdb, "_db_save", AsyncMock()):
            self.assertEqual(await tmdb._get(self.URL), {"v": 2})
            await self._drain()
        async with self.session() as db:
            await tmdb.prune_cache(db)
            self.assertIsNone(await db.get(tmdb.TmdbCache, tmdb._db_key(self.KEY)))

    async def test_database_errors_do_not_fail_the_request(self):
        with patch.object(tmdb, "AsyncSessionLocal", side_effect=RuntimeError("down")):
            self.assertEqual(await tmdb._get(self.URL), {"v": 2})
            await self._drain()

    async def test_slow_read_times_out_and_request_does_not_wait_for_write(self):
        with patch.object(tmdb, "_db_slots", asyncio.Semaphore(0)), patch.object(tmdb, "_DB_TIMEOUT", 0.01):
            self.assertEqual(await asyncio.wait_for(tmdb._get(self.URL), 1), {"v": 2})
            self.assertTrue(tmdb._db_writes)
            tmdb._db_slots.release()
            await self._drain()

    async def test_search_bypass_and_disabled_persistence_skip_the_database(self):
        with patch.object(tmdb, "AsyncSessionLocal") as session:
            await tmdb._get(f"{tmdb.TMDB_BASE}/search/movie", params={"query": "x"})
            await tmdb._get(self.URL, cache_ttl=None)
            with patch.object(tmdb.settings, "tmdb_cache_persist", False):
                await tmdb._get(self.URL)
                await self._drain()
            session.assert_not_called()


class DiscoverGenreIdsTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for multi-genre selection on Explore Movies/Shows:
    TMDB's discover endpoints OR multiple genres together via a "|"-joined
    with_genres value in a single request - genre_ids is the new multi-value
    param for that; genre_id (singular) is kept for existing callers."""

    def setUp(self) -> None:
        tmdb._cache._store.clear()

    def _capturing_handler(self, captured: list[dict]):
        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(dict(request.url.params))
            return httpx.Response(200, json={"results": [], "page": 1, "total_pages": 1})
        return handler

    async def test_discover_movies_ors_multiple_genre_ids(self) -> None:
        captured: list[dict] = []
        transport = httpx.MockTransport(self._capturing_handler(captured))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.discover_movies(genre_ids=[28, 35], api_key="key")

        self.assertEqual(captured[0]["with_genres"], "28|35")

    async def test_discover_shows_ors_multiple_genre_ids(self) -> None:
        captured: list[dict] = []
        transport = httpx.MockTransport(self._capturing_handler(captured))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.discover_shows(genre_ids=[16, 10759], api_key="key")

        self.assertEqual(captured[0]["with_genres"], "16|10759")

    async def test_genre_ids_takes_priority_over_genre_id(self) -> None:
        captured: list[dict] = []
        transport = httpx.MockTransport(self._capturing_handler(captured))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.discover_movies(genre_id=99, genre_ids=[28], api_key="key")

        self.assertEqual(captured[0]["with_genres"], "28")

    async def test_single_genre_id_still_works_for_existing_callers(self) -> None:
        captured: list[dict] = []
        transport = httpx.MockTransport(self._capturing_handler(captured))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tmdb.discover_movies(genre_id=28, api_key="key")

        self.assertEqual(captured[0]["with_genres"], "28")


class MetadataLanguageParamTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for #235: Explore cards showed TMDB's default English
    title/poster because the list/discover wrappers never forwarded the
    user's Metadata Language. language must be omitted (not sent as empty)
    when unset, so those requests stay byte-identical to before and keep
    sharing the same response cache entries."""

    def setUp(self) -> None:
        tmdb._cache._store.clear()

    def _capturing_handler(self, captured: list[dict]):
        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(dict(request.url.params))
            return httpx.Response(200, json={"results": [], "page": 1, "total_pages": 1})
        return handler

    async def _assert_language_param(self, coro_factory):
        captured: list[dict] = []
        transport = httpx.MockTransport(self._capturing_handler(captured))
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await coro_factory(None)
        self.assertNotIn("language", captured[0])

        captured.clear()
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await coro_factory("pt-PT")
        self.assertEqual(captured[0]["language"], "pt-PT")

    async def test_get_trending_movies(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.get_trending_movies(api_key="key", language=lang))

    async def test_get_trending_shows(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.get_trending_shows(api_key="key", language=lang))

    async def test_get_popular_movies(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.get_popular_movies(api_key="key", language=lang))

    async def test_get_top_rated_movies(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.get_top_rated_movies(api_key="key", language=lang))

    async def test_get_popular_shows(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.get_popular_shows(api_key="key", language=lang))

    async def test_get_top_rated_shows(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.get_top_rated_shows(api_key="key", language=lang))

    async def test_discover_movies(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.discover_movies(api_key="key", language=lang))

    async def test_discover_shows(self) -> None:
        await self._assert_language_param(lambda lang: tmdb.discover_shows(api_key="key", language=lang))


class ExtractCreditsStingersTests(unittest.TestCase):
    """#319 - a movie's mid/post-credits scene is exposed via TMDB's
    community-added keywords, not a dedicated field."""

    def test_no_keywords_returns_false_false(self) -> None:
        self.assertEqual(tmdb.extract_credits_stingers({}), (False, False))

    def test_unrelated_keywords_return_false_false(self) -> None:
        data = {"keywords": {"keywords": [{"id": 1, "name": "superhero"}]}}
        self.assertEqual(tmdb.extract_credits_stingers(data), (False, False))

    def test_detects_mid_credits_stinger(self) -> None:
        data = {"keywords": {"keywords": [{"id": 1, "name": "duringcreditsstinger"}]}}
        self.assertEqual(tmdb.extract_credits_stingers(data), (True, False))

    def test_detects_post_credits_stinger(self) -> None:
        data = {"keywords": {"keywords": [{"id": 2, "name": "aftercreditsstinger"}]}}
        self.assertEqual(tmdb.extract_credits_stingers(data), (False, True))

    def test_detects_both(self) -> None:
        data = {"keywords": {"keywords": [
            {"id": 1, "name": "duringcreditsstinger"},
            {"id": 2, "name": "aftercreditsstinger"},
        ]}}
        self.assertEqual(tmdb.extract_credits_stingers(data), (True, True))


class DiscoverStudioParamsTests(unittest.IsolatedAsyncioTestCase):
    """with_networks / with_companies must reach TMDB's discover endpoints, and
    get_network / get_company must hit the right paths - these power the
    /network/{id} and /studio/{id} browse pages (#358 follow-up)."""

    def setUp(self) -> None:
        tmdb._cache._store.clear()

    def _capturing_transport(self, seen: list[httpx.Request]):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"id": 1, "name": "ITV", "results": []})
        return httpx.MockTransport(handler)

    async def _run(self, coro_factory):
        seen: list[httpx.Request] = []
        transport = self._capturing_transport(seen)
        with patch.object(
            tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await coro_factory()
        return seen[-1]

    async def test_discover_shows_forwards_with_networks_and_companies(self) -> None:
        req = await self._run(lambda: tmdb.discover_shows(with_networks=9, api_key="k"))
        self.assertEqual(req.url.path, "/3/discover/tv")
        self.assertEqual(req.url.params.get("with_networks"), "9")

        req = await self._run(lambda: tmdb.discover_shows(with_companies=1957, api_key="k"))
        self.assertEqual(req.url.params.get("with_companies"), "1957")

    async def test_discover_movies_forwards_with_companies(self) -> None:
        req = await self._run(lambda: tmdb.discover_movies(with_companies=1957, api_key="k"))
        self.assertEqual(req.url.path, "/3/discover/movie")
        self.assertEqual(req.url.params.get("with_companies"), "1957")

    async def test_discover_shows_omits_studio_params_when_unset(self) -> None:
        req = await self._run(lambda: tmdb.discover_shows(api_key="k"))
        self.assertNotIn("with_networks", req.url.params)
        self.assertNotIn("with_companies", req.url.params)

    async def test_vote_count_min_zero_is_honoured(self) -> None:
        req = await self._run(lambda: tmdb.discover_shows(with_networks=9, vote_count_min=0, api_key="k"))
        self.assertEqual(req.url.params.get("vote_count.gte"), "0")

    async def test_get_network_and_get_company_paths(self) -> None:
        req = await self._run(lambda: tmdb.get_network(9, api_key="k"))
        self.assertEqual(req.url.path, "/3/network/9")

        req = await self._run(lambda: tmdb.get_company(1957, api_key="k"))
        self.assertEqual(req.url.path, "/3/company/1957")

    async def test_search_company_hits_search_company(self) -> None:
        req = await self._run(lambda: tmdb.search_company("A24", api_key="k"))
        self.assertEqual(req.url.path, "/3/search/company")
        self.assertEqual(req.url.params.get("query"), "A24")

    async def test_episode_group_paths(self) -> None:
        req = await self._run(lambda: tmdb.get_episode_groups(1399, api_key="k"))
        self.assertEqual(req.url.path, "/3/tv/1399/episode_groups")

        req = await self._run(lambda: tmdb.get_episode_group("5f9abcd", api_key="k"))
        self.assertEqual(req.url.path, "/3/tv/episode_group/5f9abcd")


if __name__ == "__main__":
    unittest.main()


class PickTrailerTests(unittest.TestCase):
    """#413: the Trailer button never falls back to an English trailer for a localized request."""

    def _v(self, key, *, lang="en", type_="Trailer", site="YouTube", official=False):
        return {"key": key, "iso_639_1": lang, "type": type_, "site": site, "official": official}

    def test_prefers_official_trailer(self):
        vids = [self._v("a"), self._v("b", official=True)]
        self.assertEqual(tmdb.pick_trailer(vids)["key"], "b")

    def test_ignores_teasers_and_non_youtube(self):
        vids = [self._v("a", type_="Teaser"), self._v("b", site="Vimeo")]
        self.assertIsNone(tmdb.pick_trailer(vids))

    def test_language_filters_out_other_languages(self):
        vids = [self._v("en-one", lang="en", official=True)]
        self.assertIsNone(tmdb.pick_trailer(vids, "de"))

    def test_regional_language_matches_on_base_language(self):
        vids = [self._v("pt-one", lang="pt")]
        self.assertEqual(tmdb.pick_trailer(vids, "pt-BR")["key"], "pt-one")

    def test_no_language_accepts_any(self):
        self.assertEqual(tmdb.pick_trailer([self._v("a", lang="fr")])["key"], "a")
