"""Plex rating keys repeat between servers, so a webhook has to be matched
against the server that sent it (#669)."""

import json
import os
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers import webhooks
from routers.webhooks import find_or_create_media_plex


def _db(rows):
    result = MagicMock()
    result.all.return_value = rows
    result.scalars.return_value.all.return_value = rows
    return SimpleNamespace(execute=AsyncMock(return_value=result))


class SenderConnectionTest(IsolatedAsyncioTestCase):
    async def _sender(self, connections, uuid):
        payload = {"Server": {"uuid": uuid}} if uuid else {}
        return await webhooks._plex_sender_connection_id(_db(connections), 1, payload)

    async def test_matches_server_uuid(self):
        self.assertEqual(await self._sender([(1, "aaa"), (2, "bbb")], "bbb"), 2)

    async def test_server_that_is_no_connection(self):
        self.assertEqual(await self._sender([(1, "aaa"), (2, "bbb")], "ccc"), 0)

    async def test_unknown_when_a_connection_has_no_identifier(self):
        self.assertIsNone(await self._sender([(1, None), (2, "bbb")], "ccc"))

    async def test_only_connection_without_identifier(self):
        self.assertEqual(await self._sender([(1, None)], "ccc"), 1)


class RatingKeyLookupTest(IsolatedAsyncioTestCase):
    DATA = {"plex_rating_key": "42", "media_type": "episode", "tmdb_id": None, "title": "Pilot",
            "season_number": None, "episode_number": None}

    async def test_scoped_to_user_and_sending_connection(self):
        db = _db([SimpleNamespace(id=7)])
        media = await find_or_create_media_plex({**self.DATA, "plex_connection_id": 2}, db, user_id=1)
        self.assertEqual(media.id, 7)
        sql = str(db.execute.await_args_list[0].args[0])
        self.assertIn("collections.user_id =", sql)
        self.assertIn("collection_files.connection_id =", sql)

    async def test_unknown_server_does_not_pick_between_two_items(self):
        db = _db([SimpleNamespace(id=7), SimpleNamespace(id=8)])
        result = db.execute.return_value
        result.scalar_one_or_none.return_value = None
        result.scalars.return_value.first.return_value = SimpleNamespace(id=7)
        media = await find_or_create_media_plex(dict(self.DATA), db, user_id=1)
        self.assertIsNone(media)


class UnconnectedServerTest(IsolatedAsyncioTestCase):
    """A server that is none of the connections must not be answered for by one
    of them: its rating keys name other titles there (#669)."""

    async def _send(self, event, sender):
        conn = SimpleNamespace(
            id=1, url="http://plex", token="t", server_username=None, ignore_unmatched=False,
            sync_collection=True, sync_playback=True, sync_watched=True, push_watched=True,
        )
        payload = {
            "event": event, "Server": {"uuid": "x"},
            "Metadata": {"type": "movie", "title": "Film", "ratingKey": "42", "librarySectionID": 3},
        }
        request = SimpleNamespace(form=AsyncMock(return_value={"payload": json.dumps(payload)}))
        result = MagicMock()
        result.scalar_one_or_none.return_value = SimpleNamespace(id=1)
        result.scalars.return_value.all.return_value = []
        db = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())
        plex = {
            "get_item": AsyncMock(return_value=None),
            "get_recently_added": AsyncMock(return_value=[]),
        }
        mocks = {
            "find_or_create_media_plex": AsyncMock(return_value=SimpleNamespace(id=7)),
            "_ensure_collection_entry": AsyncMock(return_value=True),
            "_push_watched_for_new_item": AsyncMock(),
            "_plex_sender_connection_id": AsyncMock(return_value=sender),
            "_get_connection_by_id": AsyncMock(return_value=conn),
            "_get_oldest_connection": AsyncMock(return_value=conn),
            "_get_tmdb_key": AsyncMock(return_value="k"),
            "_plex_section_excluded": AsyncMock(return_value=False),
            "dedup_window_from_settings": MagicMock(return_value=5),
        }
        with patch.multiple(webhooks, **mocks), patch.multiple("core.plex", **plex):
            await webhooks._handle_plex_webhook(request, db, "key")
        return plex, mocks

    async def test_library_new_from_an_unconnected_server(self):
        plex, mocks = await self._send("library.new", sender=0)
        plex["get_item"].assert_not_awaited()
        plex["get_recently_added"].assert_not_awaited()
        self.assertIsNone(mocks["find_or_create_media_plex"].await_args.kwargs["conn"])
        self.assertIsNone(mocks["_ensure_collection_entry"].await_args.kwargs["connection_id"])
        self.assertIsNone(mocks["_push_watched_for_new_item"].await_args.args[2])

    async def test_library_new_from_a_connection(self):
        plex, mocks = await self._send("library.new", sender=1)
        plex["get_item"].assert_awaited()
        self.assertEqual(mocks["_ensure_collection_entry"].await_args.kwargs["connection_id"], 1)
        self.assertEqual(mocks["_push_watched_for_new_item"].await_args.args[2].id, 1)
