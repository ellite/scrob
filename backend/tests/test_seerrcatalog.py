import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
os.environ.setdefault("SECRET_KEY", "test-secret-key-that-is-at-least-32-bytes-long")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
import httpx
from fastapi import HTTPException, Response
from core import seerrcatalog
import schemas


def settings(**overrides):
    return SimpleNamespace(**(dict(seerrcatalog_enabled=True, seerrcatalog_url="https://catalog.example/prefix",
        seerrcatalog_token="secret", seerrcatalog_users={"7": 42}, seerr_enabled=False) | overrides))


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, handler):
        client = httpx.AsyncClient
        return patch('core.seerrcatalog.httpx.AsyncClient', side_effect=lambda **kw: client(transport=httpx.MockTransport(handler), **kw))

    async def test_movie_and_series_use_explicit_personal_endpoint(self):
        for kind in ('movie', 'series'):
            def handle(req):
                self.assertEqual(req.url.path, f'/prefix/api/integrations/scrob/v1/users/42/media/{kind}/123')
                self.assertEqual(req.headers['X-Api-Key'], 'secret'); self.assertFalse(req.url.query)
                self.assertEqual(req.method, 'POST')
                return httpx.Response(201, json={'exists':True, 'available':False, 'created':True})
            with self.transport(handle):
                self.assertEqual((await seerrcatalog.request_media(settings(),7,kind,123))['status'], 'added')

    async def test_no_mapping_or_season_selection_never_sends_request(self):
        with patch('core.seerrcatalog.httpx.AsyncClient') as client:
            for user, seasons in [(8,None),(7,[2])]:
                with self.assertRaises(HTTPException):
                    await seerrcatalog.request_media(settings(),user,'series',123,seasons)
            client.assert_not_called()

    async def test_failed_or_malformed_responses_are_not_successful(self):
        for code,data in [(401,{}),(404,{}),(500,{}),(302,{}),(200,{'ok':True})]:
            with self.subTest(code=code), self.transport(lambda req: httpx.Response(code,json=data)):
                with self.assertRaises(HTTPException):
                    await seerrcatalog.request_media(settings(),7,'movie',123)

    async def test_discovery_checks_service_version_and_omits_extra_fields(self):
        with self.transport(lambda req: httpx.Response(200,json={'service':'SeerrCatalog','apiVersion':1,'users':[{'id':42,'name':'aerya','secret':'private'}]})):
            self.assertEqual(await seerrcatalog.list_users(settings().seerrcatalog_url,'secret'),[{'id':42,'name':'aerya'}])
        with self.transport(lambda req: httpx.Response(200,json={'service':'Other','apiVersion':1,'users':[]})):
            with self.assertRaises(HTTPException): await seerrcatalog.list_users(settings().seerrcatalog_url,'secret')

    async def test_status_distinguishes_added_from_available(self):
        with self.transport(lambda req: httpx.Response(200,json={'exists':True,'available':False})):
            result = await seerrcatalog.media_status(settings(),7,'series',123)
            self.assertTrue(result['monitored']); self.assertEqual(result['status'],'requested')

    async def test_direct_provider_is_used_by_shared_web_mobile_route(self):
        from routers import media
        from models.base import MediaType
        db=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda:None)))
        with patch.object(media,'_get_global_settings',AsyncMock(return_value=settings())), \
             patch('core.seerrcatalog.request_media',AsyncMock(return_value={'status':'added'})) as send, \
             patch('core.seerr.request_media',AsyncMock()) as seerr:
            await media.request_media(MediaType.series,123,None,db,SimpleNamespace(id=7,is_admin=False))
            send.assert_awaited_once_with(settings(),7,'series',123,None)
            seerr.assert_not_awaited()

    async def test_admin_rejects_two_active_destinations(self):
        from routers import admin
        with patch.object(admin,'_get_or_create_global_settings',AsyncMock(return_value=settings())):
            with self.assertRaises(HTTPException) as ctx:
                await admin.update_global_settings(schemas.GlobalSettings(seerr_enabled=True),None,None)
            self.assertEqual(ctx.exception.status_code,422)

    async def test_test_route_does_not_send_saved_key_to_new_url(self):
        from routers import admin
        db=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda:settings())))
        with patch.object(admin,'validate_service_url',AsyncMock(return_value='https://other.example')), \
             patch('core.seerrcatalog.list_users',AsyncMock()) as discover:
            with self.assertRaises(HTTPException):
                await admin.test_global_seerrcatalog(schemas.SeerrCatalogConnectionTestRequest(url='https://other.example'),Response(),db,None)
            discover.assert_not_awaited()

    async def test_save_validates_accounts_and_keeps_stored_key(self):
        from routers import admin
        gs=settings();db=SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda:object())),commit=AsyncMock(),refresh=AsyncMock())
        with patch.object(admin,'_get_or_create_global_settings',AsyncMock(return_value=gs)), \
             patch('core.seerrcatalog.list_users',AsyncMock(return_value=[{'id':42,'name':'aerya'}])):
            await admin.update_global_settings(schemas.GlobalSettings(seerrcatalog_users={'7':42}),db,None)
        self.assertEqual(gs.seerrcatalog_token,'secret'); db.commit.assert_awaited_once()
        self.assertNotIn('seerrcatalog_token', schemas.GlobalSettings(seerrcatalog_token='secret').model_dump())

    async def test_save_cannot_forward_stored_key_to_a_new_server(self):
        from routers import admin
        with patch.object(admin, '_get_or_create_global_settings', AsyncMock(return_value=settings())), \
             patch.object(admin, 'validate_service_url', AsyncMock(return_value='https://other.example')), \
             patch('core.seerrcatalog.list_users', AsyncMock()) as discover:
            with self.assertRaises(HTTPException):
                await admin.update_global_settings(schemas.GlobalSettings(seerrcatalog_url='https://other.example'), None, None)
            discover.assert_not_awaited()
