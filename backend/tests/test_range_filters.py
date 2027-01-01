"""Range sliders in the filter panel: year, TMDB rating, runtime and My Rating
as from/to ranges on My Collection (SQL) and Explore (TMDB discover, My Rating
locally)."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import column
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from core import tmdb
from core.range_filter import (
    NO_RANGE, in_range, my_rating_range, range_bounds, range_clauses, rating_range, runtime_range,
    tmdb_date_bounds, year_clauses, year_range,
)
from models.base import MediaType
from models.collection import Collection
from models.media import Media
from models.show import Show
from models.users import User
import routers.media as media_router
from routers.media import _apply_local_filters, list_media
from routers.shows import list_shows

_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


class _Result:
    def __init__(self, *, count=None, items=None):
        self.count, self.items = count, items or []

    def scalar_one(self):
        return self.count

    def scalars(self):
        return self

    def all(self):
        return self.items

    def first(self):
        return None


class RangeRuleTests(unittest.TestCase):
    def test_no_values_is_no_range(self):
        self.assertEqual(range_bounds(None, None, 1, 10), NO_RANGE)

    def test_values_are_clamped_and_a_reversed_pair_is_swapped(self):
        self.assertEqual(range_bounds(9, 3, 1, 10), (3, 9))
        self.assertEqual(range_bounds(-4, 12, 0, 20), (None, 12))
        self.assertEqual(range_bounds(5, 99, 1, 10), (5, None))

    def test_an_end_on_its_limit_is_open(self):
        self.assertEqual(rating_range(1, 8), (None, 8))
        self.assertEqual(rating_range(6, 10), (6, None))
        self.assertEqual(rating_range(1, 10), NO_RANGE)
        self.assertEqual(my_rating_range(1, 10), NO_RANGE)
        self.assertEqual(runtime_range(0, 90), (None, 90))

    def test_runtime_has_no_ceiling(self):
        self.assertEqual(runtime_range(None, 240), (None, 240))
        self.assertEqual(runtime_range(300, None), (300, None))

    def test_min_rating_is_the_lower_end_unless_rating_from_is_given(self):
        self.assertEqual(rating_range(None, None, 7), (7, None))
        self.assertEqual(rating_range(5, None, 7), (5, None))
        self.assertEqual(rating_range(None, 8, 7), (7, 8))

    def test_year_range_is_only_ordered(self):
        self.assertEqual(year_range(2010, 1990), (1990, 2010))
        self.assertEqual(year_range(None, 1999), (None, 1999))

    def test_clauses_need_a_value_and_are_inclusive(self):
        self.assertEqual(range_clauses(column("x"), NO_RANGE), [])
        sql = " AND ".join(str(c.compile(compile_kwargs={"literal_binds": True})) for c in range_clauses(column("x"), (3, 8)))
        self.assertEqual(sql, "x IS NOT NULL AND x >= 3 AND x <= 8")

    def test_year_clauses_compare_the_year_prefix_and_skip_empty_dates(self):
        self.assertEqual(year_clauses(column("d"), NO_RANGE), [])
        sql = " AND ".join(str(c.compile(compile_kwargs={"literal_binds": True})) for c in year_clauses(column("d"), (1990, None)))
        self.assertIn("d IS NOT NULL", sql)
        self.assertIn("d != ''", sql)
        self.assertIn("substr(d, 1, 4) >= '1990'", sql)
        self.assertNotIn("<=", sql)

    def test_tmdb_date_bounds_cover_whole_years(self):
        self.assertEqual(tmdb_date_bounds((1990, 1999)), ("1990-01-01", "1999-12-31"))
        self.assertEqual(tmdb_date_bounds((None, 1999)), (None, "1999-12-31"))
        self.assertEqual(tmdb_date_bounds(NO_RANGE), (None, None))

    def test_in_range(self):
        self.assertTrue(in_range(None, NO_RANGE))
        self.assertFalse(in_range(None, (None, 8)))
        self.assertTrue(in_range(8, (None, 8)))
        self.assertFalse(in_range(9, (None, 8)))
        self.assertFalse(in_range(2, (3, None)))


class CollectionRangeQueryTests(unittest.IsolatedAsyncioTestCase):
    async def _movies(self, **ranges):
        db = SimpleNamespace(execute=AsyncMock(side_effect=[_Result(count=0), _Result(items=[])]))
        with patch("routers.media.enrich_with_state", AsyncMock()), \
             patch("routers.media.get_user_metadata_language", AsyncMock(return_value=None)):
            await list_media(
                type=MediaType.movie, sort="title", page=1, page_size=30, genre=[], year=[], watched=[],
                my_rating=[], in_list=None, db=db, current_user=SimpleNamespace(id=42), **ranges,
            )
        return _sql(db.execute.await_args_list[0].args[0])

    async def _shows(self, **ranges):
        db = SimpleNamespace(execute=AsyncMock(side_effect=[_Result(count=0), _Result(items=[])]))
        with patch("routers.shows.enrich_with_state", AsyncMock()), \
             patch("routers.shows.get_user_metadata_language", AsyncMock(return_value=None), create=True):
            await list_shows(
                db=db, current_user=SimpleNamespace(id=42), sort="title", page=1, page_size=30, genre=[],
                year=[], status=[], watched=[], my_rating=[], in_list=None, **ranges,
            )
        return _sql(db.execute.await_args_list[0].args[0])

    async def test_movies_without_ranges_add_no_range_clause(self):
        sql = await self._movies()
        self.assertNotIn("substr(", sql)
        self.assertNotIn("media.runtime", sql)
        self.assertNotIn("media.tmdb_rating >=", sql)

    async def test_movie_year_rating_and_runtime_ranges(self):
        sql = await self._movies(year_from=1990, year_to=1999, rating_from=6, rating_to=8, runtime_from=80, runtime_to=120)
        self.assertIn("substr(media.release_date, 1, 4) >= '1990'", sql)
        self.assertIn("substr(media.release_date, 1, 4) <= '1999'", sql)
        self.assertIn("media.tmdb_rating >= 6", sql)
        self.assertIn("media.tmdb_rating <= 8", sql)
        self.assertIn("media.runtime >= 80", sql)
        self.assertIn("media.runtime <= 120", sql)

    async def test_movie_my_rating_range_is_user_scoped_and_ignores_season_ratings(self):
        sql = await self._movies(my_rating_from=7, my_rating_to=9)
        self.assertIn("ratings.user_id = 42", sql)
        self.assertIn("ratings.season_number IS NULL", sql)
        self.assertIn("floor(ratings.rating + 0.5) >= 7", sql)
        self.assertIn("floor(ratings.rating + 0.5) <= 9", sql)

    async def test_movie_full_my_rating_range_filters_nothing(self):
        self.assertNotIn("ratings", await self._movies(my_rating_from=1, my_rating_to=10))

    async def test_shows_without_ranges_add_no_range_clause(self):
        sql = await self._shows()
        self.assertNotIn("avg(", sql)
        self.assertNotIn("substr(", sql)
        self.assertNotIn("shows.tmdb_rating >=", sql)

    async def test_show_ranges_use_first_air_date_rating_and_average_episode_runtime(self):
        sql = await self._shows(year_from=2000, rating_to=7, runtime_from=40, runtime_to=60)
        self.assertIn("substr(shows.first_air_date, 1, 4) >= '2000'", sql)
        self.assertIn("shows.tmdb_rating <= 7", sql)
        # Effective runtime: the column, else tmdb_data['runtime'] (core.media_runtime).
        self.assertIn("avg(coalesce(media.runtime, CAST(nullif(CAST(media.tmdb_data['runtime'] AS TEXT), 'null') AS INTEGER)))", sql)
        self.assertIn("WHERE media.show_id = shows.id AND media.media_type = 'episode')", sql)
        self.assertIn("media.show_id = shows.id", sql)
        self.assertRegex(sql, r"\) >= 40")
        self.assertRegex(sql, r"\) <= 60")

    async def test_show_my_rating_range(self):
        sql = await self._shows(my_rating_from=8)
        self.assertRegex(sql, r"floor\(\(SELECT max\(ratings.rating\)[\s\S]*\) \+ 0.5\) >= 8")


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class CollectionShowRuntimeDataTests(unittest.IsolatedAsyncioTestCase):
    """Episode runtime filter against real rows (SQLite): an episode whose
    runtime only sits in tmdb_data['runtime'] still counts."""

    async def asyncSetUp(self):
        import models  # noqa: F401
        from models.base import Base

        self.engine = create_async_engine("sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        async with self.Session() as db:
            db.add(User(id=1, username="me", email="me@x", password_hash="x", api_key="k1"))
            db.add_all([Show(id=10, tmdb_id=100, title="Json Only"), Show(id=11, tmdb_id=101, title="Column"),
                        Show(id=12, tmdb_id=102, title="Unknown")])
            await db.flush()
            episodes = [
                # Runtime only in the cached TMDB data (common for episodes).
                Media(media_type=MediaType.episode, title="J1", show_id=10, season_number=1, episode_number=1, tmdb_data={"runtime": 45}),
                Media(media_type=MediaType.episode, title="C1", show_id=11, season_number=1, episode_number=1, runtime=22, tmdb_data={}),
                Media(media_type=MediaType.episode, title="U1", show_id=12, season_number=1, episode_number=1, tmdb_data={"runtime": None}),
            ]
            db.add_all(episodes)
            await db.flush()
            db.add_all([Collection(user_id=1, media_id=e.id) for e in episodes])
            await db.commit()

    async def _titles(self, **ranges):
        async with self.Session() as db:
            with patch("routers.shows.enrich_with_state", AsyncMock()), \
                 patch("routers.shows.get_user_metadata_language", AsyncMock(return_value=None)):
                out = await list_shows(
                    db=db, current_user=SimpleNamespace(id=1), sort="title", page=1, page_size=30, genre=[],
                    year=[], status=[], watched=[], my_rating=[], in_list=None, **ranges,
                )
        return sorted(r["title"] for r in out["results"])

    async def test_runtime_from_tmdb_data_counts(self):
        self.assertEqual(await self._titles(runtime_from=40), ["Json Only"])

    async def test_runtime_column_still_counts(self):
        self.assertEqual(await self._titles(runtime_to=30), ["Column"])

    async def test_no_runtime_never_matches_an_active_range(self):
        self.assertEqual(await self._titles(runtime_from=1), ["Column", "Json Only"])

    async def test_without_range_every_show_is_listed(self):
        self.assertEqual(await self._titles(), ["Column", "Json Only", "Unknown"])


class RangeParamValidationTests(unittest.IsolatedAsyncioTestCase):
    """The range params through real HTTP requests (FastAPI validation)."""

    async def asyncSetUp(self):
        from fastapi import FastAPI
        from db import get_db
        from dependencies import get_current_user_or_api_key, get_optional_user_or_api_key
        from routers import media, shows

        app = FastAPI()
        app.include_router(media.router, prefix="/media")
        app.include_router(shows.router, prefix="/shows")

        async def _override_db():
            yield SimpleNamespace(execute=AsyncMock(return_value=_Result(count=0)))

        user = SimpleNamespace(id=42)
        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_user_or_api_key] = lambda: user
        app.dependency_overrides[get_optional_user_or_api_key] = lambda: user
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        for target in ("routers.media.enrich_with_state", "routers.shows.enrich_with_state",
                       "routers.media.get_user_metadata_language", "routers.shows.get_user_metadata_language"):
            patcher = patch(target, AsyncMock(return_value=None))
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_valid_ranges_are_accepted(self):
        qs = "year_from=1990&year_to=1999&rating_from=6.5&rating_to=8&runtime_from=0&runtime_to=240&my_rating_from=1&my_rating_to=10"
        for path in ("/media?type=movie&", "/shows?"):
            r = await self.client.get(path + qs)
            self.assertEqual(r.status_code, 200, (path, r.text))

    async def test_out_of_bounds_and_nan_are_rejected(self):
        bad = ["rating_from=nan", "rating_to=inf", "rating_from=11", "rating_to=-1", "year_from=0", "year_to=10000",
               "runtime_from=-1", "runtime_to=10001", "my_rating_from=0", "my_rating_to=11"]
        for path in ("/media?type=movie&", "/shows?", "/media/tmdb/list?type=movie&"):
            for q in bad:
                r = await self.client.get(path + q)
                self.assertEqual(r.status_code, 422, (path, q, r.status_code))


class DiscoverRangeParamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmdb._cache._store.clear()

    async def _params(self, call):
        captured = []

        def handler(request):
            captured.append(dict(request.url.params))
            return httpx.Response(200, json={"results": [], "page": 1, "total_pages": 1})

        transport = httpx.MockTransport(handler)
        with patch.object(tmdb.httpx, "AsyncClient", side_effect=lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw)):
            await call()
        return captured[0]

    async def test_movie_ranges_become_gte_lte_params(self):
        p = await self._params(lambda: tmdb.discover_movies(
            api_key="k", date_bounds=("1990-01-01", "1999-12-31"), rating_bounds=(6, None), runtime_bounds=(None, 120),
        ))
        self.assertEqual(p["primary_release_date.gte"], "1990-01-01")
        self.assertEqual(p["primary_release_date.lte"], "1999-12-31")
        self.assertEqual(p["vote_average.gte"], "6")
        self.assertNotIn("vote_average.lte", p)
        self.assertEqual(p["with_runtime.lte"], "120")
        # Only an upper end: TMDB's unknown runtime (0) is left out.
        self.assertEqual(p["with_runtime.gte"], "1")

    async def test_show_ranges_use_first_air_date(self):
        p = await self._params(lambda: tmdb.discover_shows(
            api_key="k", date_bounds=(None, "2005-12-31"), rating_bounds=(None, 8), runtime_bounds=(20, 45),
        ))
        self.assertEqual(p["first_air_date.lte"], "2005-12-31")
        self.assertNotIn("first_air_date.gte", p)
        self.assertEqual(p["vote_average.lte"], "8")
        self.assertEqual(p["with_runtime.gte"], "20")
        self.assertEqual(p["with_runtime.lte"], "45")

    async def test_no_ranges_no_params(self):
        p = await self._params(lambda: tmdb.discover_movies(api_key="k"))
        self.assertFalse([k for k in p if k.endswith((".gte", ".lte")) and k != "vote_count.gte"])


class ExploreRangeTests(unittest.IsolatedAsyncioTestCase):
    BASE = dict(
        category="trending", page=1, genre=[], year=[], min_rating=None, status=None, original_language=None,
        network=None, company=None, collection=[], watch=[], arr=[], in_list=[], exclude_language=[],
        exclude_genre=[], my_rating=[], dropped=[],
    )

    async def _call(self, media_type=MediaType.movie, user=SimpleNamespace(id=7), results=(), **kwargs):
        page = {"results": list(results), "page": 1, "total_pages": 1, "total_results": len(results)}
        disc = AsyncMock(return_value=page)
        trending = AsyncMock(return_value=page)
        name = "discover_movies" if media_type == MediaType.movie else "discover_shows"
        trend_name = "get_trending_movies" if media_type == MediaType.movie else "get_trending_shows"
        enrich = AsyncMock(side_effect=lambda db, uid, items: [i.update(user_rating=r["user_rating"]) for i, r in zip(items, results)])
        with patch.object(media_router, "get_user_tmdb_key", AsyncMock(return_value="k")), \
             patch.object(media_router, "check_tmdb_key", lambda _k: True), \
             patch.object(media_router, "_get_global_settings", AsyncMock(return_value=SimpleNamespace(
                 enable_logged_out_navigation=True, tmdb_api_key="k"))), \
             patch.object(media_router, "get_user_metadata_language", AsyncMock(return_value=None)), \
             patch.object(media_router, "enrich_with_state", enrich), \
             patch.object(media_router.tmdb, name, disc), \
             patch.object(media_router.tmdb, trend_name, trending):
            out = await media_router.get_tmdb_list(
                type=media_type, db=SimpleNamespace(execute=AsyncMock(return_value=_Result())), current_user=user,
                **{**self.BASE, **kwargs},
            )
        return disc, trending, out

    async def test_no_range_keeps_the_plain_list(self):
        disc, trending, _ = await self._call()
        disc.assert_not_called()
        trending.assert_awaited()

    async def test_ranges_go_to_discover(self):
        disc, trending, _ = await self._call(year_from=1990, year_to=1999, rating_from=6, runtime_to=120)
        trending.assert_not_called()
        kw = disc.await_args.kwargs
        self.assertEqual(kw["date_bounds"], ("1990-01-01", "1999-12-31"))
        self.assertEqual(kw["rating_bounds"], (6, None))
        self.assertEqual(kw["runtime_bounds"], (None, 120))

    async def test_each_range_alone_switches_to_discover(self):
        for kwargs in ({"year_to": 2000}, {"rating_to": 8}, {"runtime_from": 30}):
            disc, _, _ = await self._call(media_type=MediaType.series, **kwargs)
            disc.assert_awaited()

    async def test_min_rating_still_works_as_the_lower_end(self):
        disc, _, _ = await self._call(min_rating=7.0)
        self.assertEqual(disc.await_args.kwargs["rating_bounds"], (7.0, None))

    async def test_full_ranges_keep_the_plain_list(self):
        disc, trending, _ = await self._call(rating_from=1, rating_to=10, runtime_from=0)
        disc.assert_not_called()
        trending.assert_awaited()

    async def test_my_rating_range_filters_locally(self):
        results = [
            {"id": 1, "title": "Seven", "user_rating": 7.0},
            {"id": 2, "title": "Nine half", "user_rating": 8.5},
            {"id": 3, "title": "Unrated", "user_rating": None},
            {"id": 4, "title": "Three", "user_rating": 3.0},
        ]
        _, _, out = await self._call(results=results, my_rating_from=7, my_rating_to=9)
        self.assertEqual([r["title"] for r in out["results"]], ["Seven", "Nine half"])

    async def test_my_rating_range_is_ignored_without_a_user(self):
        results = [{"id": 1, "title": "Any", "user_rating": None}]
        _, _, out = await self._call(user=None, results=results, my_rating_from=7)
        self.assertEqual([r["title"] for r in out["results"]], ["Any"])

    def test_local_filter_without_range_keeps_unrated(self):
        items = [{"user_rating": None}, {"user_rating": 5.0}]
        self.assertEqual(len(_apply_local_filters(items, [], [], [])), 2)
        self.assertEqual(len(_apply_local_filters(items, [], [], [], my_rating_bounds=(None, 6))), 1)


if __name__ == "__main__":
    unittest.main()
