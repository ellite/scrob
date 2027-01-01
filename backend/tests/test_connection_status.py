import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import arvio
from routers import auth


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return self._value


class _FakeDb:
    """Answers the two SELECTs of get_connection_status: settings row, then connections."""

    def __init__(self, conns):
        self._results = [_Result(None), _Result(conns)]
        self.commits = 0

    async def execute(self, _query):
        return self._results.pop(0)

    async def refresh(self, _obj):
        pass

    async def commit(self):
        self.commits += 1


class ArvioTokenRotationTests(unittest.IsolatedAsyncioTestCase):
    async def test_rotated_arvio_refresh_token_is_committed(self) -> None:
        # Arvio's refresh token is single-use like Nuvio's: the status check
        # redeems the stored one, so the rotated token has to be committed or
        # the next check (or sync) is left with a spent token.
        conn = SimpleNamespace(id=3, type="arvio", url="http://arvio", token="old",
                               server_user_id="p1", server_username=None, app_key=None)
        db = _FakeDb([conn])

        async def fake_validate(url, token, profile_id, api_key=None):
            self.assertEqual((token, profile_id, api_key), ("old", "p1", None))
            return SimpleNamespace(refresh_token="new"), [{"id": "p1", "name": "Main"}]

        with patch.object(arvio, "validate_connection", fake_validate):
            result = await auth.get_connection_status(db=db, current_user=SimpleNamespace(id=1))

        self.assertTrue(result["connections"][0]["connected"])
        self.assertEqual(conn.token, "new")
        self.assertEqual(db.commits, 1)


if __name__ == "__main__":
    unittest.main()
