import os
import unittest
from unittest.mock import patch

import httpx

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import tvdb


_REAL_ASYNC_CLIENT = httpx.AsyncClient


class GetSeriesCacheBypassTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for adding response caching to core/tvdb.py (mirroring
    core/tmdb.py's existing cache): a "Refresh Metadata" action must still
    bypass it via cache_ttl=None, or refreshing a TVDB-primary show would
    silently return whatever was already cached, same as the TMDB bug this
    was built alongside."""

    def setUp(self) -> None:
        tvdb._cache._store.clear()
        tvdb._token_cache.clear()

    def _counting_handler(self, request_count: list[int]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/login"):
                return httpx.Response(200, json={"data": {"token": "tok"}})
            request_count.append(1)
            if request.url.path.endswith("/search"):
                return httpx.Response(200, json={"data": []})
            if "/episodes/" in request.url.path:
                return httpx.Response(200, json={"data": {"episodes": []}})
            return httpx.Response(200, json={"data": {"id": 1, "name": "Show"}})
        return handler

    async def test_default_cache_ttl_serves_second_call_from_cache(self) -> None:
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tvdb.get_series(12345, "key")
            await tvdb.get_series(12345, "key")

        self.assertEqual(len(requests), 1)

    async def test_cache_ttl_none_always_hits_the_network(self) -> None:
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tvdb.get_series(12345, "key")  # populates the cache
            await tvdb.get_series(12345, "key", cache_ttl=None)  # must not read it
            await tvdb.get_series(12345, "key", cache_ttl=None)  # must not populate it either

        self.assertEqual(len(requests), 3)

    async def test_get_season_and_get_series_episodes_and_search_series_accept_cache_ttl(self) -> None:
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tvdb.get_season(1, "key", cache_ttl=None)
            await tvdb.get_season(1, "key", cache_ttl=None)
            await tvdb.search_series("Show", "key", cache_ttl=None)
            await tvdb.search_series("Show", "key", cache_ttl=None)

        self.assertEqual(len(requests), 4)

    async def test_get_series_episodes_bypasses_cache_across_pages(self) -> None:
        # get_series_episodes paginates internally via _get - cache_ttl must
        # reach every page's request, not just the first.
        requests: list[int] = []
        transport = httpx.MockTransport(self._counting_handler(requests))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tvdb.get_series_episodes(12345, None, "key", cache_ttl=None)

        # A single (short) page - just confirming the call reached the network
        # and the (path, params) cache key wasn't served from a prior test.
        self.assertEqual(len(requests), 1)

    async def test_season_type_is_threaded_into_the_path(self) -> None:
        # #174: get_series_episodes fetches a non-aired ordering via the
        # season-type path segment.
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/login"):
                return httpx.Response(200, json={"data": {"token": "tok"}})
            seen.append(request.url.path)
            return httpx.Response(200, json={"data": {"episodes": []}})

        transport = httpx.MockTransport(handler)
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tvdb.get_series_episodes(121361, 1, "key", cache_ttl=None)
            await tvdb.get_series_episodes(121361, None, "key", season_type="dvd", cache_ttl=None)

        self.assertTrue(seen[0].endswith("/series/121361/episodes/official"))
        self.assertTrue(seen[1].endswith("/series/121361/episodes/dvd"))


class SubscriberPinTests(unittest.IsolatedAsyncioTestCase):
    """#322/#325: a subscriber-supported TVDB key must be sent to /login with
    its account PIN; a free project key sends no PIN."""

    def setUp(self) -> None:
        tvdb._cache._store.clear()
        tvdb._token_cache.clear()
        tvdb._subscriber_pins.clear()

    def _login_capturing_handler(self, bodies: list[dict]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/login"):
                import json
                bodies.append(json.loads(request.content))
                return httpx.Response(200, json={"data": {"token": "tok"}})
            return httpx.Response(200, json={"data": {"id": 1, "name": "Show"}})
        return handler

    async def test_registered_pin_is_sent_on_login(self) -> None:
        bodies: list[dict] = []
        transport = httpx.MockTransport(self._login_capturing_handler(bodies))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            tvdb.set_subscriber_pin("key", "PIN123")
            await tvdb.get_series(1, "key")
        self.assertEqual(bodies, [{"apikey": "key", "pin": "PIN123"}])

    async def test_no_pin_means_project_key_login(self) -> None:
        bodies: list[dict] = []
        transport = httpx.MockTransport(self._login_capturing_handler(bodies))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            await tvdb.get_series(1, "key")
        self.assertEqual(bodies, [{"apikey": "key"}])

    async def test_pin_change_forces_a_fresh_login(self) -> None:
        bodies: list[dict] = []
        transport = httpx.MockTransport(self._login_capturing_handler(bodies))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            tvdb.set_subscriber_pin("key", "OLD")
            await tvdb.get_series(1, "key")
            tvdb.set_subscriber_pin("key", "NEW")
            await tvdb.get_series(2, "key")
        self.assertEqual([b.get("pin") for b in bodies], ["OLD", "NEW"])

    async def test_set_subscriber_pin_blank_clears_it(self) -> None:
        tvdb.set_subscriber_pin("key", "PIN")
        tvdb.set_subscriber_pin("key", "")
        self.assertNotIn("key", tvdb._subscriber_pins)

    async def test_validate_api_key_uses_explicit_pin_over_registry(self) -> None:
        bodies: list[dict] = []
        transport = httpx.MockTransport(self._login_capturing_handler(bodies))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            tvdb.set_subscriber_pin("key", "REGISTERED")
            ok = await tvdb.validate_api_key("key", pin="TYPED")
        self.assertTrue(ok)
        self.assertEqual(bodies[0]["pin"], "TYPED")


class SearchSeriesYearFallbackTests(unittest.IsolatedAsyncioTestCase):
    """#364: TVDB's /search sometimes omits "year" even though the result has
    a first_air_time (and, separately, sometimes has neither at all) - two
    remakes sharing a title then render identically and can't be told apart.
    search_series must fall back to first_air_time, and always include
    tvdb_id/status/network so there's an unambiguous identifier either way."""

    def setUp(self) -> None:
        tvdb._cache._store.clear()
        tvdb._token_cache.clear()

    def _handler(self, items: list[dict]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/login"):
                return httpx.Response(200, json={"data": {"token": "tok"}})
            return httpx.Response(200, json={"data": items})
        return handler

    async def _search(self, items: list[dict]) -> list[dict]:
        transport = httpx.MockTransport(self._handler(items))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            return await tvdb.search_series("query", "key")

    async def test_year_used_when_present(self) -> None:
        results = await self._search([
            {"tvdb_id": "1", "name": "Show", "year": "1989", "first_air_time": "1989-04-15"},
        ])
        self.assertEqual(results[0]["year"], "1989")

    async def test_falls_back_to_first_air_time_when_year_missing(self) -> None:
        results = await self._search([
            {"tvdb_id": "2", "name": "Show (2024)", "first_air_time": "2024-10-06"},
        ])
        self.assertEqual(results[0]["year"], "2024")

    async def test_year_is_none_when_neither_field_is_present(self) -> None:
        # A real TVDB result (Tenali Rama, id 270090) has neither - must not
        # crash slicing a missing string, and must not fabricate a year.
        results = await self._search([{"tvdb_id": "3", "name": "Show"}])
        self.assertIsNone(results[0]["year"])

    async def test_tvdb_id_status_and_network_always_pass_through(self) -> None:
        # These are what let two identically-titled, year-less remakes still
        # be told apart in the remap UI.
        results = await self._search([
            {"tvdb_id": "4", "name": "Show", "status": "Ended", "network": "Fuji TV"},
        ])
        self.assertEqual(results[0]["tvdb_id"], 4)
        self.assertEqual(results[0]["status"], "Ended")
        self.assertEqual(results[0]["network"], "Fuji TV")

    async def test_missing_artwork_placeholder_is_treated_as_no_image(self) -> None:
        # TheTVDB serves its own stock "no artwork" graphic for a show that
        # has none, instead of omitting image_url - showing it looked like a
        # real (blank) poster rather than triggering our own placeholder.
        results = await self._search([
            {"tvdb_id": "5", "name": "Show", "image_url": "https://artworks.thetvdb.com/banners/images/missing/series.jpg"},
        ])
        self.assertIsNone(results[0]["image_url"])

    async def test_real_artwork_url_still_passes_through(self) -> None:
        results = await self._search([
            {"tvdb_id": "6", "name": "Show", "image_url": "https://artworks.thetvdb.com/banners/series/6/posters/abc.jpg"},
        ])
        self.assertEqual(results[0]["image_url"], "https://artworks.thetvdb.com/banners/series/6/posters/abc.jpg")


class NetworkNamesTests(unittest.TestCase):
    """TVDB v4's extended series record names the network in originalNetwork /
    latestNetwork; it has no "networks" list (swagger SeriesExtendedRecord)."""

    def test_original_then_latest_network(self):
        raw = {"originalNetwork": {"id": 1, "name": "NDR"}, "latestNetwork": {"id": 2, "name": "ARD"}}
        self.assertEqual(tvdb.network_names(raw), ["NDR", "ARD"])

    def test_same_network_listed_once(self):
        raw = {"originalNetwork": {"name": "AMC"}, "latestNetwork": {"name": "AMC"}}
        self.assertEqual(tvdb.network_names(raw), ["AMC"])

    def test_legacy_networks_list_still_read(self):
        self.assertEqual(tvdb.network_names({"networks": [{"name": "HBO"}, {"name": None}]}), ["HBO"])

    def test_nothing_known(self):
        self.assertEqual(tvdb.network_names({"originalNetwork": None}), [])

    def test_format_series_uses_original_network(self):
        raw = {"id": 363884, "name": "Hofgeschichten", "originalNetwork": {"name": "Norddeutscher Rundfunk (NDR)"}}
        self.assertEqual(tvdb.format_series(raw)["network"], "Norddeutscher Rundfunk (NDR)")


class SharedClientTests(unittest.IsolatedAsyncioTestCase):
    """Inside the app lifespan every TVDB call (login included) reuses one
    pooled client and its keep-alive connections; a client per call paid
    DNS + TCP + TLS on every request. After shutdown, calls fall back to a
    client per call."""

    def setUp(self) -> None:
        tvdb._cache._store.clear()
        tvdb._token_cache.clear()

    async def asyncTearDown(self) -> None:
        await tvdb.close_client()

    def _handler(self, calls: list[str], reset_first_get: bool = False):
        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path.endswith("/login"):
                return httpx.Response(200, json={"data": {"token": "tok"}})
            if reset_first_get and calls.count(request.url.path) == 1:
                raise httpx.ReadError("connection reset by peer", request=request)
            return httpx.Response(200, json={"data": {"id": 1, "name": "Show"}})
        return handler

    async def test_calls_share_the_lifespan_client_then_fall_back_after_close(self) -> None:
        calls: list[str] = []
        transport = httpx.MockTransport(self._handler(calls))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ) as client_cls:
            tvdb.init_client()
            await tvdb.get_series(1, "key", cache_ttl=None)  # login + series
            await tvdb.get_series(2, "key", cache_ttl=None)
            self.assertEqual(client_cls.call_count, 1)

            await tvdb.close_client()
            await tvdb.get_series(3, "key", cache_ttl=None)
            self.assertEqual(client_cls.call_count, 2)

        self.assertEqual(len(calls), 4)

    async def test_a_reset_keep_alive_connection_is_retried_once(self) -> None:
        calls: list[str] = []
        transport = httpx.MockTransport(self._handler(calls, reset_first_get=True))
        with patch.object(
            tvdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
        ):
            tvdb.init_client()
            result = await tvdb.get_series(1, "key", cache_ttl=None)

        self.assertEqual(result["id"], 1)
        self.assertEqual([p for p in calls if not p.endswith("/login")], ["/v4/series/1/extended"] * 2)

    async def test_lifespan_client_negotiates_http2(self) -> None:
        # Built for real (no mock) so a missing h2 package fails here instead
        # of at app startup.
        tvdb.init_client()
        self.assertTrue(tvdb._client._transport._pool._http2)


if __name__ == "__main__":
    unittest.main()
