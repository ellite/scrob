"""#631: Plex playback/watched/rating events must respect "Libraries to sync"."""
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers.webhooks import _plex_section_excluded


def _db(selected_keys):
    scalars = MagicMock()
    scalars.all.return_value = [SimpleNamespace(library_key=k) for k in selected_keys]
    result = MagicMock()
    result.scalars.return_value = scalars
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


CONN = SimpleNamespace(id=3)


@pytest.mark.asyncio
async def test_unselected_library_is_excluded():
    assert await _plex_section_excluded(_db(["1", "2"]), CONN, {"library_section_id": "9"})


@pytest.mark.asyncio
async def test_selected_library_is_allowed():
    assert not await _plex_section_excluded(_db(["1", "2"]), CONN, {"library_section_id": "2"})


@pytest.mark.asyncio
async def test_no_selection_allows_every_library():
    assert not await _plex_section_excluded(_db([]), CONN, {"library_section_id": "9"})


@pytest.mark.asyncio
async def test_event_without_section_or_connection_is_not_judged():
    assert not await _plex_section_excluded(_db(["1"]), CONN, {"library_section_id": None})
    assert not await _plex_section_excluded(_db(["1"]), None, {"library_section_id": "9"})
