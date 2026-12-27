"""Claiming an empty instance needs the setup token (#81)."""
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import core.setup_token as st
import schemas
from routers import auth


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(st.settings, "data_dir", tmp_path)
    monkeypatch.setattr(st.settings, "setup_token", None)
    return tmp_path


def test_generated_token_is_stable_and_stored(data_dir):
    token = st.get_setup_token()
    assert token
    assert st.get_setup_token() == token
    assert (data_dir / "setup-token").read_text().strip() == token
    assert st.verify_setup_token(f"  {token} ")
    assert not st.verify_setup_token("wrong")
    assert not st.verify_setup_token(None)
    assert not st.verify_setup_token("")


def test_discard_removes_the_file(data_dir):
    st.get_setup_token()
    st.discard_setup_token()
    assert not (data_dir / "setup-token").exists()
    st.discard_setup_token()  # idempotent


def test_env_token_wins_and_writes_no_file(data_dir, monkeypatch):
    monkeypatch.setattr(st.settings, "setup_token", "from-env")
    assert st.verify_setup_token("from-env")
    assert not (data_dir / "setup-token").exists()


def _empty_db():
    """db.execute(): user count (0), duplicate lookup (none), user count (0)."""
    count = MagicMock()
    count.scalar_one.return_value = 0
    dup = MagicMock()
    dup.scalar_one_or_none.return_value = None
    db = AsyncMock()
    db.execute.side_effect = [count, dup, count]
    db.add = MagicMock()
    return db


def _request():
    req = MagicMock()
    req.client.host = "127.0.0.1"
    return req


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "wrong"])
async def test_first_registration_without_valid_token_is_refused(data_dir, token):
    body = schemas.UserCreate(email="a@example.com", username="a", password="pw", setup_token=token)
    with pytest.raises(HTTPException) as exc:
        await auth.register.__wrapped__(_request(), body, _empty_db())
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_bootstrap_restore_without_token_is_refused(data_dir):
    count = MagicMock()
    count.scalar_one.return_value = 0
    db = AsyncMock()
    db.execute.return_value = count
    upload = MagicMock()
    upload.filename = "x.bak"
    with pytest.raises(HTTPException) as exc:
        await auth.bootstrap_restore(file=upload, setup_token=None, db=db)
    assert exc.value.status_code == 403
    upload.read.assert_not_called()
