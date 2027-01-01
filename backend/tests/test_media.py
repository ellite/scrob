import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from models.base import MediaType
from models.episode_order import ShowEpisodePosition
from routers import media as media_router
from routers.media import _attach_episode_order_fields, _resolve_add_overrides, RequestOverrides


def _pos(sid, canon_season, canon_episode, display_season, display_episode, order_key="tvdb:dvd"):
    return ShowEpisodePosition(
        series_tmdb_id=sid, order_key=order_key,
        display_season=display_season, display_episode=display_episode,
        tmdb_episode_id=1,
        tmdb_season_number=canon_season, tmdb_episode_number=canon_episode,
    )


class AttachEpisodeOrderFieldsTests(unittest.TestCase):
    """#174: every surface renders a show's episodes in the ordering the user
    picked for it - _attach_episode_order_fields attaches the order key plus
    display_season_number/display_episode_number from ShowEpisodePosition."""

    def test_episode_gets_display_position(self) -> None:
        item = {"type": "episode", "show_tmdb_id": 100, "season_number": 4, "episode_number": 12}
        _attach_episode_order_fields(
            item, {100: "tvdb:dvd"}, {(100, 4, 12): _pos(100, 4, 12, 3, 8)},
        )
        self.assertEqual(item["show_episode_order"], "tvdb:dvd")
        self.assertEqual(item["display_season_number"], 3)
        self.assertEqual(item["display_episode_number"], 8)

    def test_tvdb_sourced_episode_never_gets_a_translated_position(self) -> None:
        item = {
            "type": "episode", "show_tmdb_id": 100,
            "season_number": 4, "episode_number": 12, "tvdb_sourced": True,
        }
        _attach_episode_order_fields(
            item, {100: "tvdb:dvd"}, {(100, 4, 12): _pos(100, 4, 12, 9, 99)},
        )
        self.assertEqual(item["show_episode_order"], "tvdb:dvd")
        self.assertNotIn("display_season_number", item)
        self.assertNotIn("display_episode_number", item)

    def test_episode_with_no_positions_only_sets_key(self) -> None:
        item = {"type": "episode", "show_tmdb_id": 100, "season_number": 4, "episode_number": 12}
        _attach_episode_order_fields(item, {100: "tmdb:group:abc"}, {})
        self.assertEqual(item["show_episode_order"], "tmdb:group:abc")
        self.assertNotIn("display_season_number", item)

    def test_aired_key_is_a_noop(self) -> None:
        item = {"type": "episode", "show_tmdb_id": 100, "season_number": 4, "episode_number": 12}
        _attach_episode_order_fields(
            item, {100: "tmdb:aired"}, {(100, 4, 12): _pos(100, 4, 12, 3, 8)},
        )
        self.assertNotIn("show_episode_order", item)
        self.assertNotIn("display_season_number", item)

    def test_episode_with_no_key_is_a_noop(self) -> None:
        item = {"type": "episode", "show_tmdb_id": 100, "season_number": 4, "episode_number": 12}
        _attach_episode_order_fields(item, {}, {})
        self.assertNotIn("show_episode_order", item)

    def test_season_list_item_picks_lowest_episode_numbers_display_season(self) -> None:
        item = {"type": "series", "tmdb_id": 100, "season_number": 4}
        _attach_episode_order_fields(item, {100: "tvdb:dvd"}, {
            (100, 4, 5): _pos(100, 4, 5, 3, 1),
            (100, 4, 1): _pos(100, 4, 1, 3, 9),
            (100, 5, 1): _pos(100, 5, 1, 4, 1),
        })
        self.assertEqual(item["show_episode_order"], "tvdb:dvd")
        # Lowest canonical episode in season 4 is episode 1 -> display season 3.
        self.assertEqual(item["display_season_number"], 3)
        self.assertNotIn("display_episode_number", item)

    def test_whole_show_item_sets_key_without_season_fields(self) -> None:
        item = {"type": "series", "tmdb_id": 100}
        _attach_episode_order_fields(item, {100: "tvdb:dvd"}, {(100, 4, 12): _pos(100, 4, 12, 3, 8)})
        self.assertEqual(item["show_episode_order"], "tvdb:dvd")
        self.assertNotIn("display_season_number", item)

    def test_movie_item_is_a_noop(self) -> None:
        item = {"type": "movie", "tmdb_id": 550}
        _attach_episode_order_fields(item, {550: "tvdb:dvd"}, {})
        self.assertNotIn("show_episode_order", item)
class ResolveAddOverridesTests(unittest.TestCase):
    """The customize-on-add popup lets an admin override the root folder/
    quality profile/tags/season-folder for a single Radarr/Sonarr add - this
    must only ever apply for an admin, regardless of the *_customize_on_add
    settings (those only control whether the frontend shows the picker)."""

    def test_admin_overrides_are_honored(self) -> None:
        overrides = RequestOverrides(root_folder="/movies-4k")
        self.assertIs(_resolve_add_overrides(overrides, True), overrides)

    def test_non_admin_overrides_are_ignored(self) -> None:
        overrides = RequestOverrides(root_folder="/movies-4k")
        self.assertIsNone(_resolve_add_overrides(overrides, False))

    def test_no_overrides_sent_is_a_noop_for_an_admin(self) -> None:
        self.assertIsNone(_resolve_add_overrides(None, True))

    def test_no_overrides_sent_is_a_noop_for_a_non_admin(self) -> None:
        self.assertIsNone(_resolve_add_overrides(None, False))


class _FakeExecResult:
    def all(self):
        return []

    def scalars(self):
        return self

    def first(self):
        return None


class TmdbListStudioParamsTests(unittest.IsolatedAsyncioTestCase):
    """/media/tmdb/list with network=/company= drives the /network/{id} and
    /studio/{id} browse pages: network is TV-only and the vote-count floor is
    dropped so a whole back-catalogue shows."""

    async def _call(self, **kwargs):
        base = dict(
            type=MediaType.movie, category="popular", page=1, genre=[], year=[],
            min_rating=None, status=None, original_language=None, network=None,
            company=None, collection=[], watch=[], arr=[], in_list=[], exclude_language=[], exclude_genre=[], my_rating=[], dropped=[],
            provider=[], offer=[],
            db=SimpleNamespace(execute=AsyncMock(return_value=_FakeExecResult())),
            current_user=SimpleNamespace(id=7),
        )
        base.update(kwargs)
        discover_shows = AsyncMock(return_value={"results": [], "page": 1, "total_pages": 1, "total_results": 0})
        discover_movies = AsyncMock(return_value={"results": [], "page": 1, "total_pages": 1, "total_results": 0})
        with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="k")), \
             patch.object(media_router, "check_tmdb_key", lambda _k: True), \
             patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
             patch.object(media_router, "enrich_with_state", AsyncMock(side_effect=lambda db, uid, items: items)), \
             patch.object(media_router.tmdb, "discover_shows", discover_shows), \
             patch.object(media_router.tmdb, "discover_movies", discover_movies):
            await media_router.get_tmdb_list(**base)
        return discover_shows, discover_movies

    async def test_network_forces_series_and_zero_vote_floor(self) -> None:
        shows, movies = await self._call(type=MediaType.movie, network=9)
        movies.assert_not_called()
        shows.assert_awaited_once()
        kw = shows.await_args.kwargs
        self.assertEqual(kw["with_networks"], 9)
        self.assertEqual(kw["vote_count_min"], 0)

    async def test_company_passes_with_companies_to_movies(self) -> None:
        shows, movies = await self._call(type=MediaType.movie, company=1957)
        movies.assert_awaited_once()
        kw = movies.await_args.kwargs
        self.assertEqual(kw["with_companies"], 1957)
        self.assertEqual(kw["vote_count_min"], 0)

    async def test_plain_list_keeps_default_vote_floor(self) -> None:
        shows, movies = await self._call(type=MediaType.series, genre=["Drama"])
        shows.assert_awaited_once()
        self.assertIsNone(shows.await_args.kwargs["vote_count_min"])
        self.assertIsNone(shows.await_args.kwargs["with_networks"])


class TmdbListExcludeLanguageTests(unittest.IsolatedAsyncioTestCase):
    """exclude_language drops titles by original language from the plain
    trending/popular list too (TMDB has no without_original_language), and
    excluding Chinese also drops TMDB's separate Cantonese code."""

    RESULTS = [
        {"id": 1, "name": "English", "original_language": "en"},
        {"id": 2, "name": "Mandarin", "original_language": "zh"},
        {"id": 3, "name": "Cantonese", "original_language": "cn"},
        {"id": 4, "name": "Japanese", "original_language": "ja"},
        {"id": 5, "name": "Unknown"},
    ]

    async def _titles(self, exclude, category="trending"):
        trending = AsyncMock(return_value={"results": self.RESULTS, "page": 1, "total_pages": 1, "total_results": 5})
        with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="k")), \
             patch.object(media_router, "check_tmdb_key", lambda _k: True), \
             patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
             patch.object(media_router, "enrich_with_state", AsyncMock(side_effect=lambda db, uid, items: items)), \
             patch.object(media_router.tmdb, "get_trending_shows", trending):
            out = await media_router.get_tmdb_list(
                type=MediaType.series, category=category, page=1, genre=[], year=[], min_rating=None,
                status=None, original_language=None, network=None, company=None, collection=[],
                watch=[], arr=[], in_list=[], exclude_language=exclude, exclude_genre=[], my_rating=[], dropped=[],
                provider=[], offer=[],
                db=SimpleNamespace(execute=AsyncMock(return_value=_FakeExecResult())),
                current_user=SimpleNamespace(id=7),
            )
        return [r["title"] for r in out["results"]]

    async def test_no_exclusion_keeps_everything(self) -> None:
        self.assertEqual(len(await self._titles([])), 5)

    async def test_excluding_chinese_also_drops_cantonese(self) -> None:
        self.assertEqual(await self._titles(["zh"]), ["English", "Japanese", "Unknown"])

    async def test_several_languages_can_be_excluded(self) -> None:
        self.assertEqual(await self._titles(["zh", "ja"]), ["English", "Unknown"])

    async def test_codes_are_case_insensitive(self) -> None:
        self.assertEqual(await self._titles(["EN"]), ["Mandarin", "Cantonese", "Japanese", "Unknown"])


class TmdbListExcludeGenreTests(unittest.IsolatedAsyncioTestCase):
    """exclude_genre goes to TMDB discover as without_genres, and forces the
    discover path even for the plain trending category."""

    async def _call(self, media_type, exclude):
        disc = AsyncMock(return_value={"results": [], "page": 1, "total_pages": 1, "total_results": 0})
        name = "discover_movies" if media_type == MediaType.movie else "discover_shows"
        with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="k")), \
             patch.object(media_router, "check_tmdb_key", lambda _k: True), \
             patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
             patch.object(media_router.tmdb, name, disc), \
             patch.object(media_router.tmdb, "get_trending_movies", AsyncMock(return_value={"results": []})):
            await media_router.get_tmdb_list(
                type=media_type, category="trending", page=1, genre=[], year=[], min_rating=None,
                status=None, original_language=None, network=None, company=None, collection=[],
                watch=[], arr=[], in_list=[], exclude_language=[], exclude_genre=exclude, dropped=[],
                provider=[], offer=[],
                db=SimpleNamespace(execute=AsyncMock(return_value=_FakeExecResult())),
                current_user=SimpleNamespace(id=7),
            )
        return disc

    async def test_movie_exclusion_maps_names_to_ids(self) -> None:
        disc = await self._call(MediaType.movie, ["Horror", "Nope"])
        disc.assert_awaited()
        self.assertEqual(disc.await_args.kwargs["without_genre_ids"], [media_router.MOVIE_GENRE_IDS["Horror"]])

    async def test_show_exclusion_maps_names_to_ids(self) -> None:
        disc = await self._call(MediaType.series, ["Reality"])
        self.assertEqual(disc.await_args.kwargs["without_genre_ids"], [media_router.TV_GENRE_IDS["Reality"]])

    async def test_no_exclusion_passes_none(self) -> None:
        disc = await self._call(MediaType.movie, [])
        self.assertTrue(disc.await_count == 0)


class _ProfileRow(_FakeExecResult):
    """db.execute result for the profile lookup: (country, streaming_services)."""

    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class TmdbListStreamingFilterTests(unittest.IsolatedAsyncioTestCase):
    """provider=/offer= on /media/tmdb/list go to TMDB discover as
    with_watch_providers / with_watch_monetization_types, matched in the
    country from the user's profile (US without one), and force the discover
    path even for the plain trending category."""

    async def _call(self, media_type=MediaType.movie, provider=(), offer=(), profile=None, user=SimpleNamespace(id=7)):
        disc = AsyncMock(return_value={"results": [], "page": 1, "total_pages": 1, "total_results": 0})
        trending = AsyncMock(return_value={"results": [], "page": 1, "total_pages": 1, "total_results": 0})
        name = "discover_movies" if media_type == MediaType.movie else "discover_shows"
        trending_name = "get_trending_movies" if media_type == MediaType.movie else "get_trending_shows"
        execute = AsyncMock(return_value=_ProfileRow(profile))
        gs = SimpleNamespace(enable_logged_out_navigation=True, tmdb_api_key="k")
        with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="k")), \
             patch.object(media_router, "_get_global_settings", AsyncMock(return_value=gs)), \
             patch.object(media_router, "check_tmdb_key", lambda _k: True), \
             patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
             patch.object(media_router, "enrich_with_state", AsyncMock(side_effect=lambda db, uid, items: items)), \
             patch.object(media_router.tmdb, name, disc), \
             patch.object(media_router.tmdb, trending_name, trending):
            await media_router.get_tmdb_list(
                type=media_type, category="trending", page=1, genre=[], year=[], min_rating=None,
                status=None, original_language=None, network=None, company=None, collection=[],
                watch=[], arr=[], in_list=[], exclude_language=[], exclude_genre=[], my_rating=[], dropped=[],
                provider=list(provider), offer=list(offer),
                db=SimpleNamespace(execute=execute), current_user=user,
            )
        return disc, trending, execute

    @staticmethod
    def _profile_lookups(execute) -> int:
        return sum("user_profiles" in str(c.args[0]) for c in execute.await_args_list)

    async def test_providers_and_offers_go_to_discover_in_profile_country(self) -> None:
        disc, trending, _ = await self._call(provider=["8", "337"], offer=["flatrate"], profile=("DE", ["9"]))
        trending.assert_not_called()
        kw = disc.await_args.kwargs
        self.assertEqual(kw["watch_provider_ids"], [8, 337])
        self.assertEqual(kw["watch_monetization_types"], ["flatrate"])
        self.assertEqual(kw["watch_region"], "DE")

    async def test_shows_get_the_same_filter(self) -> None:
        disc, _, _ = await self._call(MediaType.series, provider=["15"], profile=("GB", []))
        kw = disc.await_args.kwargs
        self.assertEqual(kw["watch_provider_ids"], [15])
        self.assertIsNone(kw["watch_monetization_types"])
        self.assertEqual(kw["watch_region"], "GB")

    async def test_mine_expands_to_the_saved_services(self) -> None:
        disc, _, execute = await self._call(provider=["mine", "8"], profile=("DE", ["8", "1899"]))
        self.assertEqual(self._profile_lookups(execute), 1)
        self.assertEqual(disc.await_args.kwargs["watch_provider_ids"], [8, 1899])

    async def test_free_also_covers_ad_supported_offers(self) -> None:
        disc, _, _ = await self._call(offer=["free", "rent", "free"], profile=("DE", []))
        kw = disc.await_args.kwargs
        self.assertIsNone(kw["watch_provider_ids"])
        self.assertEqual(kw["watch_monetization_types"], ["free", "ads", "rent"])

    async def test_region_falls_back_to_us_without_a_profile_country(self) -> None:
        disc, _, _ = await self._call(provider=["8"], profile=(None, []))
        self.assertEqual(disc.await_args.kwargs["watch_region"], "US")

    async def test_region_falls_back_to_us_without_a_profile(self) -> None:
        disc, _, _ = await self._call(provider=["8"], profile=None)
        self.assertEqual(disc.await_args.kwargs["watch_region"], "US")

    async def test_anonymous_visitor_filters_in_us_and_mine_is_empty(self) -> None:
        disc, _, execute = await self._call(provider=["mine", "9"], user=None)
        self.assertEqual(self._profile_lookups(execute), 0)
        kw = disc.await_args.kwargs
        self.assertEqual(kw["watch_provider_ids"], [9])
        self.assertEqual(kw["watch_region"], "US")

    async def test_invalid_values_are_ignored(self) -> None:
        disc, _, _ = await self._call(provider=["netflix", "-3", "0", " 8 "], offer=["cinema"], profile=("DE", []))
        kw = disc.await_args.kwargs
        self.assertEqual(kw["watch_provider_ids"], [8])
        self.assertIsNone(kw["watch_monetization_types"])

    async def test_only_invalid_values_leave_the_filter_off(self) -> None:
        disc, trending, _ = await self._call(provider=["netflix"], offer=["cinema"], profile=("DE", []))
        disc.assert_not_called()
        trending.assert_awaited_once()

    async def test_mine_without_saved_services_leaves_the_filter_off(self) -> None:
        disc, trending, _ = await self._call(provider=["mine"], profile=("DE", None))
        disc.assert_not_called()
        trending.assert_awaited_once()

    async def test_no_streaming_filter_skips_the_profile_lookup(self) -> None:
        disc, trending, execute = await self._call()
        disc.assert_not_called()
        trending.assert_awaited_once()
        self.assertEqual(self._profile_lookups(execute), 0)


if __name__ == "__main__":
    unittest.main()


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class SearchMetadataLanguageTests(unittest.IsolatedAsyncioTestCase):
    """#417: search results showed TMDB's English title under a French poster."""

    def _fake_db(self, local_rows=()):
        db = SimpleNamespace()
        db.execute = AsyncMock(side_effect=lambda *_a, **_k: _Rows(list(local_rows)))
        return db

    async def _search(self, lang, db=None, local_title=None):
        tmdb_show = {
            "id": 42, "name": "Surveillant !" if lang == "fr" else "Discipline and Punish",
            "overview": "fr overview" if lang == "fr" else "en overview",
            "poster_path": "/p.jpg", "first_air_date": "2026-01-01",
        }
        search_shows = AsyncMock(return_value={"results": [tmdb_show], "total_pages": 1, "total_results": 1})
        with (
            patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=lang)),
            patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="key")),
            patch.object(media_router, "check_tmdb_key", return_value=True),
            patch.object(media_router, "enrich_with_state", AsyncMock()),
            patch.object(media_router.tmdb, "search_shows", search_shows),
        ):
            result = await media_router.search_media(
                q="Surveillant", type="series", year=None, page=1, in_library=False,
                db=db or self._fake_db(), current_user=SimpleNamespace(id=1),
            )
        return result, search_shows

    async def test_language_is_passed_to_tmdb(self):
        result, search_shows = await self._search("fr")
        self.assertEqual(search_shows.await_args.kwargs["language"], "fr")
        self.assertEqual(result["results"][0]["title"], "Surveillant !")

    async def test_no_language_leaves_the_default_call_alone(self):
        _, search_shows = await self._search(None)
        self.assertIsNone(search_shows.await_args.kwargs["language"])

    async def test_library_item_takes_the_localized_title(self):
        item = {"id": 7, "title": "Discipline and Punish", "overview": "en overview", "poster_path": None}
        db = self._fake_db()
        with patch.object(media_router, "format_media", return_value=item):
            # First query is the local-library lookup; later ones find nothing.
            db.execute = AsyncMock(side_effect=[
                SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [
                    SimpleNamespace(tmdb_id=42, media_type=MediaType.series, id=7),
                ])),
                _Rows([]),
                _Rows([]),
            ])
            with patch.object(media_router, "get_media_translations", AsyncMock(return_value={})):
                result, _ = await self._search("fr", db=db)
        self.assertEqual(result["results"][0]["title"], "Surveillant !")
        self.assertTrue(result["results"][0]["in_library"])

    async def test_stored_translation_wins_for_library_items(self):
        item = {"id": 7, "title": "Discipline and Punish", "overview": "x", "poster_path": None}
        db = self._fake_db()
        with patch.object(media_router, "format_media", return_value=item):
            db.execute = AsyncMock(side_effect=[
                SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [
                    SimpleNamespace(tmdb_id=42, media_type=MediaType.series, id=7),
                ])),
                _Rows([]),
                _Rows([]),
            ])
            stored = {7: {"title": "Surveillant (stocke)", "overview": None, "tagline": None, "poster_path": None}}
            with patch.object(media_router, "get_media_translations", AsyncMock(return_value=stored)):
                result, _ = await self._search("fr", db=db)
        self.assertEqual(result["results"][0]["title"], "Surveillant (stocke)")
