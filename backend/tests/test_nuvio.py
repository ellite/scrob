import json
from datetime import datetime, timezone
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import nuvio
from models.base import MediaType
from models.media import Media
from models.playback_progress import PlaybackProgress
from models.show import Show
from routers.sync import (
    _fan_out_changes_to_other_connections,
    _apply_nuvio_progress,
    _apply_nuvio_watch_history,
    _ensure_nuvio_imdb_ids,
    _normalize_nuvio_item,
    _nuvio_library_item,
    _nuvio_progress_item,
    _nuvio_watched_item,
    _push_nuvio_library_delta,
    _run_full_push,
)


_REAL_ASYNC_CLIENT = httpx.AsyncClient

class _Result:
    def __init__(self, *, scalars=None, rows=None):
        self._scalars = scalars or []
        self._rows = rows or []

    def scalars(self):
        return _Result(rows=self._scalars)

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalars[0] if self._scalars else None


class _SessionCM:
    """Fakes the `async with async_sessionmaker(...)() as db:` pattern used by
    background job functions that open their own session instead of taking
    `db` as a parameter."""

    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc_info):
        return False



class NuvioClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_sign_in_uses_custom_app_anon_key(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers["apikey"], "self-hosted-anon-key")
            return httpx.Response(
                200,
                json={
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                    "expires_in": 3600,
                },
            )

        transport = httpx.MockTransport(handler)
        with (
            patch.dict(os.environ, {"NUVIO_APP_ANON_KEY": "self-hosted-anon-key"}),
            patch.object(
                nuvio.httpx,
                "AsyncClient",
                side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
            ),
        ):
            session = await nuvio.sign_in("https://nuvio.example.com", "user@example.com", "password")

        self.assertEqual(session.refresh_token, "refresh-token")

    async def test_pull_sync_data_refreshes_session_and_paginates_library(self) -> None:
        library_offsets: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                self.assertEqual(request.url.params["grant_type"], "refresh_token")
                self.assertEqual(json.loads(request.content), {"refresh_token": "old-refresh"})
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "new-refresh",
                        "expires_in": 3600,
                    },
                )
            self.assertEqual(request.headers["authorization"], "Bearer access-token")
            payload = json.loads(request.content or b"{}")
            if request.url.path.endswith("/sync_pull_profiles"):
                return httpx.Response(200, json=[{"profile_index": 2, "name": "Main"}])
            if request.url.path.endswith("/sync_pull_library"):
                library_offsets.append(payload["p_offset"])
                item_count = 500 if payload["p_offset"] == 0 else 1
                return httpx.Response(
                    200,
                    json=[
                        {"content_id": f"tmdb:{index + payload['p_offset']}", "content_type": "movie"}
                        for index in range(item_count)
                    ],
                )
            if request.url.path.endswith("/sync_pull_watched_items"):
                return httpx.Response(
                    200,
                    json=[{"content_id": "tmdb:550", "content_type": "movie", "watched_at": 1711600000000}],
                )
            if request.url.path.endswith("/sync_pull_watch_progress"):
                return httpx.Response(
                    200,
                    json=[{"content_id": "tmdb:550", "content_type": "movie", "position": 1000, "duration": 2000}],
                )
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            session, data = await nuvio.pull_sync_data(
                "https://api.nuvio.tv/",
                "old-refresh",
                2,
            )

        self.assertEqual(session.refresh_token, "new-refresh")
        self.assertEqual(library_offsets, [0, 500])
        self.assertEqual(len(data["library"]), 501)
        self.assertEqual(len(data["watched"]), 1)
        self.assertEqual(len(data["progress"]), 1)

    async def test_on_refresh_fires_before_a_later_pull_call_can_fail_it_away(self) -> None:
        # Regression test: Nuvio's refresh token is single-use. If a pull RPC
        # after the refresh fails, the caller must already have the new token
        # in hand — otherwise it's stranded on a refresh token Nuvio has
        # already invalidated, with no way back in short of a full re-login.
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={"access_token": "access-token", "refresh_token": "new-refresh", "expires_in": 3600},
                )
            if request.url.path.endswith("/sync_pull_profiles"):
                return httpx.Response(200, json=[{"profile_index": 2, "name": "Main"}])
            if request.url.path.endswith("/sync_pull_watch_progress"):
                return httpx.Response(404, json={"message": "could not find the function"})
            return httpx.Response(200, json=[])

        refreshed: list[str] = []

        async def on_refresh(session: nuvio.NuvioSession) -> None:
            refreshed.append(session.refresh_token)

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            with self.assertRaises(nuvio.NuvioAPIError):
                await nuvio.pull_sync_data(
                    "https://api.nuvio.tv/",
                    "old-refresh",
                    2,
                    on_refresh=on_refresh,
                )

        self.assertEqual(refreshed, ["new-refresh"])

    async def test_connection_lock_is_shared_by_connection_id(self) -> None:
        self.assertIs(nuvio.connection_lock(9001), nuvio.connection_lock(9001))
        self.assertIsNot(nuvio.connection_lock(9001), nuvio.connection_lock(9002))

    async def test_refresh_error_surfaces_supabase_msg_and_error_code(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={"code": 400, "error_code": "refresh_token_already_used", "msg": "Invalid Refresh Token: Already Used"},
            )

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            with self.assertRaises(nuvio.NuvioAPIError) as ctx:
                await nuvio.refresh_session("https://api.nuvio.tv/", "stale-refresh")

        self.assertIn("Invalid Refresh Token: Already Used", str(ctx.exception))

    async def test_pull_watch_progress_omits_unsupported_offset_param(self) -> None:
        """Regression test: sync_pull_watch_progress has no p_offset parameter
        on the real API — sending one 404s with "could not find the function"
        because PostgREST can't match the signature. Only p_profile_id/p_limit
        are valid."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={"access_token": "access-token", "refresh_token": "new-refresh", "expires_in": 3600},
                )
            payload = json.loads(request.content or b"{}")
            if request.url.path.endswith("/sync_pull_profiles"):
                return httpx.Response(200, json=[{"profile_index": 2, "name": "Main"}])
            if request.url.path.endswith("/sync_pull_library"):
                return httpx.Response(200, json=[])
            if request.url.path.endswith("/sync_pull_watched_items"):
                return httpx.Response(200, json=[])
            if request.url.path.endswith("/sync_pull_watch_progress"):
                if "p_offset" in payload:
                    return httpx.Response(
                        404,
                        json={
                            "message": "Could not find the function public.sync_pull_watch_progress"
                            "(p_limit, p_offset, p_profile_id) in the schema cache"
                        },
                    )
                self.assertEqual(payload, {"p_profile_id": 2, "p_limit": 200})
                return httpx.Response(
                    200,
                    json=[{"content_id": "tmdb:550", "content_type": "movie", "position": 1, "duration": 2}],
                )
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            _, data = await nuvio.pull_sync_data("https://api.nuvio.tv/", "old-refresh", 2)

        self.assertEqual(len(data["progress"]), 1)

    async def test_pull_sync_data_tolerates_null_profile_index(self) -> None:
        """Regression test: a profile with profile_index: null must not crash
        pull_sync_data the way it previously crashed on int(None)."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={"access_token": "access-token", "refresh_token": "new-refresh", "expires_in": 3600},
                )
            if request.url.path.endswith("/sync_pull_profiles"):
                return httpx.Response(200, json=[{"profile_index": None, "name": "Kids"}, {"profile_index": 2, "name": "Main"}])
            if request.url.path.endswith(("/sync_pull_library", "/sync_pull_watched_items", "/sync_pull_watch_progress")):
                return httpx.Response(200, json=[])
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            session, data = await nuvio.pull_sync_data("https://api.nuvio.tv/", "old-refresh", 2)

        self.assertEqual(session.refresh_token, "new-refresh")

    async def test_push_watched_items_batches_without_full_replace(self) -> None:
        batch_sizes: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "rotated-refresh",
                        "expires_in": 3600,
                    },
                )
            if request.url.path.endswith("/sync_push_watched_items"):
                payload = json.loads(request.content)
                self.assertEqual(payload["p_profile_id"], 1)
                batch_sizes.append(len(payload["p_items"]))
                return httpx.Response(204)
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)
        items = [
            {
                "content_id": f"tmdb:{index}",
                "content_type": "movie",
                "watched_at": 1711600000000,
            }
            for index in range(501)
        ]
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            session = await nuvio.push_watched_items(
                "https://api.nuvio.tv",
                "old-refresh",
                1,
                items,
            )

        self.assertEqual(session.refresh_token, "rotated-refresh")
        self.assertEqual(batch_sizes, [500, 1])

    async def test_push_sync_items_uses_watched_and_progress_endpoints(self) -> None:
        calls: list[tuple[str, int]] = []
        refresh_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal refresh_count
            if request.url.path == "/auth/v1/token":
                refresh_count += 1
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "rotated-refresh",
                        "expires_in": 3600,
                    },
                )
            payload = json.loads(request.content)
            self.assertEqual(payload["p_profile_id"], 3)
            function_name = request.url.path.rsplit("/", 1)[-1]
            items_key = "p_entries" if function_name == "sync_push_watch_progress" else "p_items"
            self.assertEqual(set(payload), {"p_profile_id", items_key})
            calls.append((function_name, len(payload[items_key])))
            return httpx.Response(204)

        watched_items = [{"content_id": "tmdb:550", "content_type": "movie", "watched_at": 1}]
        progress_items = [
            {
                "content_id": f"tmdb:{index}",
                "content_type": "movie",
                "video_id": f"tmdb:{index}",
                "position": 1000,
                "duration": 2000,
                "last_watched": 1,
            }
            for index in range(501)
        ]
        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            session = await nuvio.push_sync_items(
                "https://api.nuvio.tv",
                "old-refresh",
                3,
                watched_items,
                progress_items,
            )

        self.assertEqual(session.refresh_token, "rotated-refresh")
        self.assertEqual(refresh_count, 1)
        self.assertEqual(
            calls,
            [
                ("sync_push_watched_items", 1),
                ("sync_push_watch_progress", 500),
                ("sync_push_watch_progress", 1),
            ],
        )

    async def test_missing_imdb_ids_are_resolved_and_cached(self) -> None:
        movie = Media(
            id=10,
            tmdb_id=550,
            media_type=MediaType.movie,
            title="Fight Club",
            tmdb_data={},
        )
        episode = Media(
            id=11,
            media_type=MediaType.episode,
            title="It's All Good",
            show_id=5,
            season_number=3,
            episode_number=2,
        )
        show = Show(id=5, tmdb_id=125988, title="Silo", tmdb_data={})

        async def external_ids(tmdb_id: int, media_type: str, api_key: str | None = None) -> dict:
            self.assertEqual(api_key, "tmdb-token")
            return {
                "imdb_id": {
                    ("movie", 550): "tt0137523",
                    ("tv", 125988): "tt14688458",
                }[(media_type, tmdb_id)]
            }

        with patch("routers.sync.tmdb.get_external_ids", side_effect=external_ids) as get_external_ids:
            await _ensure_nuvio_imdb_ids(
                [movie, episode],
                {show.id: show},
                "tmdb-token",
            )

        self.assertEqual(get_external_ids.await_count, 2)
        self.assertEqual(movie.tmdb_data["external_ids"]["imdb_id"], "tt0137523")
        self.assertEqual(show.tmdb_data["external_ids"]["imdb_id"], "tt14688458")


    async def test_merge_library_preserves_unrelated_remote_items(self) -> None:
        pushed_items: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "rotated-refresh",
                        "expires_in": 3600,
                    },
                )
            if request.url.path.endswith("/sync_pull_library"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "content_id": "tmdb:1",
                            "content_type": "movie",
                            "name": "Old title",
                            "addon_base_url": "https://addon.example",
                            "poster": "https://images.example/poster.jpg",
                            "background": "https://images.example/background.jpg",
                            "genres": ["Drama"],
                        },
                        {
                            "content_id": "tmdb:2",
                            "content_type": "movie",
                            "name": "Keep me",
                        },
                    ],
                )
            if request.url.path.endswith("/sync_push_library"):
                pushed_items.extend(json.loads(request.content)["p_items"])
                return httpx.Response(204)
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            session, count = await nuvio.merge_library(
                "https://api.nuvio.tv",
                "old-refresh",
                1,
                additions=[
                    {
                        "content_id": "tmdb:1",
                        "content_type": "movie",
                        "name": "New title",
                        "poster": "",
                        "background": None,
                        "genres": [],
                    },
                    {"content_id": "tmdb:3", "content_type": "movie", "name": "Added"},
                ],
                removed_content_ids=set(),
            )

        self.assertEqual(session.refresh_token, "rotated-refresh")
        self.assertEqual(count, 3)
        self.assertEqual({item["content_id"] for item in pushed_items}, {"tmdb:1", "tmdb:2", "tmdb:3"})
        updated = next(item for item in pushed_items if item["content_id"] == "tmdb:1")
        self.assertEqual(updated["name"], "New title")
        self.assertEqual(updated["addon_base_url"], "https://addon.example")
        self.assertEqual(updated["poster"], "https://images.example/poster.jpg")
        self.assertEqual(updated["background"], "https://images.example/background.jpg")
        self.assertEqual(updated["genres"], ["Drama"])

    async def test_push_library_replaces_snapshot_but_preserves_playback_metadata(self) -> None:
        pushed_items: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "rotated-refresh",
                        "expires_in": 3600,
                    },
                )
            if request.url.path.endswith("/sync_pull_library"):
                return httpx.Response(
                    200,
                    json=[
                        {
                            "content_id": "tmdb:1",
                            "content_type": "movie",
                            "addon_base_url": "https://addon.example",
                        },
                        {"content_id": "tmdb:2", "content_type": "movie"},
                    ],
                )
            if request.url.path.endswith("/sync_push_library"):
                pushed_items.extend(json.loads(request.content)["p_items"])
                return httpx.Response(204)
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            await nuvio.push_library(
                "https://api.nuvio.tv",
                "old-refresh",
                1,
                [{"content_id": "tmdb:1", "content_type": "movie", "name": "Only item"}],
            )

        self.assertEqual(len(pushed_items), 1)
        self.assertEqual(pushed_items[0]["content_id"], "tmdb:1")
        self.assertEqual(pushed_items[0]["addon_base_url"], "https://addon.example")


class RpcRetryTests(unittest.IsolatedAsyncioTestCase):
    """#389: a transient network/timeout failure on a Nuvio RPC call must be
    retried a couple of times instead of immediately failing the whole sync
    job, but a real error response from the server is never retried."""

    async def test_retries_a_transient_timeout_then_succeeds(self) -> None:
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if calls["count"] < 3:
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        client = _REAL_ASYNC_CLIENT(transport=transport)
        try:
            with patch.object(nuvio.asyncio, "sleep", AsyncMock()):
                result = await nuvio._rpc(client, "https://api.nuvio.tv", "token", "sync_pull_profiles")
        finally:
            await client.aclose()

        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls["count"], 3)

    async def test_gives_up_after_exhausting_retries(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        transport = httpx.MockTransport(handler)
        client = _REAL_ASYNC_CLIENT(transport=transport)
        try:
            with patch.object(nuvio.asyncio, "sleep", AsyncMock()):
                with self.assertRaises(httpx.ReadTimeout):
                    await nuvio._rpc(client, "https://api.nuvio.tv", "token", "sync_pull_profiles")
        finally:
            await client.aclose()

    async def test_a_real_error_response_is_never_retried(self) -> None:
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            return httpx.Response(400, json={"message": "bad request"})

        transport = httpx.MockTransport(handler)
        client = _REAL_ASYNC_CLIENT(transport=transport)
        try:
            with patch.object(nuvio.asyncio, "sleep", AsyncMock()):
                with self.assertRaises(nuvio.NuvioAPIError):
                    await nuvio._rpc(client, "https://api.nuvio.tv", "token", "sync_pull_profiles")
        finally:
            await client.aclose()

        self.assertEqual(calls["count"], 1)


class NuvioCollectionFanoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_collection_addition_pushes_imdb_item_to_nuvio(self) -> None:
        movie = Media(
            id=10,
            tmdb_id=1368337,
            media_type=MediaType.movie,
            title="The Odyssey",
            tmdb_data={"external_ids": {"imdb_id": "tt33764258"}},
        )
        conn = SimpleNamespace(
            id=4,
            type="nuvio",
            url="https://api.nuvio.tv",
            token="refresh-token",
            server_user_id="1",
            push_collection=True,
            push_watched=False,
            push_ratings=False,
        )
        db = SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    _Result(scalars=[movie]),
                    _Result(scalars=[conn]),
                    _Result(rows=[]),
                    _Result(rows=[(datetime(2026, 7, 19, tzinfo=timezone.utc), movie)]),
                ]
            ),
            commit=AsyncMock(),
        )

        with (
            patch(
                "routers.sync._get_effective_tmdb_key",
                AsyncMock(return_value="tmdb-token"),
            ),
            patch(
                "routers.sync._push_nuvio_library_delta",
                AsyncMock(return_value=True),
            ) as push_delta,
        ):
            await _fan_out_changes_to_other_connections(
                db,
                user_id=7,
                exclude_connection_id=None,
                new_watched_ids=set(),
                new_ratings={},
                settings=None,
                new_collected_ids={movie.id},
            )

        push_delta.assert_awaited_once()
        _, _, current_items, changed_ids = push_delta.await_args.args
        self.assertEqual(changed_ids, {"tt33764258"})
        self.assertEqual(
            current_items,
            [
                {
                    "content_id": "tt33764258",
                    "content_type": "movie",
                    "name": "The Odyssey",
                    "poster": None,
                    "poster_shape": "poster",
                    "background": None,
                    "description": None,
                    "release_info": None,
                    "imdb_rating": None,
                    "genres": [],
                    "added_at": 1784419200000,
                }
            ],
        )

    async def test_library_delta_persists_rotated_token_even_if_the_push_fails(self) -> None:
        # Regression test for the disconnect bug: merge_library refreshes the
        # session and only then pushes the merged snapshot. If that push RPC
        # fails, the connection must already hold the rotated token — it must
        # not be silently discarded along with the failed push.
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={"access_token": "access-token", "refresh_token": "new-refresh", "expires_in": 3600},
                )
            if request.url.path.endswith("/sync_pull_library"):
                return httpx.Response(200, json=[])
            if request.url.path.endswith("/sync_push_library"):
                return httpx.Response(500, json={"message": "internal error"})
            return httpx.Response(404, json={"message": "unexpected request"})

        conn = SimpleNamespace(
            id=77, url="https://api.nuvio.tv", token="old-refresh", server_user_id="2", app_key=None
        )
        db = SimpleNamespace(commit=AsyncMock(), refresh=AsyncMock())

        transport = httpx.MockTransport(handler)
        with patch.object(
            nuvio.httpx,
            "AsyncClient",
            side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
        ):
            with self.assertRaises(nuvio.NuvioAPIError):
                await _push_nuvio_library_delta(db, conn, [], {"tt1"})

        self.assertEqual(conn.token, "new-refresh")
        db.commit.assert_awaited_once()


class NuvioWatchHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinct_watch_timestamps_are_imported_idempotently(self) -> None:
        movie = Media(id=10, tmdb_id=550, media_type=MediaType.movie, title="Fight Club")
        db = SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    _Result(scalars=[movie]),
                    _Result(rows=[]),
                    _Result(),  # get_dedup_window_minutes lookup (#390)
                    # record_rewatch_progress's own Media lookup, once per new
                    # WatchEvent (2 distinct timestamps below) - no-ops since
                    # this test isn't exercising rewatch behavior.
                    _Result(),
                    _Result(),
                ]
            ),
            add=MagicMock(),
            commit=AsyncMock(),
        )
        rows = [
            {
                "content_id": "tmdb:550",
                "content_type": "movie",
                "watched_at": 1711600000000,
            },
            {
                "content_id": "tmdb:550",
                "content_type": "movie",
                "watched_at": 1711700000000,
            },
            {
                "content_id": "tmdb:550",
                "content_type": "movie",
                "watched_at": 1711700000000,
            },
        ]

        added = await _apply_nuvio_watch_history(
            db,
            user_id=7,
            rows=rows,
            show_map={},
            tmdb_ids={"tmdb:550": 550},
        )

        self.assertEqual(added, {10})
        self.assertEqual(db.add.call_count, 2)
        self.assertEqual(
            {call.args[0].watched_at for call in db.add.call_args_list},
            {
                datetime(2024, 3, 28, 4, 26, 40),
                datetime(2024, 3, 29, 8, 13, 20),
            },
        )

    async def test_rows_without_a_watched_at_are_not_imported(self) -> None:
        # Progress rows carry last_watched, not watched_at - handing one to the
        # watch-history importer (e.g. to count a nearly-finished play as
        # watched) is silently skipped unless the key is mapped first.
        movie = Media(id=10, tmdb_id=550, media_type=MediaType.movie, title="Fight Club")
        db = SimpleNamespace(
            execute=AsyncMock(side_effect=[_Result(scalars=[movie])]),
            add=MagicMock(),
            commit=AsyncMock(),
        )
        progress_shaped_row = {
            "content_id": "tmdb:550",
            "content_type": "movie",
            "position": 80_000,
            "duration": 100_000,
            "last_watched": 1711600000000,
        }

        added = await _apply_nuvio_watch_history(
            db,
            user_id=7,
            rows=[progress_shaped_row],
            show_map={},
            tmdb_ids={"tmdb:550": 550},
        )

        self.assertEqual(added, set())
        db.add.assert_not_called()

    async def test_show_level_rows_are_not_recorded_as_watches(self) -> None:
        db = SimpleNamespace(
            execute=AsyncMock(side_effect=[_Result(scalars=[])]),
            add=MagicMock(),
            commit=AsyncMock(),
        )
        row = {"content_id": "tmdb:1399", "content_type": "series", "watched_at": 1711600000000}

        added = await _apply_nuvio_watch_history(
            db, user_id=7, rows=[row], show_map={"tmdb:1399": 3}, tmdb_ids={"tmdb:1399": 1399},
        )

        self.assertEqual(added, set())
        db.add.assert_not_called()


class NuvioProgressTests(unittest.IsolatedAsyncioTestCase):
    MOVIE = Media(id=10, tmdb_id=550, media_type=MediaType.movie, title="Fight Club")
    EPISODE = Media(id=20, show_id=3, season_number=2, episode_number=4, media_type=MediaType.episode, title="Ep")

    def _db(self, *results):
        return SimpleNamespace(
            execute=AsyncMock(side_effect=list(results)),
            add=MagicMock(),
            delete=AsyncMock(),
            commit=AsyncMock(),
        )

    def _movie_row(self, position, duration=100_000, **extra):
        return {
            "content_id": "tmdb:550",
            "content_type": "movie",
            "position": position,
            "duration": duration,
            "last_watched": 1711600000000,
            **extra,
        }

    async def _apply_movie(self, db, row):
        await _apply_nuvio_progress(db, 7, [row], {}, {"tmdb:550": 550})

    async def test_partial_movie_creates_a_progress_row(self) -> None:
        db = self._db(_Result(scalars=[self.MOVIE]), _Result())

        await self._apply_movie(db, self._movie_row(position=50_000))

        saved = db.add.call_args.args[0]
        self.assertIsInstance(saved, PlaybackProgress)
        self.assertEqual((saved.user_id, saved.media_id), (7, 10))
        self.assertEqual(saved.progress_percent, 0.5)
        self.assertEqual(saved.progress_seconds, 50)
        self.assertEqual(saved.updated_at, datetime(2024, 3, 28, 4, 26, 40))
        db.commit.assert_awaited_once()

    async def test_existing_progress_row_is_updated_not_duplicated(self) -> None:
        existing = PlaybackProgress(user_id=7, media_id=10, progress_percent=0.2, progress_seconds=20)
        db = self._db(_Result(scalars=[self.MOVIE]), _Result(scalars=[existing]))

        await self._apply_movie(db, self._movie_row(position=60_000))

        db.add.assert_not_called()
        self.assertEqual(existing.progress_percent, 0.6)
        self.assertEqual(existing.progress_seconds, 60)

    async def test_progress_below_five_percent_is_not_tracked(self) -> None:
        db = self._db(_Result(scalars=[self.MOVIE]), _Result())

        await self._apply_movie(db, self._movie_row(position=4_000))

        db.add.assert_not_called()

    async def test_finished_progress_stays_tracked_for_the_scrobble_threshold(self) -> None:
        existing = PlaybackProgress(user_id=7, media_id=10, progress_percent=0.5, progress_seconds=50)
        db = self._db(_Result(scalars=[self.MOVIE]), _Result(scalars=[existing]))

        await self._apply_movie(db, self._movie_row(position=95_000))

        db.add.assert_not_called()
        db.delete.assert_not_awaited()
        self.assertEqual(existing.progress_percent, 0.95)
        self.assertEqual(existing.progress_seconds, 95)

    async def test_position_beyond_duration_is_capped_at_full_progress(self) -> None:
        db = self._db(_Result(scalars=[self.MOVIE]), _Result())

        await self._apply_movie(db, self._movie_row(position=150_000))

        self.assertEqual(db.add.call_args.args[0].progress_percent, 1.0)

    async def test_zero_duration_and_garbage_values_are_skipped(self) -> None:
        db = self._db(_Result(scalars=[self.MOVIE]), _Result())
        rows = [
            self._movie_row(position=10_000, duration=0),
            self._movie_row(position="soon"),
        ]

        await _apply_nuvio_progress(db, 7, rows, {}, {"tmdb:550": 550})

        db.add.assert_not_called()

    async def test_episode_progress_is_matched_by_show_season_and_episode(self) -> None:
        db = self._db(_Result(scalars=[self.EPISODE]), _Result())
        row = {
            "content_id": "tmdb:1399",
            "content_type": "series",
            "season": 2,
            "episode": 4,
            "position": 30_000,
            "duration": 60_000,
            "last_watched": 1711600000000,
        }

        await _apply_nuvio_progress(db, 7, [row], {"tmdb:1399": 3}, {"tmdb:1399": 1399})

        saved = db.add.call_args.args[0]
        self.assertEqual((saved.media_id, saved.progress_percent), (20, 0.5))

    async def test_rows_that_match_no_local_media_are_ignored(self) -> None:
        unknown_id = _Result(scalars=[self.MOVIE])
        db = self._db(unknown_id)
        row = self._movie_row(position=50_000, content_id="tmdb:999")

        await _apply_nuvio_progress(db, 7, [row], {}, {"tmdb:999": 999})

        db.add.assert_not_called()
        db.commit.assert_not_awaited()


class NuvioNormalizationTests(unittest.TestCase):
    def test_episode_history_maps_to_tmdb_series_and_watch_state(self) -> None:
        normalized = _normalize_nuvio_item(
            {
                "content_id": "tmdb:1396",
                "content_type": "series",
                "title": "Pilot",
                "season": 1,
                "episode": 1,
                "watched_at": 1711600000000,
            },
            profile_id=3,
            watched=True,
        )

        self.assertIsNotNone(normalized)
        media_type, item = normalized
        self.assertEqual(media_type, MediaType.episode)
        self.assertEqual(item["Id"], "3:tmdb:1396:s1e1")
        self.assertEqual(item["SeriesId"], "tmdb:1396")
        self.assertEqual(item["ProviderIds"], {})
        self.assertEqual(item["UserData"]["Played"], True)
        self.assertEqual(item["UserData"]["PlayCount"], 1)
        self.assertIsNotNone(item["UserData"]["LastPlayedDate"])

    def test_series_library_item_uses_canonical_show_artwork(self) -> None:
        media = Media(
            id=20,
            tmdb_id=4607,
            media_type=MediaType.series,
            title="Lost : Les Disparus",
            poster_path="",
            backdrop_path="",
        )
        show = Show(
            id=5,
            tmdb_id=4607,
            title="Lost",
            poster_path="https://image.tmdb.org/t/p/w500/poster.jpg",
            backdrop_path="https://image.tmdb.org/t/p/w1280/background.jpg",
            overview="A mysterious island.",
            first_air_date="2004-09-22",
            tmdb_rating=8.0,
            tmdb_data={
                "genres": [{"name": "Drama"}],
                "external_ids": {"imdb_id": "tt0411008"},
            },
        )

        item = _nuvio_library_item(
            media,
            datetime(2026, 7, 19, tzinfo=timezone.utc),
            show,
        )

        self.assertIsNotNone(item)
        self.assertEqual(item["content_id"], "tt0411008")
        self.assertEqual(item["name"], "Lost : Les Disparus")
        self.assertEqual(item["poster"], show.poster_path)
        self.assertEqual(item["background"], show.backdrop_path)
        self.assertEqual(item["description"], show.overview)
        self.assertEqual(item["release_info"], "2004")
        self.assertEqual(item["imdb_rating"], 8.0)
        self.assertEqual(item["genres"], ["Drama"])


    def test_imdb_content_uses_resolved_tmdb_id(self) -> None:
        normalized = _normalize_nuvio_item(
            {
                "content_id": "tt0411008",
                "content_type": "series",
                "name": "Lost",
            },
            profile_id=1,
            tmdb_id=4607,
        )

        self.assertIsNotNone(normalized)
        media_type, item = normalized
        self.assertEqual(media_type, MediaType.series)
        self.assertEqual(item["Id"], "1:tt0411008")
        self.assertEqual(item["ProviderIds"], {"Tmdb": "4607"})

    def test_unsupported_content_identifier_is_skipped(self) -> None:
        self.assertIsNone(
            _normalize_nuvio_item(
                {"content_id": "imdb:tt0137523", "content_type": "movie"},
                profile_id=1,
            )
        )

    def test_progress_payload_maps_movies_and_episodes(self) -> None:
        updated_at = datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc)
        progress = PlaybackProgress(
            user_id=1,
            media_id=10,
            progress_seconds=1800,
            progress_percent=0.25,
            updated_at=updated_at,
        )
        movie = Media(
            id=10,
            tmdb_id=550,
            media_type=MediaType.movie,
            title="Fight Club",
            runtime=120,
            tmdb_data={"external_ids": {"imdb_id": "tt0137523"}},
        )
        self.assertEqual(
            _nuvio_progress_item(progress, movie),
            {
                "content_id": "tt0137523",
                "content_type": "movie",
                "video_id": "tt0137523",
                "position": 1800000,
                "duration": 7200000,
                "last_watched": int(updated_at.timestamp() * 1000),
            },
        )

        episode = Media(
            id=11,
            media_type=MediaType.episode,
            title="Pilot",
            show_id=5,
            season_number=1,
            episode_number=1,
        )
        show = Show(
            id=5,
            tmdb_id=1396,
            title="Breaking Bad",
            tmdb_data={"external_ids": {"imdb_id": "tt0903747"}},
        )
        self.assertEqual(
            _nuvio_progress_item(progress, episode, show),
            {
                "content_id": "tt0903747",
                "content_type": "series",
                "video_id": "tt0903747:1:1",
                "season": 1,
                "episode": 1,
                "position": 1800000,
                "duration": 7200000,
                "last_watched": int(updated_at.timestamp() * 1000),
            },
        )

    def test_watched_payload_uses_bare_imdb_ids(self) -> None:
        watched_at = datetime(2026, 7, 14, 12, 0, tzinfo=timezone.utc)
        movie = Media(
            id=10,
            tmdb_id=550,
            media_type=MediaType.movie,
            title="Fight Club",
            tmdb_data={"external_ids": {"imdb_id": "tt0137523"}},
        )
        self.assertEqual(
            _nuvio_watched_item(movie, watched_at),
            {
                "content_id": "tt0137523",
                "content_type": "movie",
                "title": "Fight Club",
                "watched_at": int(watched_at.timestamp() * 1000),
            },
        )

        episode = Media(
            id=11,
            media_type=MediaType.episode,
            title="It's All Good",
            show_id=5,
            season_number=3,
            episode_number=2,
        )
        show = Show(
            id=5,
            tmdb_id=125988,
            title="Silo",
            tmdb_data={"external_ids": {"imdb_id": "tt14688458"}},
        )
        self.assertEqual(
            _nuvio_watched_item(episode, watched_at, show),
            {
                "content_id": "tt14688458",
                "content_type": "series",
                "title": "It's All Good",
                "season": 3,
                "episode": 2,
                "watched_at": int(watched_at.timestamp() * 1000),
            },
        )

        tmdb_only_movie = Media(
            id=12,
            tmdb_id=550,
            media_type=MediaType.movie,
            title="Fight Club",
        )
        self.assertIsNone(_nuvio_watched_item(tmdb_only_movie, watched_at))


class NuvioFullPushTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_push_merges_instead_of_replacing_remote_library(self) -> None:
        """Regression test: a scheduled/full push only knows the current local
        library, not what changed since last time, so it must never drop a
        remote-only item it can't account for — only the real-time delta push
        (on an actual local removal) may do that."""
        conn = SimpleNamespace(
            id=4,
            user_id=7,
            type="nuvio",
            url="https://api.nuvio.tv",
            token="old-refresh",
            server_user_id="1",
            app_key=None,
            push_collection=True,
            push_watched=False,
            push_playback=False,
        )
        user_settings = SimpleNamespace(tmdb_api_key="tmdb-key")

        db = SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    _Result(scalars=[99]),  # SyncJob status=running update (job was pending)
                    _Result(scalars=[conn]),  # conn_result
                    _Result(scalars=[user_settings]),  # settings_result
                    None,  # SyncJob total_items update
                    None,  # SyncJob status=completed update
                ]
            ),
            commit=AsyncMock(),
            refresh=AsyncMock(),
        )

        pushed_items: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/auth/v1/token":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "rotated-refresh",
                        "expires_in": 3600,
                    },
                )
            if request.url.path.endswith("/sync_pull_library"):
                return httpx.Response(
                    200,
                    json=[
                        {"content_id": "tmdb:1", "content_type": "movie", "name": "Local movie"},
                        {"content_id": "tt9999999", "content_type": "movie", "name": "Added on Nuvio directly"},
                    ],
                )
            if request.url.path.endswith("/sync_push_library"):
                pushed_items.extend(json.loads(request.content)["p_items"])
                return httpx.Response(204)
            return httpx.Response(404, json={"message": "unexpected request"})

        transport = httpx.MockTransport(handler)

        with (
            patch(
                "routers.sync.async_sessionmaker",
                lambda *args, **kwargs: (lambda: _SessionCM(db)),
            ),
            patch(
                "routers.sync._build_nuvio_library_items",
                AsyncMock(return_value=[
                    {"content_id": "tmdb:1", "content_type": "movie", "name": "Local movie"},
                ]),
            ),
            patch.object(
                nuvio.httpx,
                "AsyncClient",
                side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
            ),
        ):
            await _run_full_push(user_id=7, connection_id=4, job_id=99)

        # The remote-only item ("tt9999999", never known locally) must survive
        # the push alongside the locally-known item, instead of being wiped by
        # a hard snapshot replace.
        self.assertEqual(
            {item["content_id"] for item in pushed_items},
            {"tmdb:1", "tt9999999"},
        )


if __name__ == "__main__":
    unittest.main()
