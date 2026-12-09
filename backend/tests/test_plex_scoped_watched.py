"""A scoped Plex connection still trusts the token's own watched flags when
the token is the scoped user's (#531): marking played in Plex never adds a
play-history entry, so the bulk flags are the only way to see it."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core import plex
from routers import sync


ACCOUNT = {"id": "1", "username": "alice_p", "title": "Alice", "email": "alice@example.com"}


@pytest.mark.parametrize("name", ["alice_p", "Alice", " alice ", "ALICE@example.com"])
def test_account_matches_any_plex_identity(name):
    assert plex.account_matches_username(ACCOUNT, name)


@pytest.mark.parametrize("account,name", [
    (ACCOUNT, "bob"),
    (ACCOUNT, ""),
    (ACCOUNT, None),
    (None, "alice"),
    ({"username": "", "title": "", "email": ""}, ""),
])
def test_account_does_not_match(account, name):
    assert not plex.account_matches_username(account, name)


def _conn(username):
    return SimpleNamespace(id=7, token="tok", server_username=username)


@pytest.mark.asyncio
async def test_token_of_the_scoped_user_is_trusted():
    with patch("routers.auth._get_plex_client_identifier", AsyncMock(return_value="cid")), \
         patch.object(plex, "get_account", AsyncMock(return_value=ACCOUNT)):
        assert await sync._plex_token_is_scoped_users(AsyncMock(), _conn("Alice"))


@pytest.mark.asyncio
async def test_token_of_another_user_is_not_trusted():
    with patch("routers.auth._get_plex_client_identifier", AsyncMock(return_value="cid")), \
         patch.object(plex, "get_account", AsyncMock(return_value=ACCOUNT)):
        assert not await sync._plex_token_is_scoped_users(AsyncMock(), _conn("Bob"))


@pytest.mark.asyncio
async def test_unknown_owner_is_not_trusted():
    with patch("routers.auth._get_plex_client_identifier", AsyncMock(return_value="cid")), \
         patch.object(plex, "get_account", AsyncMock(return_value=None)):
        assert not await sync._plex_token_is_scoped_users(AsyncMock(), _conn("Alice"))
    with patch("routers.auth._get_plex_client_identifier", AsyncMock(side_effect=RuntimeError("db"))):
        assert not await sync._plex_token_is_scoped_users(AsyncMock(), _conn("Alice"))
