"""SIMKL rewatch imports retain distinct plays and remain repeatable."""
import os
import unittest
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import httpx
from core import simkl
from models.events import WatchEvent
from routers import simkl as router


class RewatchImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_items_requests_rewatches(self):
        real_client = httpx.AsyncClient
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"movies": []})

        with patch.object(simkl.httpx, "AsyncClient", side_effect=lambda **kw: real_client(
            transport=httpx.MockTransport(handle), **kw
        )):
            await simkl.get_all_items("client", "token")
        self.assertEqual(dict(requests[0].url.params), {
            "extended": "full", "episode_watched_at": "yes", "allow_rewatch": "yes",
            "include_all_episodes": "yes",
        })

    async def _import(self, payload, existing=None):
        settings = SimpleNamespace(
            simkl_access_token="token", simkl_client_id="client", tmdb_api_key=None,
            simkl_sync_watched=True, simkl_sync_ratings=False,
            simkl_sync_lists=False, simkl_sync_dropped=False,
        )
        db = MagicMock()
        db.__aenter__ = AsyncMock(return_value=db)
        db.__aexit__ = AsyncMock(return_value=False)
        db.commit = AsyncMock()
        db.flush = AsyncMock()
        results = [SimpleNamespace(scalar_one_or_none=lambda: settings),
                   SimpleNamespace(scalar_one_or_none=lambda: None)]

        async def execute(statement):
            if statement.is_select:
                return results.pop(0)
            return MagicMock()

        db.execute = AsyncMock(side_effect=execute)
        nested = MagicMock()
        nested.__aenter__ = AsyncMock()
        nested.__aexit__ = AsyncMock(return_value=False)
        db.begin_nested.return_value = nested
        added = []
        db.add.side_effect = added.append
        times = {key: list(value) for key, value in (existing or {}).items()}
        progress = AsyncMock()
        with ExitStack() as stack:
            for name, replacement in {
                "async_sessionmaker": MagicMock(return_value=lambda: db),
                "ensure_simkl_token_fresh": AsyncMock(),
                "load_existing_watch_times": AsyncMock(return_value=times),
                "get_dedup_window_minutes": AsyncMock(return_value=30),
                "_get_or_create_movie_media": AsyncMock(return_value=SimpleNamespace(id=1)),
                "_get_or_create_show": AsyncMock(return_value=SimpleNamespace(id=10)),
                "_get_or_create_episode_media": AsyncMock(return_value=SimpleNamespace(id=2)),
                "record_rewatch_progress": progress,
            }.items():
                stack.enter_context(patch.object(router, name, replacement))
            stack.enter_context(patch.object(router.simkl_client, "get_all_items", AsyncMock(return_value=payload)))
            stack.enter_context(patch("routers.sync._raise_if_cancelled", AsyncMock()))
            await router.run_simkl_sync(1, 1)
        # Fail if the job swallowed an unexpected exception and marked itself failed.
        final_values = db.execute.await_args.args[0].compile().params
        self.assertEqual(final_values["status"].value, "completed")
        events = [event for event in added if isinstance(event, WatchEvent)]
        self.assertEqual(progress.await_count, sum(event.media_id == 2 for event in events))
        return events, times

    async def test_movie_rewatches_dedup_and_repeat_sync(self):
        dates = ["2026-01-01T12:00:00Z", "2026-01-02T12:00:00Z",
                 "2026-01-02T12:30:00Z", None]
        payload = {"movies": [{"status": "completed", "movie": {"ids": {"tmdb": 1}},
                               "watched_at": date} for date in dates]}
        events, times = await self._import(payload)
        self.assertEqual([event.watched_at for event in events], [
            datetime(2026, 1, 1, 12), datetime(2026, 1, 2, 12),
        ])
        repeated, _ = await self._import(payload, times)
        self.assertEqual(repeated, [])

    async def test_episode_and_anime_rewatches_with_existing_history(self):
        for category, key in [("shows", "show"), ("anime", "show"), ("anime", "anime")]:
            with self.subTest(category=category, key=key):
                payload = {category: [{key: {"ids": {"tmdb": 10}}, "seasons": [{
                    "number": 1, "episodes": [
                        {"number": 1, "last_watched_at": date} for date in [
                            "2026-01-01T12:10:00Z", "2026-01-02T12:00:00Z",
                            "2026-01-02T12:05:00Z", None,
                        ]
                    ],
                }]}]}
                events, times = await self._import(payload, {2: [datetime(2026, 1, 1, 12)]})
                self.assertEqual([event.watched_at for event in events], [datetime(2026, 1, 2, 12)])
                repeated, _ = await self._import(payload, times)
                self.assertEqual(repeated, [])

    async def test_completed_and_dropped_show_anime_episode_rewatches(self):
        # Documented include_all_episodes=yes response: virtual episode rows
        # for bulk completion carry the show's last-watched timestamp.
        for category in ("shows", "anime"):
            for status in ("completed", "dropped"):
                with self.subTest(category=category, status=status):
                    entries = []
                    for rewatch, date in enumerate((
                        "2026-01-01T12:00:00Z", "2026-02-01T12:00:00Z"
                    )):
                        entry = {
                            "status": status, "watched_episodes_count": 1,
                            "total_episodes_count": 1, "is_rewatch": bool(rewatch),
                            "last_watched_at": date,
                            "show": {"title": "Fixture", "ids": {"tmdb": 10}},
                            "seasons": [{"number": 1, "episodes": [
                                {"number": 1, "watched_at": date}
                            ]}],
                        }
                        if rewatch:
                            entry.update(rewatch_id=123, rewatch_status="completed")
                        entries.append(entry)
                    payload = {category: entries}
                    events, times = await self._import(payload)
                    self.assertEqual([event.watched_at for event in events], [
                        datetime(2026, 1, 1, 12), datetime(2026, 2, 1, 12),
                    ])
                    repeated, _ = await self._import(payload, times)
                    self.assertEqual(repeated, [])

    async def test_dateless_first_play_stays_dateless_and_is_not_reimported(self):
        payload = {"movies": [{"status": "completed", "movie": {"ids": {"tmdb": 1}}}]}
        events, times = await self._import(payload)
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0].watched_at)
        repeated, _ = await self._import(payload, times)
        self.assertEqual(repeated, [])
