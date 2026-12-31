import os
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock

import httpx
from routers.webhooks import _maybe_bingebase_scrobble
from models.base import MediaType


class BingebaseScrobbleTests(unittest.IsolatedAsyncioTestCase):
    async def test_maybe_bingebase_scrobble_success(self):
        settings = SimpleNamespace(
            bingebase_scrobble=True,
            bingebase_webhook_url="https://bingebase.com/api/webhook",
            bingebase_api_key="secret-token",
        )
        media = SimpleNamespace(
            media_type=MediaType.movie,
            title="American Assassin",
            tmdb_id=398181,
            imdb_id="tt3700804",
            tmdb_data=None,
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp

        result = await _maybe_bingebase_scrobble(
            settings, media, "stop", 1.0, client=mock_client, is_push=True
        )

        self.assertTrue(result)
        mock_client.post.assert_called_once()

    async def test_maybe_bingebase_scrobble_http_error(self):
        settings = SimpleNamespace(
            bingebase_scrobble=True,
            bingebase_webhook_url="https://bingebase.com/api/webhook",
            bingebase_api_key=None,
        )
        media = SimpleNamespace(
            media_type=MediaType.movie,
            title="Elite Force",
            tmdb_id=12345,
            imdb_id=None,
            tmdb_data=None,
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized Token"

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp

        result = await _maybe_bingebase_scrobble(
            settings, media, "stop", 1.0, client=mock_client, is_push=True
        )

        self.assertFalse(result)

    async def test_maybe_bingebase_scrobble_exception(self):
        settings = SimpleNamespace(
            bingebase_scrobble=True,
            bingebase_webhook_url="https://bingebase.com/api/webhook",
            bingebase_api_key=None,
        )
        media = SimpleNamespace(
            media_type=MediaType.movie,
            title="Test Movie",
            tmdb_id=1,
            imdb_id=None,
            tmdb_data=None,
        )

        mock_client = AsyncMock()
        mock_client.post.side_effect = httpx.ConnectError("Connection refused")

        result = await _maybe_bingebase_scrobble(
            settings, media, "stop", 1.0, client=mock_client, is_push=True
        )

        self.assertFalse(result)


class BingebaseScheduleSettingsTests(unittest.TestCase):
    def test_interval_can_be_disabled_and_cannot_create_busy_loop(self):
        from schemas import UserSettings
        from pydantic import ValidationError
        self.assertIsNone(UserSettings(bingebase_auto_push_interval=None).bingebase_auto_push_interval)
        self.assertEqual(UserSettings(bingebase_auto_push_interval=1).bingebase_auto_push_interval, 1)
        with self.assertRaises(ValidationError):
            UserSettings(bingebase_auto_push_interval=0)

class BingebaseDeliveryPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_push_works_with_live_scrobbling_disabled(self):
        settings = SimpleNamespace(bingebase_scrobble=False, bingebase_webhook_url="https://example.test/webhook", bingebase_api_key=None)
        media = SimpleNamespace(media_type=MediaType.movie, title="Test", tmdb_id=1, tmdb_data={"imdb_id": "tt123"})
        client = AsyncMock()
        client.post.return_value = SimpleNamespace(status_code=200)
        self.assertFalse(await _maybe_bingebase_scrobble(settings, media, "stop", 1, client=client))
        client.post.assert_not_called()
        self.assertTrue(await _maybe_bingebase_scrobble(settings, media, "stop", 1, client=client, is_push=True))
        self.assertEqual(client.post.call_args.kwargs["json"]["Item"]["ProviderIds"]["Imdb"], "tt123")
        client.aclose.assert_not_called()

    async def test_redirect_is_not_a_success_and_response_body_is_not_logged(self):
        settings = SimpleNamespace(bingebase_scrobble=True, bingebase_webhook_url="https://example.test/webhook", bingebase_api_key=None)
        media = SimpleNamespace(media_type=MediaType.movie, title="Test", tmdb_id=1, imdb_id=None)
        client = AsyncMock()
        client.post.return_value = SimpleNamespace(status_code=302, text="private-response")
        with self.assertLogs("routers.webhooks", level="ERROR") as logs:
            self.assertFalse(await _maybe_bingebase_scrobble(settings, media, "stop", 1, client=client))
        self.assertNotIn("private-response", str(logs.output))

    async def test_job_reports_partial_and_total_failure(self):
        from routers.bingebase import run_bingebase_push
        from models import SyncStatus
        for outcomes, expected in [([True, False], SyncStatus.completed), ([False, False], SyncStatus.failed)]:
            with self.subTest(outcomes=outcomes):
                db = AsyncMock()
                db.__aenter__.return_value = db
                result = MagicMock()
                result.scalar_one_or_none.return_value = SimpleNamespace(bingebase_webhook_url="https://example.test")
                result.scalars.return_value.all.return_value = [SimpleNamespace(media=object()), SimpleNamespace(media=object())]
                db.execute.return_value = result
                with patch("db.AsyncSessionLocal", return_value=db), patch("routers.sync._raise_if_cancelled", new=AsyncMock()), patch("routers.webhooks._maybe_bingebase_scrobble", new=AsyncMock(side_effect=outcomes)), patch("routers.bingebase.asyncio.sleep", new=AsyncMock()):
                    await run_bingebase_push(1, 2)
                final_update = db.execute.call_args.args[0].compile().params
                self.assertEqual(final_update["status"], expected)
                self.assertEqual(final_update["stats"], {"submitted": 2, "succeeded": sum(outcomes), "failed": 2 - sum(outcomes)})
