"""#597: a title-only Kodi episode must resolve to the show the user actually
has, not whichever same-named show a lookup happens to return first."""
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers.webhooks import _prefer_owned, _users_owned_show_ids


def test_prefers_the_first_candidate_the_user_owns():
    assert _prefer_owned([10, 20, 30], {30, 20}) == 20


def test_falls_back_to_first_candidate_when_none_owned():
    assert _prefer_owned([10, 20], set()) == 10
    assert _prefer_owned([10, 20], {99}) == 10


def test_no_candidates():
    assert _prefer_owned([], {1}) is None


@pytest.mark.asyncio
async def test_owned_ids_query_is_skipped_without_candidates_or_user():
    db = MagicMock()
    db.execute = AsyncMock()
    assert await _users_owned_show_ids(db, None, [1, 2]) == set()
    assert await _users_owned_show_ids(db, 5, []) == set()
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_owned_ids_come_from_collection_and_watch_history():
    result = MagicMock()
    result.all.return_value = [(20,), (30,)]
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    assert await _users_owned_show_ids(db, 5, [10, 20, 30]) == {20, 30}
