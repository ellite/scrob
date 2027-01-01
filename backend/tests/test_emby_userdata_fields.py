"""Emby 4.8.1+ only returns UserData.PlayCount and UserData.LastPlayedDate when
they are requested as Fields (Emby team, emby.media/community/topic/126068:
"just UserDataPlayCount and UserDataLastPlayedDate"). Without them a pull sync
stores Emby watches without a date and the rewatch check never fires. Jellyfin
keeps its field list unchanged."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import emby, jellyfin


class _Capture:
    def __init__(self):
        self.params = []

    async def __call__(self, url, token, path, params=None):
        self.params.append(params or {})
        return {"Items": [], "TotalRecordCount": 0}


class EmbyUserDataFieldsTests(unittest.IsolatedAsyncioTestCase):
    async def _fields(self, fn):
        capture = _Capture()
        with patch.object(jellyfin, "_get", capture):
            await fn("lib", "http://server", "token", "user")
        return capture.params[0]["Fields"].split(",")

    async def test_emby_requests_play_count_and_last_played(self):
        for fn in (emby.get_movies, emby.get_episodes):
            with self.subTest(fn=fn):
                fields = await self._fields(fn)
                self.assertIn("UserData", fields)
                self.assertIn("UserDataPlayCount", fields)
                self.assertIn("UserDataLastPlayedDate", fields)

    async def test_jellyfin_field_list_is_unchanged(self):
        for fn in (jellyfin.get_movies, jellyfin.get_episodes):
            with self.subTest(fn=fn):
                fields = await self._fields(fn)
                self.assertIn("UserData", fields)
                self.assertNotIn("UserDataPlayCount", fields)
                self.assertNotIn("UserDataLastPlayedDate", fields)


if __name__ == "__main__":
    unittest.main()
