import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers import media as media_router


def _result(value=None) -> SimpleNamespace:
    return SimpleNamespace(scalar_one_or_none=lambda: value, scalars=lambda: SimpleNamespace(all=lambda: []), all=lambda: [])


class PickForMeTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_media_server_is_enough_without_any_service(self) -> None:
        profile = SimpleNamespace(
            country="DE", streaming_services=[], movie_genres=["Action"], show_genres=[], disliked_genres=[],
        )
        connections = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [object()]))
        collected = SimpleNamespace(all=lambda: [(7, "A Movie", None, None, "1999-01-01", 7.5, "Plot")])
        db = SimpleNamespace(execute=AsyncMock(
            side_effect=[_result(profile), connections, _result(), collected, _result(), _result()],
        ))
        with (
            patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value=None)),
            patch.object(media_router, "check_tmdb_key", return_value=False),
        ):
            pick = await media_router.pick_for_me(type="movie", db=db, current_user=SimpleNamespace(id=1))
        self.assertEqual((pick["tmdb_id"], pick["sources"]), (7, []))


if __name__ == "__main__":
    unittest.main()
