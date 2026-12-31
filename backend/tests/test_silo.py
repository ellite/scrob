import json
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx

from core import silo
from models.base import CollectionSource
from routers.sync import extract_watch_state, provider_added_at

URL = "https://silo.test/"
KEY = "sa_test"


class FakeSilo:
    def __init__(self, routes):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes[(request.method, request.url.path.removeprefix("/api/v2/"))]
        if isinstance(route, list):
            route = route.pop(0) if len(route) > 1 else route[0]
        return route(request) if callable(route) else route


def ok(body) -> httpx.Response:
    return httpx.Response(200, json=body)


class SiloTestCase(unittest.IsolatedAsyncioTestCase):
    def serve(self, routes) -> FakeSilo:
        server = FakeSilo(routes)

        def client(timeout=silo.TIMEOUT):
            return httpx.AsyncClient(transport=httpx.MockTransport(server), timeout=timeout)

        for patcher in (patch.object(silo, "_client", client), patch.object(silo.asyncio, "sleep", AsyncMock())):
            patcher.start()
            self.addCleanup(patcher.stop)
        return server


class RequestTests(SiloTestCase):
    async def test_pages_are_followed_with_key_and_profile(self):
        def catalog(request):
            if "cursor" in request.url.params:
                return ok({"items": [{"content_id": "m2", "title": "B"}], "page": {"has_more": False}})
            return ok({"items": [{"content_id": "m1", "title": "A"}], "page": {"has_more": True, "next_cursor": "c1"}})

        server = self.serve({("GET", "catalog"): catalog})
        items = await silo.get_shows("7", URL, KEY, "p1")

        self.assertEqual([i["Id"] for i in items], ["m1", "m2"])
        for request in server.requests:
            self.assertEqual(request.headers["Authorization"], "Bearer sa_test")
            self.assertEqual(request.headers["X-Profile-Id"], "p1")
            self.assertEqual(request.url.params["library_id"], "7")
            self.assertEqual(request.url.params["type"], "series")

    async def test_repeated_cursor_fails_instead_of_looping(self):
        page = ok({"items": [], "page": {"has_more": True, "next_cursor": "same"}})
        self.serve({("GET", "catalog"): lambda _: ok(page.json())})
        with self.assertRaises(silo.SiloAPIError):
            await silo.get_shows("7", URL, KEY, "p1")

    async def test_rate_limit_waits_for_retry_after(self):
        server = self.serve({("GET", "profiles"): [
            httpx.Response(429, headers={"Retry-After": "3"}),
            ok({"items": [{"id": "p1", "name": "Main"}]}),
        ]})
        self.assertEqual((await silo.get_profiles(URL, KEY))[0]["id"], "p1")
        self.assertEqual(len(server.requests), 2)
        silo.asyncio.sleep.assert_awaited_once_with(3.0)

    async def test_failed_page_is_not_an_empty_library(self):
        self.serve({("GET", "catalog"): httpx.Response(500)})
        with self.assertRaises(silo.SiloAPIError):
            await silo.get_shows("7", URL, KEY, "p1")

    async def test_web_page_answer_is_reported(self):
        self.serve({("GET", "profiles"): httpx.Response(200, text="<html></html>")})
        with self.assertRaisesRegex(silo.SiloAPIError, "does not serve the Silo API"):
            await silo.get_profiles(URL, KEY)

    async def test_missing_scope_names_the_required_scopes(self):
        self.serve({
            ("GET", "profiles"): ok({"items": [{"id": "p1", "name": "Main"}]}),
            ("GET", "user/libraries"): ok({"items": []}),
            ("GET", "catalog"): httpx.Response(403, json={"detail": "scope"}),
        })
        with self.assertRaisesRegex(silo.SiloAPIError, "catalog:read"):
            await silo.validate_connection(URL, KEY, "p1")


class VersionTests(SiloTestCase):
    def routes(self, batch):
        return {
            ("GET", "profiles"): ok({"items": [{"id": "p1", "name": "Main"}]}),
            ("GET", "user/libraries"): ok({"items": []}),
            ("GET", "catalog"): ok({"items": []}),
            ("GET", "progress"): ok({"items": []}),
            ("POST", "catalog/items/batch"): batch,
        }

    async def test_server_without_the_batch_lookup_is_refused(self):
        self.serve(self.routes(httpx.Response(405)))
        with self.assertRaisesRegex(silo.SiloAPIError, "too old"):
            await silo.validate_connection(URL, KEY, "p1")

    async def test_current_server_is_accepted(self):
        self.serve(self.routes(ok({"items": []})))
        profile, _ = await silo.validate_connection(URL, KEY, "p1")
        self.assertEqual(profile["id"], "p1")


class ProfileTests(unittest.TestCase):
    PROFILES = [{"id": "p1", "name": "Main"}, {"id": "p2", "name": "Kid"}]

    def test_only_profile_is_used_when_none_is_named(self):
        self.assertEqual(silo.choose_profile(self.PROFILES[:1], None)["id"], "p1")

    def test_ambiguous_or_unknown_profile_is_refused(self):
        for profile_id in (None, "p3"):
            with self.assertRaises(silo.SiloAPIError):
                silo.choose_profile(self.PROFILES, profile_id)


class NormalizeTests(SiloTestCase):
    def test_episode_card_reads_like_a_media_browser_item(self):
        watch = silo.SiloWatchData()
        watch.plays["e1"] = [datetime(2026, 1, 2), datetime(2026, 3, 4)]
        watch.ratings["e1"] = 8
        item = silo.normalize_item({
            "content_id": "e1", "title": "Pilot", "series_id": "s1", "series_title": "Show",
            "season_number": 1, "episode_number": 2, "added_at": "2026-01-01T02:00:00+02:00",
            "user_state": {"played": True},
            "overlay_summary": {
                "resolution": "2160p", "video_codec": "H.265", "audio": "TrueHD", "audio_channels": "Stereo",
            },
        }, watch)

        self.assertEqual((item["SeriesId"], item["ParentIndexNumber"], item["IndexNumber"]), ("s1", 1, 2))
        self.assertEqual(item["Quality"], {
            "resolution": "4K", "video_codec": "HEVC", "audio_codec": "TRUEHD", "audio_channels": "2.0",
        })
        self.assertEqual(extract_watch_state(item, CollectionSource.silo), {
            "completed": True, "last_played": datetime(2026, 3, 4), "play_count": 1, "user_rating": 8.0,
        })
        self.assertEqual(provider_added_at(item, CollectionSource.silo), datetime(2026, 1, 1))

    def test_mark_date_is_dropped_for_items_scrob_already_has_watched(self):
        watch = silo.SiloWatchData()
        watch.marks["m1"] = [datetime(2026, 5, 6)]
        card = {"content_id": "m1", "title": "Heat", "user_state": {"played": True}}
        self.assertIn("LastPlayedDate", silo.normalize_item(card, watch)["UserData"])
        self.assertNotIn("LastPlayedDate", silo.normalize_item(card, watch, {"m1"})["UserData"])

    def test_unmarked_item_with_old_history_is_unwatched(self):
        watch = silo.SiloWatchData()
        watch.plays["m1"] = [datetime(2026, 5, 6)]
        state = extract_watch_state(silo.normalize_item({"content_id": "m1"}, watch), CollectionSource.silo)
        self.assertFalse(state["completed"])
        self.assertEqual(state["play_count"], 0)

    async def test_history_separates_plays_from_marks(self):
        def entry(item_id, source, completed=True):
            return {"content_id": "s1", "watch": {
                "media_item_id": item_id, "watched_at": "2026-01-02T03:04:05.000Z",
                "completed": completed, "source": source,
            }}

        self.serve({
            ("GET", "history"): ok({"items": [
                entry("e1", "playback"), entry("e2", "manual"), entry("e3", "playback", completed=False),
            ]}),
            ("GET", "ratings"): ok({"items": [{"item_id": "m1", "rating": 9}]}),
            ("GET", "progress"): ok({"items": [
                {"media_item_id": "e4", "completed": True, "updated_at": "2026-02-03T04:05:06.000Z"},
                {"media_item_id": "e5", "completed": False, "updated_at": "2026-02-03T04:05:06.000Z"},
            ]}),
        })
        data = await silo.get_watch_data(URL, KEY, "p1", history=True, ratings=True)
        self.assertEqual(dict(data.plays), {"e1": [datetime(2026, 1, 2, 3, 4, 5)]})
        # e4 is finished but absent from history, which keeps one entry per series.
        self.assertEqual(list(data.marks), ["e2", "e4"])
        self.assertEqual(data.marks["e4"], [datetime(2026, 2, 3, 4, 5, 6)])
        self.assertEqual(data.ratings, {"m1": 9})


class PushTests(SiloTestCase):
    async def test_ratings_are_whole_numbers_from_one_to_ten(self):
        self.assertEqual([silo.to_silo_rating(r) for r in (0, 0.5, 7.5, 8.4, 10)], [1, 1, 8, 8, 10])
        server = self.serve({("PUT", "ratings/movie:1"): httpx.Response(204)})
        self.assertTrue(await silo.set_rating(URL, KEY, "p1", "movie:1", 7.5))
        self.assertEqual(json.loads(server.requests[0].content), {"rating": 8})

    async def test_watched_calls_report_failure(self):
        server = self.serve({
            ("POST", "watched/m1"): httpx.Response(204),
            ("DELETE", "watched/m1"): httpx.Response(404),
        })
        self.assertTrue(await silo.mark_watched(URL, KEY, "p1", "m1"))
        self.assertFalse(await silo.mark_unwatched(URL, KEY, "p1", "m1"))
        self.assertEqual(len(server.requests), 2)

    async def test_watched_state_is_batched_and_leaves_out_missing_items(self):
        def batch(request):
            ids = json.loads(request.content)["ids"]
            return ok({"items": [{"content_id": i, "user_state": {"played": i == "m0"}} for i in ids if i != "m5"]})

        server = self.serve({("POST", "catalog/items/batch"): batch})
        async with silo._client() as client:
            state = await silo.get_items_watched_state(URL, KEY, [f"m{i}" for i in range(150)], "p1", client)
        self.assertEqual(len(server.requests), 2)
        self.assertEqual(len(state), 149)
        self.assertTrue(state["m0"])
        self.assertNotIn("m5", state)

    async def test_season_is_read_once_and_covers_combined_files(self):
        server = self.serve({("GET", "catalog/series/s1/seasons/1/episodes"): ok({"items": [{
            "episode_number": 1, "content_id": "e1",
            "spanned_episodes": [
                {"episode_number": 1, "content_id": "e1"}, {"episode_number": 2, "content_id": "e2"},
            ],
        }]})})
        seasons = {}
        found = [
            await silo.find_episode_in_series(URL, KEY, "s1", 1, n, user_id="p1", seasons=seasons) for n in (1, 2, 3)
        ]
        self.assertEqual(found, [{"Id": "e1"}, {"Id": "e2"}, None])
        self.assertEqual(len(server.requests), 1)

    async def test_provider_indexes_cover_tmdb_and_tvdb(self):
        self.serve({("GET", "catalog"): ok({"items": [
            {"content_id": "s1", "tmdb_id": "10", "tvdb_id": "20"}, {"content_id": "s2", "tvdb_id": "21"},
        ]})})
        self.assertEqual(
            await silo.build_provider_indexes(URL, KEY, "Series", "p1"), ({10: "s1"}, {20: "s1", 21: "s2"})
        )


if __name__ == "__main__":
    unittest.main()
