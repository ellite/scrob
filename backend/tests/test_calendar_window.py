from datetime import date

from routers.calendar import CALENDAR_WINDOW_DAYS, _seasons_to_scan, _trim_window


def _payload():
    return {
        "calendar": {
            "today": "2026-10-19",
            "entries": [
                {"air_date": "2026-10-12"},
                {"air_date": "2026-10-19"},
                {"air_date": "2026-11-01"},
                {"air_date": "2026-11-18"},
                {"air_date": "2027-01-10"},
            ],
        }
    }


def test_trim_window_keeps_today_plus_days_minus_one():
    # #467: today is day one, so a 14-day window ends on 2026-11-01.
    got = _trim_window(_payload(), 14)["calendar"]["entries"]
    assert [e["air_date"] for e in got] == ["2026-10-12", "2026-10-19", "2026-11-01"]


def test_trim_window_longer_horizon_and_untouched_cache():
    p = _payload()
    assert len(_trim_window(p, 30)["calendar"]["entries"]) == 3
    assert len(_trim_window(p, 31)["calendar"]["entries"]) == 4
    assert len(_trim_window(p, CALENDAR_WINDOW_DAYS)["calendar"]["entries"]) == 5
    assert len(p["calendar"]["entries"]) == 5


_WINDOW_START = date(2026, 10, 19)


def test_seasons_to_scan_includes_recently_aired_season_when_no_next_episode():
    # #518: the episode aired yesterday and TMDB has no dated next episode, so
    # next_episode_to_air is null - the calendar must still scan season 8.
    detail = {
        "next_episode_to_air": None,
        "last_episode_to_air": {"season_number": 8, "air_date": "2026-10-25"},
        "seasons": [{"season_number": 8}],
    }
    assert _seasons_to_scan(detail, _WINDOW_START) == {8}


def test_seasons_to_scan_skips_last_episode_older_than_the_window():
    detail = {
        "next_episode_to_air": None,
        "last_episode_to_air": {"season_number": 3, "air_date": "2026-09-01"},
        "seasons": [{"season_number": 3}],
    }
    assert _seasons_to_scan(detail, _WINDOW_START) == set()


def test_seasons_to_scan_combines_next_last_and_specials():
    detail = {
        "next_episode_to_air": {"season_number": 2, "air_date": "2026-11-02"},
        "last_episode_to_air": {"season_number": 1, "air_date": "2026-10-26"},
        "seasons": [{"season_number": 0}, {"season_number": 1}, {"season_number": 2}],
    }
    assert _seasons_to_scan(detail, _WINDOW_START) == {0, 1, 2}


# --- an incomplete calendar must not stick for the day (airing-today bug) -----

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from routers import calendar as calendar_router
from routers.calendar import CALENDAR_SCHEMA, INCOMPLETE_RETRY, _is_cache_fresh


def _row(age: timedelta, **payload):
    today = calendar_router._server_today().isoformat()
    body = {"schema": CALENDAR_SCHEMA, "today": today, "entries": [], **payload}
    return SimpleNamespace(payload=body, computed_at=calendar_router.utcnow() - age)


def test_complete_cache_stays_fresh_all_day():
    assert _is_cache_fresh(_row(timedelta(hours=3), failed_fetches=0))
    assert _is_cache_fresh(_row(timedelta(hours=3)))  # rows written before the field existed


def test_cache_with_failed_fetches_is_trusted_only_briefly():
    assert _is_cache_fresh(_row(INCOMPLETE_RETRY - timedelta(seconds=30), failed_fetches=5, shows_checked=10))
    assert not _is_cache_fresh(_row(INCOMPLETE_RETRY + timedelta(seconds=30), failed_fetches=5, shows_checked=10))


def test_a_stray_failing_show_does_not_force_recomputes():
    assert _is_cache_fresh(_row(INCOMPLETE_RETRY + timedelta(hours=1), failed_fetches=1, shows_checked=348))


def test_compute_calendar_counts_failed_provider_calls():
    shows = [
        SimpleNamespace(id=1, tmdb_id=10, tvdb_id=None, title="Down", poster_path=None, status="Returning Series"),
        SimpleNamespace(id=2, tmdb_id=20, tvdb_id=None, title="Up", poster_path=None, status="Returning Series"),
    ]

    async def light(tmdb_id, **kw):
        if tmdb_id == 10:
            raise RuntimeError("TMDB circuit breaker open")
        return {"name": "Up", "next_episode_to_air": {"season_number": 1, "air_date": "2099-01-01"}}

    async def season(tmdb_id, sn, **kw):
        return {"episodes": []}

    with patch.object(calendar_router, "_candidate_shows", AsyncMock(return_value=shows)), \
         patch("routers.media.get_user_tmdb_key", AsyncMock(return_value="k")), \
         patch("routers.media.check_tmdb_key", lambda k: True), \
         patch("routers.shows.get_user_tvdb_key", AsyncMock(return_value=None)), \
         patch("core.translations.get_user_metadata_language", AsyncMock(return_value=None)), \
         patch("core.tmdb.get_show_light", light), patch("core.tmdb.get_season", season), \
         patch.object(calendar_router, "get_order_keys_for_series", AsyncMock(return_value={})), \
         patch.object(calendar_router, "_watchlist_key", AsyncMock(return_value=[])), \
         patch.object(calendar_router, "_arr_configs", AsyncMock(return_value=(None, None))):
        payload = asyncio.run(calendar_router.compute_calendar(AsyncMock(), 1))

    assert payload["failed_fetches"] == 1
    assert payload["shows_checked"] == 2


# -- #396: watchlisted shows join the calendar --------------------------------

def _result(scalars=None, one=None):
    res = MagicMock()
    res.scalars.return_value.all.return_value = scalars or []
    res.scalar_one_or_none.return_value = one
    return res


def _show(id, tmdb_id, tvdb_id=None, status="Returning Series"):
    return SimpleNamespace(id=id, tmdb_id=tmdb_id, tvdb_id=tvdb_id, title=f"S{id}", poster_path=None,
                           status=status, canonical_source=None)


def _media(tmdb_id, tvdb_id=None, status="Returning Series"):
    return SimpleNamespace(tmdb_id=tmdb_id, tvdb_id=tvdb_id, title=f"M{tmdb_id or tvdb_id}",
                           poster_path="p.jpg", status=status)


def test_watchlisted_shows_join_the_candidates():
    tracked = _show(1, 100)
    known_unwatched = _show(2, 200)
    db = AsyncMock()
    db.execute.side_effect = [
        _result([tracked]),                       # collected/watched shows
        _result(one=None),                        # user settings
        _result([known_unwatched]),               # Show rows of watchlisted shows
    ]
    watchlisted = [_media(100), _media(200), _media(300), _media(None, tvdb_id=900), _media(400, status="Ended")]
    with patch.object(calendar_router, "_watchlisted_series", AsyncMock(return_value=watchlisted)):
        shows = asyncio.run(calendar_router._candidate_shows(db, 1))

    by_key = {(s.tmdb_id, s.tvdb_id): s for s in shows}
    assert set(by_key) == {(100, None), (200, None), (300, None), (None, 900)}
    assert by_key[(100, None)]._calendar_from_watchlist is False   # tracked anyway
    assert by_key[(200, None)]._calendar_from_watchlist is True
    stand_in = by_key[(300, None)]
    assert stand_in.id is None and stand_in._calendar_from_watchlist is True
    tvdb_only = by_key[(None, 900)]
    assert calendar_router._is_tvdb_show(tvdb_only)


def test_cache_is_stale_when_the_watchlist_changed():
    row = _row(timedelta(hours=1))
    row.payload["watchlist_key"] = [1, 2]
    assert _is_cache_fresh(row, [1, 2])
    assert not _is_cache_fresh(row, [1, 2, 3])
    assert _is_cache_fresh(row)  # callers that don't check the watchlist


def test_cached_only_request_checks_the_watchlist_key():
    row = _row(timedelta(hours=1))
    row.payload["watchlist_key"] = [7]
    db = AsyncMock()
    found = MagicMock()
    found.scalars.return_value.first.return_value = row
    db.execute.return_value = found
    with patch.object(calendar_router, "_watchlist_key", AsyncMock(return_value=[7])) as key, \
         patch.object(calendar_router, "_resolve_watch_status", AsyncMock()), \
         patch.object(calendar_router, "_apply_arr", AsyncMock(side_effect=lambda db, uid, result, *a: result)):
        result = asyncio.run(calendar_router.get_calendar(
            cached_only=True, sonarr_only=False, sonarr_monitored=False, days=14,
            db=db, current_user=SimpleNamespace(id=1),
        ))
    key.assert_awaited_once_with(db, 1)
    assert result["cached"] is True
