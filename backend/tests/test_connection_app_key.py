"""Per-connection app (anon) key for self-hosted Nuvio / ARVIO backends (#414).

A self-hosted Supabase backend only accepts its own anon key. The key stored
on a connection must reach every request made for that connection - sign-in,
token refresh, profile lookup, pull, push - and fall back to the env var, then
the official key, when the connection has none. It must never be echoed back.
"""

import os
import unittest
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import schemas
from core import arvio, nuvio
from models.base import Base, MediaType
from models.connections import MediaServerConnection
from models.media import Media
from routers import auth as auth_router
from routers import history
from routers import sync

_REAL_ASYNC_CLIENT = httpx.AsyncClient

NUVIO_URL = "https://nuvio.example.com"
ARVIO_URL = "https://arvio.example.com/.netlify/functions"
_SESSION = {"access_token": "access", "refresh_token": "new-refresh", "expires_in": 3600}


def _nuvio_handler(seen: list[tuple[str, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("apikey", "")))
        if request.url.path == "/auth/v1/token":
            return httpx.Response(200, json=_SESSION)
        if request.url.path.endswith("/sync_pull_profiles"):
            return httpx.Response(200, json=[{"profile_index": 2, "name": "Main"}])
        if "/rest/v1/rpc/sync_pull_" in request.url.path:
            return httpx.Response(200, json=[])
        return httpx.Response(204)

    return handler


def _arvio_handler(seen: list[tuple[str, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("apikey", "")))
        if request.url.path.endswith(("/auth-login", "/auth-refresh")):
            return httpx.Response(200, json=_SESSION)
        return httpx.Response(200, json={"payload": {"profiles": [{"id": "p1", "name": "Alice"}]}})

    return handler


@contextmanager
def _mock_http(handler):
    transport = httpx.MockTransport(handler)
    with patch.object(
        httpx,
        "AsyncClient",
        side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(transport=transport, **kwargs),
    ):
        yield


def _keys(seen: list[tuple[str, str]]) -> set[str]:
    return {key for _, key in seen}


# ── core clients ───────────────────────────────────────────────────────────────


class NuvioClientAppKeyTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_key_wins_over_env_for_refresh_and_every_pull_rpc(self) -> None:
        seen: list[tuple[str, str]] = []
        with patch.dict(os.environ, {"NUVIO_APP_ANON_KEY": "env-key"}), _mock_http(_nuvio_handler(seen)):
            await nuvio.pull_sync_data(NUVIO_URL, "old-refresh", 2, api_key="conn-key")

        paths = {path for path, _ in seen}
        self.assertIn("/auth/v1/token", paths)
        self.assertIn("/rest/v1/rpc/sync_pull_library", paths)
        self.assertIn("/rest/v1/rpc/sync_pull_watched_items", paths)
        self.assertIn("/rest/v1/rpc/sync_pull_watch_progress", paths)
        self.assertEqual(_keys(seen), {"conn-key"})

    async def test_without_connection_key_the_env_key_is_used(self) -> None:
        seen: list[tuple[str, str]] = []
        with patch.dict(os.environ, {"NUVIO_APP_ANON_KEY": "env-key"}), _mock_http(_nuvio_handler(seen)):
            await nuvio.validate_connection(NUVIO_URL, "old-refresh", 2, api_key=None)

        self.assertEqual(_keys(seen), {"env-key"})

    async def test_without_connection_key_or_env_the_official_key_is_used(self) -> None:
        seen: list[tuple[str, str]] = []
        env = {k: v for k, v in os.environ.items() if k != "NUVIO_APP_ANON_KEY"}
        with patch.dict(os.environ, env, clear=True), _mock_http(_nuvio_handler(seen)):
            await nuvio.validate_connection(NUVIO_URL, "old-refresh", 2, api_key=None)

        self.assertEqual(_keys(seen), {nuvio.DEFAULT_APP_ANON_KEY})

    async def test_sign_in_and_every_push_path_send_the_connection_key(self) -> None:
        item = {"content_id": "tt1", "content_type": "movie"}
        calls = {
            "authenticate": lambda: nuvio.authenticate(NUVIO_URL, "a@b.c", "pw", api_key="conn-key"),
            "push_library": lambda: nuvio.push_library(NUVIO_URL, "r", 2, [item], api_key="conn-key"),
            "merge_library": lambda: nuvio.merge_library(
                NUVIO_URL, "r", 2, additions=[item], removed_content_ids=set(), api_key="conn-key"
            ),
            "push_watched_items": lambda: nuvio.push_watched_items(NUVIO_URL, "r", 2, [item], api_key="conn-key"),
            "push_watch_progress": lambda: nuvio.push_watch_progress(NUVIO_URL, "r", 2, [item], api_key="conn-key"),
            "push_sync_items": lambda: nuvio.push_sync_items(NUVIO_URL, "r", 2, [item], [item], api_key="conn-key"),
            "delete_watched_items": lambda: nuvio.delete_watched_items(
                NUVIO_URL, "r", 2, [{"content_id": "tt1"}], api_key="conn-key"
            ),
        }
        for name, call in calls.items():
            with self.subTest(name):
                seen: list[tuple[str, str]] = []
                with patch.dict(os.environ, {"NUVIO_APP_ANON_KEY": "env-key"}), _mock_http(_nuvio_handler(seen)):
                    await call()
                self.assertTrue(any("/rest/v1/rpc/" in path for path, _ in seen))
                self.assertEqual(_keys(seen), {"conn-key"})


# ── stored key reaches every call path after connecting ───────────────────────


class _Result:
    def __init__(self, item=None):
        self.item = item

    def scalar_one_or_none(self):
        return self.item

    def scalars(self):
        return self

    def first(self):
        if isinstance(self.item, list):
            return self.item[0] if self.item else None
        return self.item

    def all(self):
        if isinstance(self.item, list):
            return self.item
        return [] if self.item is None else [self.item]


class _FakeDB:
    """Answers queries in order; once the queue is empty, with `default`."""

    def __init__(self, results=(), default=None):
        self.results = list(results)
        self.default = default
        self.added = []
        self.commit = AsyncMock()
        self.refresh = AsyncMock()
        self.rollback = AsyncMock()

    async def execute(self, stmt):
        if self.results:
            return _Result(self.results.pop(0))
        return _Result(self.default)

    def add(self, obj):
        self.added.append(obj)


class _SessionCM:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc_info):
        return False


def _conn(conn_type: str, app_key: str | None = "conn-key", **extra) -> MediaServerConnection:
    values = dict(
        id=4,
        user_id=7,
        type=conn_type,
        name=conn_type,
        url=NUVIO_URL if conn_type == "nuvio" else ARVIO_URL,
        token="old-refresh",
        server_user_id="2" if conn_type == "nuvio" else "p1",
        app_key=app_key,
        push_collection=False,
        push_watched=False,
        push_playback=False,
        push_ratings=False,
        sync_collection=True,
        sync_watched=True,
        sync_ratings=False,
        sync_playback=True,
        ignore_unmatched=False,
        watchlist_to_radarr=False,
        watchlist_to_sonarr=False,
        watchlist_all_users=False,
        plex_sync_watchlist=False,
        plex_push_watchlist=False,
        scrobble_percent=90,
        created_at=datetime(2026, 1, 1),
    )
    values.update(extra)
    return MediaServerConnection(**values)


class StoredKeyCallPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_nuvio_sync_pull_uses_the_stored_key(self) -> None:
        conn = _conn("nuvio")
        db = _FakeDB(default=conn)
        pull = AsyncMock(side_effect=RuntimeError("stop after the call"))
        with (
            patch.object(sync, "async_sessionmaker", lambda *a, **k: (lambda: _SessionCM(db))),
            patch.object(sync, "_mark_job_running_unless_cancelled", AsyncMock(return_value=True)),
            patch.object(sync, "_get_effective_tmdb_key", AsyncMock(return_value="tmdb")),
            patch.object(sync.nuvio, "pull_sync_data", pull),
        ):
            await sync._run_nuvio_sync(7, 99, 0, 0, connection_id=4)

        self.assertEqual(pull.await_args.kwargs["api_key"], "conn-key")

    async def test_arvio_sync_profile_lookup_and_pull_use_the_stored_key(self) -> None:
        conn = _conn("arvio", server_user_id=None)
        db = _FakeDB(default=conn)
        session = arvio.ArvioSession("access", "new-refresh", 3600)
        validate = AsyncMock(return_value=(session, [{"id": "p1", "name": "Alice"}]))
        pull = AsyncMock(side_effect=RuntimeError("stop after the call"))
        with (
            patch.object(sync, "async_sessionmaker", lambda *a, **k: (lambda: _SessionCM(db))),
            patch.object(sync, "_mark_job_running_unless_cancelled", AsyncMock(return_value=True)),
            patch.object(sync, "_get_effective_tmdb_key", AsyncMock(return_value="tmdb")),
            patch.object(sync.arvio, "validate_connection", validate),
            patch.object(sync.arvio, "pull_sync_data", pull),
        ):
            await sync._run_arvio_sync(7, 99, 0, 0, connection_id=4)

        self.assertEqual(validate.await_args.kwargs["api_key"], "conn-key")
        self.assertEqual(pull.await_args.kwargs["api_key"], "conn-key")

    async def test_arvio_sync_refresh_sends_the_stored_key_over_the_wire(self) -> None:
        # End to end through core/arvio.py: before #414 the stored key never
        # existed, so the refresh fell back to the env/official key and a
        # self-hosted connection broke on its first sync.
        conn = _conn("arvio")
        db = _FakeDB(default=conn)
        seen: list[tuple[str, str]] = []
        with (
            patch.object(sync, "async_sessionmaker", lambda *a, **k: (lambda: _SessionCM(db))),
            patch.object(sync, "_mark_job_running_unless_cancelled", AsyncMock(return_value=True)),
            patch.object(sync, "_get_effective_tmdb_key", AsyncMock(return_value="tmdb")),
            patch.dict(os.environ, {"ARVIO_APP_ANON_KEY": "env-key"}),
            _mock_http(_arvio_handler(seen)),
        ):
            await sync._run_arvio_sync(7, 99, 0, 0, connection_id=4)

        self.assertTrue(any(path.endswith("/auth-refresh") for path, _ in seen))
        self.assertEqual(_keys(seen), {"conn-key"})

    async def test_nuvio_library_delta_push_uses_the_stored_key(self) -> None:
        conn = _conn("nuvio")
        db = _FakeDB()
        merge = AsyncMock(return_value=(None, 0))
        with patch.object(sync.nuvio, "merge_library", merge):
            await sync._push_nuvio_library_delta(db, conn, [], {"tt1"})

        self.assertEqual(merge.await_args.kwargs["api_key"], "conn-key")

    async def test_nuvio_watched_fan_out_uses_the_stored_key(self) -> None:
        movie = Media(id=10, tmdb_id=603, media_type=MediaType.movie, title="The Matrix")
        conn = _conn("nuvio", push_watched=True)
        db = _FakeDB([[movie], [conn], []])
        push = AsyncMock()
        with (
            patch.object(sync, "_get_effective_tmdb_key", AsyncMock(return_value="tmdb")),
            patch.object(sync, "_latest_watched_at", AsyncMock(return_value={})),
            patch.object(
                sync,
                "_build_nuvio_watched_items",
                AsyncMock(return_value=[{"content_id": "tt0133093", "content_type": "movie"}]),
            ),
            patch.object(sync.nuvio, "push_watched_items", push),
        ):
            await sync._fan_out_changes_to_other_connections(
                db,
                user_id=7,
                exclude_connection_id=None,
                new_watched_ids={movie.id},
                new_ratings={},
                settings=None,
            )

        push.assert_awaited_once()
        self.assertEqual(push.await_args.kwargs["api_key"], "conn-key")

    async def test_nuvio_full_push_uses_the_stored_key(self) -> None:
        conn = _conn("nuvio", push_collection=True, push_playback=True)
        db = _FakeDB([99, conn, SimpleNamespace(tmdb_api_key="tmdb")])
        merge = AsyncMock(return_value=(None, 1))
        push = AsyncMock()
        item = {"content_id": "tt1", "content_type": "movie"}
        with (
            patch.object(sync, "async_sessionmaker", lambda *a, **k: (lambda: _SessionCM(db))),
            patch.object(sync, "_build_nuvio_library_items", AsyncMock(return_value=[item])),
            patch.object(sync, "_build_nuvio_progress_items", AsyncMock(return_value=[item])),
            patch.object(sync.nuvio, "merge_library", merge),
            patch.object(sync.nuvio, "push_sync_items", push),
        ):
            await sync._run_full_push(user_id=7, connection_id=4, job_id=99)

        self.assertEqual(merge.await_args.kwargs["api_key"], "conn-key")
        self.assertEqual(push.await_args.kwargs["api_key"], "conn-key")

    async def test_history_mark_and_unmark_use_the_stored_key(self) -> None:
        movie = Media(id=10, tmdb_id=603, media_type=MediaType.movie, title="The Matrix")
        for watched, target in ((True, "push_watched_items"), (False, "delete_watched_items")):
            with self.subTest(watched=watched):
                conn = _conn("nuvio", push_watched=True)
                # connections, settings, collection files, media
                db = _FakeDB([[conn], None, [], [movie]])
                call = AsyncMock()
                with (
                    patch.object(history, "get_user_tmdb_key", AsyncMock(return_value="tmdb")),
                    patch.object(sync, "_ensure_nuvio_imdb_ids", AsyncMock()),
                    patch.object(
                        sync,
                        "_nuvio_watched_item",
                        lambda *a, **k: {"content_id": "tt0133093", "content_type": "movie"},
                    ),
                    patch.object(history.nuvio_client, target, call),
                ):
                    await history._push_watch_state(
                        db, user_id=7, media_ids=[10], watched=watched, watched_at_by_media={10: None}
                    )

                call.assert_awaited_once()
                self.assertEqual(call.await_args.kwargs["api_key"], "conn-key")

    async def test_connection_status_check_uses_the_stored_key(self) -> None:
        nuvio_conn = _conn("nuvio")
        arvio_conn = _conn("arvio", id=5)
        db = _FakeDB([None, [nuvio_conn, arvio_conn]])
        nuvio_validate = AsyncMock(
            return_value=(nuvio.NuvioSession("a", "n-refresh", 3600), [{"profile_index": 2, "name": "Main"}])
        )
        arvio_validate = AsyncMock(
            return_value=(arvio.ArvioSession("a", "a-refresh", 3600), [{"id": "p1", "name": "Alice"}])
        )
        with patch.object(nuvio, "validate_connection", nuvio_validate), patch.object(
            arvio, "validate_connection", arvio_validate
        ):
            result = await auth_router.get_connection_status(db=db, current_user=SimpleNamespace(id=7))

        self.assertEqual(nuvio_validate.await_args.kwargs["api_key"], "conn-key")
        self.assertEqual(arvio_validate.await_args.kwargs["api_key"], "conn-key")
        self.assertTrue(all(entry["connected"] for entry in result["connections"]))


# ── storing, changing, clearing, never echoing ────────────────────────────────


class ConnectionCrudAppKeyTests(unittest.IsolatedAsyncioTestCase):
    async def _create(self, conn_type: str, app_key):
        body = schemas.MediaServerConnectionCreate(
            type=conn_type,
            name="Self-hosted",
            url=NUVIO_URL if conn_type == "nuvio" else ARVIO_URL,
            token="refresh",
            server_user_id="2" if conn_type == "nuvio" else "p1",
            app_key=app_key,
        )
        db = _FakeDB()
        nuvio_validate = AsyncMock(
            return_value=(nuvio.NuvioSession("a", "n-refresh", 3600), [{"profile_index": 2, "name": "Main"}])
        )
        arvio_validate = AsyncMock(
            return_value=(arvio.ArvioSession("a", "a-refresh", 3600), [{"id": "p1", "name": "Alice"}])
        )
        with (
            patch.object(auth_router, "validate_service_url", AsyncMock(side_effect=lambda url, _label: url)),
            patch.object(nuvio, "validate_connection", nuvio_validate),
            patch.object(arvio, "validate_connection", arvio_validate),
        ):
            await auth_router.create_connection(body=body, db=db, current_user=SimpleNamespace(id=7))
        validate = nuvio_validate if conn_type == "nuvio" else arvio_validate
        return db.added[0], validate

    async def test_create_nuvio_stores_the_key_and_validates_with_it(self) -> None:
        conn, validate = await self._create("nuvio", "  conn-key  ")
        self.assertEqual(conn.app_key, "conn-key")
        self.assertEqual(validate.await_args.kwargs["api_key"], "conn-key")

    async def test_create_arvio_stores_the_key_and_validates_with_it(self) -> None:
        conn, validate = await self._create("arvio", "conn-key")
        self.assertEqual(conn.app_key, "conn-key")
        self.assertEqual(validate.await_args.kwargs["api_key"], "conn-key")

    async def test_create_with_a_blank_key_stores_none(self) -> None:
        conn, validate = await self._create("nuvio", "   ")
        self.assertIsNone(conn.app_key)
        self.assertIsNone(validate.await_args.kwargs["api_key"])

    async def test_create_ignores_a_key_for_other_connection_types(self) -> None:
        body = schemas.MediaServerConnectionCreate(
            type="jellyfin", name="J", url="http://jf.local", token="t", server_user_id="u", app_key="conn-key"
        )
        db = _FakeDB()
        with patch.object(auth_router, "validate_service_url", AsyncMock(side_effect=lambda url, _label: url)):
            await auth_router.create_connection(body=body, db=db, current_user=SimpleNamespace(id=7))
        self.assertIsNone(db.added[0].app_key)

    async def _update(self, conn, **fields):
        body = schemas.MediaServerConnectionUpdate(**fields)
        validate = AsyncMock(
            return_value=(nuvio.NuvioSession("a", "n-refresh", 3600), [{"profile_index": 2, "name": "Main"}])
        )
        with patch.object(nuvio, "validate_connection", validate):
            await auth_router.update_connection(
                connection_id=conn.id, body=body, db=_FakeDB(default=conn), current_user=SimpleNamespace(id=7)
            )
        return validate

    async def test_update_replaces_the_key_and_validates_with_the_new_one(self) -> None:
        conn = _conn("nuvio", app_key="old-key")
        validate = await self._update(conn, app_key="new-key")
        self.assertEqual(conn.app_key, "new-key")
        self.assertEqual(validate.await_args.kwargs["api_key"], "new-key")

    async def test_update_without_the_field_keeps_and_uses_the_stored_key(self) -> None:
        conn = _conn("nuvio", app_key="old-key")
        validate = await self._update(conn, name="Renamed")
        self.assertEqual(conn.app_key, "old-key")
        self.assertEqual(validate.await_args.kwargs["api_key"], "old-key")

    async def test_update_with_empty_or_null_clears_the_key(self) -> None:
        for value in ("", None):
            with self.subTest(value=value):
                conn = _conn("nuvio", app_key="old-key")
                validate = await self._update(conn, app_key=value)
                self.assertIsNone(conn.app_key)
                self.assertIsNone(validate.await_args.kwargs["api_key"])

    async def test_update_changes_and_clears_an_arvio_key(self) -> None:
        conn = _conn("arvio", app_key="old-key")
        await self._update(conn, app_key="new-key")
        self.assertEqual(conn.app_key, "new-key")
        await self._update(conn, app_key="")
        self.assertIsNone(conn.app_key)

    async def test_update_ignores_a_key_for_other_connection_types(self) -> None:
        conn = _conn("jellyfin", app_key=None)
        await self._update(conn, app_key="conn-key")
        self.assertIsNone(conn.app_key)

    def test_response_reports_has_app_key_but_never_the_key(self) -> None:
        for conn_type in ("nuvio", "arvio"):
            with self.subTest(conn_type):
                response = schemas.MediaServerConnectionResponse.model_validate(_conn(conn_type, app_key="secret-key"))
                self.assertTrue(response.has_app_key)
                self.assertNotIn("app_key", response.model_dump())
                self.assertNotIn("secret-key", response.model_dump_json())
        self.assertFalse(schemas.MediaServerConnectionResponse.model_validate(_conn("nuvio", app_key=None)).has_app_key)


# ── sign-in and test endpoints ─────────────────────────────────────────────────


class LoginAndTestAppKeyTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, endpoint: str, *, app_key=None, connection_id=None, stored=None):
        is_nuvio = "nuvio" in endpoint
        if endpoint.startswith("login"):
            body_cls = schemas.NuvioLoginRequest if is_nuvio else schemas.ArvioLoginRequest
            body = body_cls(email="a@example.com", password="pw", url=NUVIO_URL, app_key=app_key, connection_id=connection_id)
        else:
            body_cls = schemas.NuvioConnectionTestRequest if is_nuvio else schemas.ArvioConnectionTestRequest
            body = body_cls(url=NUVIO_URL, token="refresh", profile_id=2 if is_nuvio else "p1",
                            app_key=app_key, connection_id=connection_id)
        nuvio_profiles = [{"profile_index": 2, "name": "Main"}]
        target = AsyncMock(return_value=(nuvio.NuvioSession("a", "r", 3600), nuvio_profiles))
        module = nuvio if is_nuvio else arvio
        name = "authenticate" if endpoint.startswith("login") else "validate_connection"
        db = _FakeDB([stored])
        with (
            patch.object(auth_router, "validate_service_url", AsyncMock(side_effect=lambda url, _label: url)),
            patch.object(module, name, target),
        ):
            await getattr(auth_router, endpoint)(body=body, db=db, current_user=SimpleNamespace(id=7))
        return target.await_args.kwargs["api_key"]

    async def test_typed_key_is_used(self) -> None:
        for endpoint in ("login_nuvio", "test_nuvio", "login_arvio", "test_arvio"):
            with self.subTest(endpoint):
                self.assertEqual(await self._call(endpoint, app_key=" typed-key ", connection_id=4, stored="stored-key"), "typed-key")

    async def test_existing_connection_key_is_used_when_none_is_typed(self) -> None:
        for endpoint in ("login_nuvio", "test_nuvio", "login_arvio", "test_arvio"):
            with self.subTest(endpoint):
                self.assertEqual(await self._call(endpoint, connection_id=4, stored="stored-key"), "stored-key")

    async def test_no_key_falls_back_to_the_client_default(self) -> None:
        for endpoint in ("login_nuvio", "test_nuvio", "login_arvio", "test_arvio"):
            with self.subTest(endpoint):
                self.assertIsNone(await self._call(endpoint))


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class StoredKeyOwnershipTests(unittest.IsolatedAsyncioTestCase):
    """connection_id may only reach the caller's own connection of the same
    provider - checked against a real (SQLite) query, not a fake."""

    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[MediaServerConnection.__table__]))
        self.db = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.db.add_all([
            _conn("nuvio", id=4, user_id=7, app_key="mine"),
            _conn("nuvio", id=5, user_id=8, app_key="someone-elses"),
            _conn("arvio", id=6, user_id=7, app_key="my-arvio-key"),
        ])
        await self.db.commit()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    async def test_own_connection_of_the_same_type(self) -> None:
        self.assertEqual(await auth_router._request_app_key(self.db, 7, "nuvio", None, 4), "mine")

    async def test_another_users_connection_is_not_used(self) -> None:
        self.assertIsNone(await auth_router._request_app_key(self.db, 7, "nuvio", None, 5))

    async def test_a_connection_of_another_provider_is_not_used(self) -> None:
        self.assertIsNone(await auth_router._request_app_key(self.db, 7, "nuvio", None, 6))


class AppKeyLengthTests(unittest.TestCase):
    """The column holds 1000 characters; longer input must be a 422, not a
    PostgreSQL error (500)."""

    def test_every_request_schema_rejects_an_overlong_key(self) -> None:
        too_long = "k" * 1001
        builders = {
            "create": lambda v: schemas.MediaServerConnectionCreate(type="nuvio", name="n", url="u", token="t", **v),
            "update": lambda v: schemas.MediaServerConnectionUpdate(**v),
            "nuvio-login": lambda v: schemas.NuvioLoginRequest(email="a@example.com", password="p", **v),
            "test-nuvio": lambda v: schemas.NuvioConnectionTestRequest(url="u", token="t", profile_id=1, **v),
            "arvio-login": lambda v: schemas.ArvioLoginRequest(email="a@example.com", password="p", **v),
            "test-arvio": lambda v: schemas.ArvioConnectionTestRequest(url="u", token="t", profile_id="p", **v),
        }
        field = "app" + "_key"
        for name, build in builders.items():
            with self.subTest(name):
                build({field: "k" * 1000})
                with self.assertRaises(ValidationError):
                    build({field: too_long})


if __name__ == "__main__":
    unittest.main()
