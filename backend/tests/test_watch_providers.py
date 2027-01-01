import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from fastapi import HTTPException

from core import tmdb, watch_providers
from models.base import MediaType
from routers import media as media_router


def _provider(provider_id: int, name: str, **extra) -> dict:
    return {"provider_id": provider_id, "provider_name": name, "logo_path": f"/{provider_id}.jpg", **extra}


OFFERS = {"results": {
    "DE": {
        "flatrate": [_provider(8, "Netflix")],
        "free": [_provider(219, "ARD Mediathek")],
        "ads": [_provider(300, "Pluto TV"), _provider(8, "Netflix")],
        "rent": [_provider(35, "Rakuten TV")],
        "buy": [_provider(35, "Rakuten TV")],
    },
    "US": {"flatrate": [_provider(15, "Hulu")]},
}}


def _names(sources: list[dict]) -> list[str]:
    return [s["name"] for s in sources]


class StreamingSourcesTests(unittest.TestCase):
    def test_picked_services_count_when_subscribed_free_or_with_ads(self) -> None:
        sources = watch_providers.streaming_sources(OFFERS, "DE", [8, 219, 300])
        self.assertEqual(_names(sources), ["Netflix", "ARD Mediathek", "Pluto TV"])
        self.assertEqual(sources[0]["type"], "streaming")

    def test_renting_or_buying_never_counts(self) -> None:
        self.assertEqual(watch_providers.streaming_sources(OFFERS, "DE", [35]), [])

    def test_without_a_pick_only_subscriptions_are_listed(self) -> None:
        self.assertEqual(_names(watch_providers.streaming_sources(OFFERS, "DE", [])), ["Netflix"])

    def test_only_the_given_country_counts(self) -> None:
        self.assertEqual(_names(watch_providers.streaming_sources(OFFERS, "US", [])), ["Hulu"])
        self.assertEqual(watch_providers.streaming_sources(OFFERS, "FR", []), [])
        self.assertEqual(watch_providers.streaming_sources({}, "DE", [8]), [])

    def test_picks_are_read_from_the_profile(self) -> None:
        profile = SimpleNamespace(streaming_services=["8", "219", "bogus"])
        self.assertEqual(watch_providers.selected_provider_ids(profile), [8, 219])
        self.assertEqual(watch_providers.selected_provider_ids(SimpleNamespace(streaming_services=None)), [])
        self.assertEqual(watch_providers.selected_provider_ids(None), [])


class ServiceListTests(unittest.IsolatedAsyncioTestCase):
    async def _services(self, movie, tv) -> list[dict]:
        fetch = AsyncMock(side_effect=[movie, tv])
        with patch.object(tmdb, "get_watch_provider_list", fetch):
            services = await watch_providers.get_services("DE", "key")
        self.assertEqual([c.args for c in fetch.await_args_list], [("movie", "DE"), ("tv", "DE")])
        return services

    async def test_movie_and_show_services_are_merged_by_priority(self) -> None:
        services = await self._services(
            {"results": [
                _provider(219, "ARD Mediathek", display_priorities={"DE": 9}),
                _provider(8, "Netflix", display_priorities={"DE": 0, "US": 50}),
            ]},
            {"results": [
                _provider(219, "ARD Mediathek", display_priorities={"DE": 3}),
                _provider(537, "ZDF", display_priorities={"DE": 5}),
                _provider(999, "No priority"),
            ]},
        )
        self.assertEqual(_names(services), ["Netflix", "ARD Mediathek", "ZDF", "No priority"])
        self.assertEqual(services[0]["id"], "8")

    async def test_rental_stores_are_left_out(self) -> None:
        services = await self._services(
            {"results": [_provider(10, "Amazon Video"), _provider(9, "Amazon Prime Video")]}, {"results": []},
        )
        self.assertEqual(_names(services), ["Amazon Prime Video"])

    async def test_one_failed_list_does_not_hide_the_other(self) -> None:
        self.assertEqual(
            _names(await self._services(tmdb.TMDBUnavailable(), {"results": [_provider(8, "Netflix")]})), ["Netflix"],
        )
        with self.assertRaises(tmdb.TMDBUnavailable):
            await self._services(tmdb.TMDBUnavailable(), tmdb.TMDBUnavailable())


class ListWatchProvidersTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, get_services: AsyncMock, key: str | None = "key") -> dict:
        with (
            patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value=key)),
            patch.object(media_router, "check_tmdb_key", bool),
            patch.object(watch_providers, "get_services", get_services),
        ):
            return await media_router.list_watch_providers(watch_region="de", db=None, current_user=SimpleNamespace(id=1))

    async def test_the_country_may_be_lower_case(self) -> None:
        get_services = AsyncMock(return_value=[{"id": "8"}])
        self.assertEqual(await self._call(get_services), {"providers": [{"id": "8"}]})
        get_services.assert_awaited_once_with("DE", "key")

    async def test_without_a_tmdb_key_the_list_is_empty(self) -> None:
        self.assertEqual(await self._call(AsyncMock(side_effect=AssertionError), key=None), {"providers": []})

    async def test_a_tmdb_failure_is_reported(self) -> None:
        with self.assertRaises(HTTPException) as caught:
            await self._call(AsyncMock(side_effect=tmdb.TMDBUnavailable()))
        self.assertEqual(caught.exception.status_code, 502)


def _result(value=None) -> SimpleNamespace:
    return SimpleNamespace(
        all=lambda: [], scalars=lambda: SimpleNamespace(all=lambda: []), scalar_one_or_none=lambda: value,
    )


class WhereToWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_picked_free_service_is_listed(self) -> None:
        profile = SimpleNamespace(country="DE", streaming_services=["219", "35"])
        db = SimpleNamespace(execute=AsyncMock(side_effect=[_result(), _result(profile)]))
        with (
            patch.object(tmdb, "get_movie_watch_providers", AsyncMock(return_value=OFFERS)),
            patch.object(media_router, "check_tmdb_key", return_value=True),
        ):
            sources = await media_router.get_where_to_watch(db, 1, 5, MediaType.movie, tmdb_key="key")
        self.assertEqual(_names(sources), ["ARD Mediathek"])


def _movies(*ids: int) -> dict:
    return {"results": [{"id": n, "title": f"Movie {n}", "genre_ids": [28]} for n in ids]}


class PickForMeTests(unittest.IsolatedAsyncioTestCase):
    async def _pick(self, services: list[str], genres: list[str], discover: AsyncMock) -> dict:
        profile = SimpleNamespace(
            country="DE", streaming_services=services, movie_genres=genres, show_genres=[], disliked_genres=[],
        )
        db = SimpleNamespace(execute=AsyncMock(side_effect=[_result(profile), *[_result() for _ in range(9)]]))
        with (
            patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="key")),
            patch.object(media_router, "check_tmdb_key", return_value=True),
            patch.object(tmdb, "discover_movies", discover),
            patch.object(tmdb, "get_movie", AsyncMock(return_value={"genres": []})),
            patch.object(tmdb, "get_movie_watch_providers", AsyncMock(return_value=OFFERS)),
        ):
            return await media_router.pick_for_me(type="movie", db=db, current_user=SimpleNamespace(id=1))

    async def test_many_services_share_a_few_requests(self) -> None:
        discover = AsyncMock(return_value=_movies(*range(1, 21)))
        services = [str(n) for n in range(200, 230)]
        pick = await self._pick(services, ["Action", "Comedy", "Drama"], discover)
        self.assertEqual(discover.await_count, 3 * media_router.MAX_PICK_SERVICES)
        asked = {c.kwargs["watch_provider_id"] for c in discover.await_args_list}
        self.assertEqual(len(asked), media_router.MAX_PICK_SERVICES)
        self.assertLessEqual(asked, set(range(200, 230)))
        self.assertEqual(_names(pick["sources"]), ["ARD Mediathek"])

    async def test_a_small_service_reaches_the_pool(self) -> None:
        def discover(watch_provider_id, **_):
            return _movies(*(range(1, 21) if watch_provider_id == 8 else [99]))

        with patch("random.choice", side_effect=lambda pool: next(c for c in pool if c["tmdb_id"] == 99)):
            pick = await self._pick(["8", "219"], [], AsyncMock(side_effect=discover))
        self.assertEqual(pick["tmdb_id"], 99)


if __name__ == "__main__":
    unittest.main()
