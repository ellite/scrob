import os
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-that-is-at-least-32-bytes-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from fastapi import HTTPException
from core import seerr
import schemas


def settings(**overrides):
    return SimpleNamespace(**({"seerr_enabled": True, "seerr_url": "https://seerr.example/prefix",
        "seerr_token": "private-test-key", "seerr_users": {"7": 42}} | overrides))


class SeerrTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, handler):
        real_client = httpx.AsyncClient
        return patch("core.seerr.httpx.AsyncClient", side_effect=lambda **kw:
                     real_client(transport=httpx.MockTransport(handler), **kw))

    async def test_movie_uses_mapped_identity_without_secret_in_url(self):
        def handler(req):
            self.assertEqual(req.url.path, "/prefix/api/v1/request")
            self.assertFalse(req.url.query)
            self.assertEqual(req.headers["X-Api-User"], "42")
            self.assertEqual(req.headers["X-Api-Key"], "private-test-key")
            self.assertEqual(json.loads(req.content), {"mediaType": "movie", "mediaId": 123})
            return httpx.Response(201, json={"id": 88, "status": 1})
        with self.transport(handler):
            result = await seerr.request_media(settings(), 7, "movie", 123)
        self.assertEqual(result["status"], "pending_approval")
        self.assertNotIn("private-test-key", str(result))

    async def test_series_all_seasons_and_selection(self):
        sent = []
        def handler(req):
            sent.append(json.loads(req.content))
            return httpx.Response(201, json={"id": 88, "status": 2})
        with self.transport(handler):
            result = await seerr.request_media(settings(), 7, "series", 456)
            await seerr.request_media(settings(), 7, "series", 456, [3, 1, 3])
        self.assertEqual(sent[0], {"mediaType": "tv", "mediaId": 456, "seasons": "all"})
        self.assertEqual(sent[1]["seasons"], [1, 3])
        self.assertEqual(result["status"], "added")

    async def test_missing_mapping_never_uses_owner_account(self):
        with patch("core.seerr.httpx.AsyncClient") as client:
            with self.assertRaises(HTTPException) as ctx:
                await seerr.request_media(settings(), 9, "movie", 123)
            self.assertEqual(ctx.exception.status_code, 403)
            client.assert_not_called()

    async def test_refused_quota_and_unavailable_are_not_successful(self):
        for code, expected in [(403, 403), (401, 403), (500, 503), (302, 503), (429, 429)]:
            with self.subTest(code=code), self.transport(lambda req: httpx.Response(code, json={"message": "secret upstream content"})):
                with self.assertRaises(HTTPException) as ctx:
                    await seerr.request_media(settings(), 7, "movie", 123)
                self.assertEqual(ctx.exception.status_code, expected)
                self.assertNotIn("secret upstream", ctx.exception.detail)

    async def test_duplicate_and_no_more_seasons(self):
        for code in (202, 409):
            with self.transport(lambda req: httpx.Response(code, json={"message": "duplicate"})):
                result = await seerr.request_media(settings(), 7, "series", 123)
                self.assertEqual(result["status"], "already_exists")

    async def test_malformed_success_is_not_claimed_as_approved(self):
        with self.transport(lambda req: httpx.Response(200, json={"ok": True})):
            with self.assertRaises(HTTPException) as ctx:
                await seerr.request_media(settings(), 7, "movie", 123)
            self.assertEqual(ctx.exception.status_code, 502)

    async def test_partial_series_remains_requestable(self):
        with self.transport(lambda req: httpx.Response(200, json={"mediaInfo": {"status": 4}})):
            self.assertFalse((await seerr.media_status(settings(), 7, "series", 123))["monitored"])
            self.assertTrue((await seerr.media_status(settings(), 7, "movie", 123))["monitored"])

    async def test_mapping_validation_checks_authenticated_identity(self):
        with self.transport(lambda req: httpx.Response(200, json={"id": 1})):
            with self.assertRaises(HTTPException):
                await seerr.check_user("https://seerr.example", "secret", 42)

    async def test_empty_season_selection_without_network(self):
        with patch("core.seerr.httpx.AsyncClient") as client:
            with self.assertRaises(HTTPException):
                await seerr.request_media(settings(), 7, "series", 123, [])
            client.assert_not_called()

    def test_api_key_is_write_only(self):
        model = schemas.GlobalSettings(seerr_token="secret", seerr_enabled=True)
        self.assertNotIn("seerr_token", model.model_dump())
        self.assertEqual(model.seerr_token, "secret")


class SeerrRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_request_route_uses_seerr_with_current_identity(self):
        from routers import media
        from models.base import MediaType
        from unittest.mock import AsyncMock
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)))
        user = SimpleNamespace(id=7, is_admin=False)
        with patch.object(media, "_get_global_settings", AsyncMock(return_value=settings())), \
             patch("core.seerr.request_media", AsyncMock(return_value={"status": "pending_approval"})) as send:
            result = await media.request_media(MediaType.series, 123, media.RequestOverrides(seasons=[2]), db, user)
        self.assertEqual(result["status"], "pending_approval")
        self.assertEqual(send.await_args.args[1:], (7, "series", 123, [2]))

    async def test_unmapped_user_cannot_fall_back_to_radarr(self):
        from routers import media
        from models.base import MediaType
        from unittest.mock import AsyncMock
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)))
        with patch.object(media, "_get_global_settings", AsyncMock(return_value=settings())), \
             patch("core.radarr.add_movie", AsyncMock()) as radarr:
            with self.assertRaises(HTTPException) as ctx:
                await media.request_media(MediaType.movie, 123, None, db, SimpleNamespace(id=8, is_admin=True))
            self.assertEqual(ctx.exception.status_code, 403)
            radarr.assert_not_awaited()

    async def test_tvdb_only_request_cannot_bypass_seerr(self):
        from routers import media
        from unittest.mock import AsyncMock
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)))
        with patch.object(media, "_get_global_settings", AsyncMock(return_value=settings())):
            with self.assertRaises(HTTPException) as ctx:
                await media.request_series_by_tvdb(123, None, db, SimpleNamespace(id=7, is_admin=True))
            self.assertEqual(ctx.exception.status_code, 422)

    async def test_admin_mapping_validation_and_key_retention(self):
        from routers import admin
        from unittest.mock import AsyncMock
        gs = settings()
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: object())),
                             commit=AsyncMock(), refresh=AsyncMock())
        with patch.object(admin, "_get_or_create_global_settings", AsyncMock(return_value=gs)), \
             patch("core.seerr.check_user", AsyncMock()) as check:
            await admin.update_global_settings(schemas.GlobalSettings(seerr_users={"7": 43}), db, SimpleNamespace(id=1))
            check.assert_awaited_once_with(gs.seerr_url, "private-test-key", 43)
            self.assertEqual(gs.seerr_token, "private-test-key")
            self.assertEqual(gs.seerr_users, {"7": 43})

    async def test_duplicate_account_mapping_rejected(self):
        from routers import admin
        from unittest.mock import AsyncMock
        with patch.object(admin, "_get_or_create_global_settings", AsyncMock(return_value=settings())):
            with self.assertRaises(HTTPException) as ctx:
                await admin.update_global_settings(schemas.GlobalSettings(seerr_users={"7": 42, "8": 42}), None, None)
            self.assertEqual(ctx.exception.status_code, 422)


class SeerrDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    transport = SeerrTests.transport

    async def test_paginated_discovery_is_read_only_and_returns_only_names_and_ids(self):
        calls = []
        def handler(req):
            calls.append(req)
            self.assertEqual(req.method, "GET")
            self.assertNotIn("X-Api-User", req.headers)
            self.assertEqual(req.headers["X-Api-Key"], "secret")
            skip = int(req.url.params["skip"])
            rows = [{"id": i, "jellyfinUsername": f"user-{i}", "apiKey": "must-not-leak"}
                    for i in range(skip + 1, min(skip + 101, 102))]
            return httpx.Response(200, json={"results": rows, "pageInfo": {"results": 101}})
        with self.transport(handler):
            users = await seerr.list_users("https://seerr.example", "secret")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(users), 101)
        self.assertEqual(users[-1], {"id": 101, "name": "user-101"})
        self.assertNotIn("must-not-leak", str(users))

    async def test_invalid_or_incomplete_list_is_not_reported_successful(self):
        for data in ({"ok": True}, {"pageInfo": "invalid", "results": []},
                     {"pageInfo": {"results": 2}, "results": [{"id": 1}]},
                     {"pageInfo": {"results": 1}, "results": [{"id": True}]}):
            with self.subTest(data=data), self.transport(lambda req: httpx.Response(200, json=data)):
                with self.assertRaises(HTTPException):
                    await seerr.list_users("https://seerr.example", "secret")

    async def test_owner_identity_is_forbidden_for_requests(self):
        with patch("core.seerr.httpx.AsyncClient") as client:
            with self.assertRaises(HTTPException):
                await seerr._call("https://seerr.example", "secret", None, "POST", "/request", {})
            client.assert_not_called()

    async def test_test_route_uses_stored_key_without_writing(self):
        from routers import admin
        from fastapi import Response
        from unittest.mock import AsyncMock
        gs = settings()
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: gs)),
                             commit=AsyncMock())
        response = Response()
        with patch.object(admin, "validate_service_url", AsyncMock(side_effect=lambda url, label: url.rstrip('/'))), \
             patch("core.seerr.list_users", AsyncMock(return_value=[{"id":42,"name":"aerya"}])) as discover:
            result = await admin.test_global_seerr(schemas.SeerrConnectionTestRequest(url=gs.seerr_url+'/'), response, db, object())
        self.assertEqual(result, {"status":"ok", "users":[{"id":42,"name":"aerya"}]})
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        discover.assert_awaited_once_with(gs.seerr_url, gs.seerr_token)
        db.commit.assert_not_awaited()

    async def test_stored_key_is_not_sent_to_a_different_url(self):
        from routers import admin
        from fastapi import Response
        from unittest.mock import AsyncMock
        db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: settings())))
        with patch.object(admin, "validate_service_url", AsyncMock(return_value='https://other.example')), \
             patch("core.seerr.list_users", AsyncMock()) as discover:
            with self.assertRaises(HTTPException):
                await admin.test_global_seerr(schemas.SeerrConnectionTestRequest(url='https://other.example'), Response(), db, object())
            discover.assert_not_awaited()

    async def test_new_key_is_used_without_saving_or_reading_settings(self):
        from routers import admin
        from fastapi import Response
        from unittest.mock import AsyncMock
        with patch.object(admin, "validate_service_url", AsyncMock(return_value='https://seerr.example')), \
             patch("core.seerr.list_users", AsyncMock(return_value=[])) as discover:
            body = schemas.SeerrConnectionTestRequest(url='https://seerr.example', token='fresh-key')
            await admin.test_global_seerr(body, Response(), None, object())
            discover.assert_awaited_once_with('https://seerr.example', 'fresh-key')
            self.assertNotIn('fresh-key', repr(body))

    def test_test_endpoint_is_admin_only(self):
        from routers import admin
        from dependencies import require_admin
        import inspect
        self.assertIs(inspect.signature(admin.test_global_seerr).parameters['_'].default.dependency, require_admin)
