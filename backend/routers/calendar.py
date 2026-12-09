"""Episode calendar: real per-day schedule for the last 7 days and next 14
days, for shows the user is collecting or watching (#194, #433).

The original attempt at this (#243) built the calendar from each show's
next_episode_to_air/last_episode_to_air - single TMDB pointers, not a real
per-day list, so a multi-episode drop only ever showed one entry and the
calendar had gaps. This version fetches the actual season episode list (with
a real air_date per episode) for each candidate show's currently-airing
season and filters that to the target window instead.

Building it costs two TMDB calls per followed, still-running show (show
details for next_episode_to_air, then that season's full episode list), so
the computed payload is cached whole in user_calendar_cache and recomputed at
most once per TTL or on explicit refresh. cached_only=true (used by pages
that must render instantly) never waits on TMDB: it serves whatever cache
exists and warms it in the background otherwise.

When Radarr is configured, its own release calendar (in cinemas / digital /
physical) is merged in as movie entries (#501) - one extra request per
compute, and nothing changes for users without Radarr.
"""

import asyncio
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import settings
from core.episode_order import get_order_keys_for_series, get_positions_for_series
from db import get_db
from dependencies import get_current_user_or_api_key
from models.base import MediaType
from models.calendar_cache import UserCalendarCache
from models.collection import Collection
from models.events import WatchEvent
from models.lists import List as ListModel, ListItem
from models.media import Media
from models.show import Show
from models.users import User, UserSettings
from core.timeutil import utcnow

router = APIRouter()

CALENDAR_TTL = timedelta(hours=24)
# How long a calendar computed with failed provider calls is trusted.
INCOMPLETE_RETRY = timedelta(minutes=5)
INCOMPLETE_MIN_RATIO = 0.05
# 10: Radarr movie entries; upstream's 9 (watchlist shows) cached none, so a
# cached 9 payload must be recomputed.
CALENDAR_SCHEMA = 10
# The cached payload always covers the longest horizon a user can pick (#467);
# GET /calendar trims it down to the requested number of days.
CALENDAR_WINDOW_DAYS = 90
CALENDAR_DEFAULT_DAYS = 14
CALENDAR_LOOKBACK_DAYS = 7
FETCH_CONCURRENCY = 8

_computing: set[int] = set()


def _server_today() -> date:
    """Server-configured TZ (same reference used everywhere else that syncs/
    dates against a single instance-wide clock) - not a per-browser value. A
    naive UTC boundary would put "today" off by a day near midnight in the
    server's real timezone."""
    try:
        tz = ZoneInfo(settings.tz)
    except (ZoneInfoNotFoundError, KeyError):
        tz = ZoneInfo("UTC")
    return datetime.now(tz).date()


async def _watchlisted_series(db: AsyncSession, user_id: int) -> list[Media]:
    """Whole shows on the user's native watchlist (#396). Season items count
    as their show: a season on the watchlist is still a show worth seeing
    premieres for."""
    return list((await db.execute(
        select(Media)
        .join(ListItem, ListItem.media_id == Media.id)
        .join(ListModel, ListModel.id == ListItem.list_id)
        .where(
            ListModel.user_id == user_id,
            ListModel.is_watchlist == True,  # noqa: E712
            Media.media_type == MediaType.series,
            or_(Media.tmdb_id.isnot(None), Media.tvdb_id.isnot(None)),
        )
        .distinct()
    )).scalars().all())


async def _watchlist_key(db: AsyncSession, user_id: int) -> list[int]:
    """The watchlisted shows a cached calendar was built from, so a payload
    computed before a show was added or removed is recomputed rather than
    served for up to a day."""
    rows = (await db.execute(
        select(Media.id)
        .join(ListItem, ListItem.media_id == Media.id)
        .join(ListModel, ListModel.id == ListItem.list_id)
        .where(
            ListModel.user_id == user_id,
            ListModel.is_watchlist == True,  # noqa: E712
            Media.media_type == MediaType.series,
        )
        .distinct()
    )).scalars().all()
    return sorted(rows)


class _WatchlistShow:
    """Stand-in for a Show row when a watchlisted show has never been synced,
    watched or opened, so no Show exists yet. Carries just what the calendar
    fetch reads. id is None: nothing local can be collected or watched."""

    def __init__(self, media: Media):
        self.id = None
        self.tmdb_id = media.tmdb_id
        self.tvdb_id = media.tvdb_id
        self.title = media.title
        self.poster_path = media.poster_path
        self.status = media.status
        self.canonical_source = None if media.tmdb_id else "tvdb"


async def _candidate_shows(db: AsyncSession, user_id: int) -> list[Show]:
    """Shows the user is either collecting or has watched at least one
    episode of - the "no Plex connected" case still needs to show up via
    watch history alone (Trakt/manual import/etc.), not just synced library
    collection."""
    collected_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Media.show_id.isnot(None), Media.media_type == MediaType.episode)
        .distinct()
    )
    watched_show_ids = (
        select(Media.show_id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id, WatchEvent.completed == True,
            Media.show_id.isnot(None), Media.media_type == MediaType.episode,
        )
        .distinct()
    )
    # A show added to a list as a whole (no episodes collected/watched yet)
    # still has its own series-type Media row if it was ever added that way.
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Media.media_type == MediaType.series, Media.tmdb_id.isnot(None))
        .distinct()
    )
    shows = (await db.execute(
        select(Show).where(or_(
            Show.id.in_(collected_show_ids),
            Show.id.in_(watched_show_ids),
            Show.tmdb_id.in_(direct_series_tmdb_ids),
        ))
    )).scalars().all()

    user_settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    user_settings = user_settings_result.scalar_one_or_none()
    dropped_show_ids = set(user_settings.dropped_shows or []) if user_settings else set()

    # Watchlisted shows join in even if nothing is collected or watched yet,
    # so a premiere of something you mean to start isn't missed (#396).
    tracked_ids = {s.id for s in shows}
    by_tmdb = {s.tmdb_id: s for s in shows if s.tmdb_id}
    by_tvdb = {s.tvdb_id: s for s in shows if s.tvdb_id}
    watchlisted = await _watchlisted_series(db, user_id)
    wl_tmdb = {m.tmdb_id for m in watchlisted if m.tmdb_id}
    wl_tvdb = {m.tvdb_id for m in watchlisted if m.tvdb_id and not m.tmdb_id}
    if wl_tmdb or wl_tvdb:
        conditions = []
        if wl_tmdb:
            conditions.append(Show.tmdb_id.in_(wl_tmdb))
        if wl_tvdb:
            conditions.append(Show.tvdb_id.in_(wl_tvdb))
        for show in (await db.execute(select(Show).where(or_(*conditions)))).scalars().all():
            if show.id not in tracked_ids:
                shows.append(show)
                by_tmdb.setdefault(show.tmdb_id, show)
                if show.tvdb_id:
                    by_tvdb.setdefault(show.tvdb_id, show)
        for media in watchlisted:
            known = by_tmdb.get(media.tmdb_id) if media.tmdb_id else by_tvdb.get(media.tvdb_id)
            if known is None:
                stand_in = _WatchlistShow(media)
                shows.append(stand_in)
                if media.tmdb_id:
                    by_tmdb[media.tmdb_id] = stand_in
                else:
                    by_tvdb[media.tvdb_id] = stand_in
    for show in shows:
        show._calendar_from_watchlist = show.id not in tracked_ids if show.id is not None else True

    return [
        s for s in shows
        if (s.tmdb_id or s.tvdb_id) and (s.status or "") not in ("Ended", "Canceled") and s.id not in dropped_show_ids
    ]


def _is_tvdb_show(show: Show) -> bool:
    """A show whose season/episode numbers are TheTVDB's own (no TMDB
    counterpart, or explicitly TVDB-canonical) - scheduled from TheTVDB, never
    TMDB."""
    return bool(show.tvdb_id) and (show.canonical_source == "tvdb" or not show.tmdb_id)


async def _resolve_watch_status(db: AsyncSession, user_id: int, entries: list[dict]) -> None:
    """Merges live collected/watched flags onto entries in place - local-DB
    only, no TMDB calls, so it's cheap enough to run on every request
    (cache hit or not). An episode with no local Media row at all just
    hasn't been scanned/aired into the library yet, which is the normal
    case for anything upcoming. Radarr movie entries are matched by their
    TMDB id the same way."""
    show_ids = {e["show_id"] for e in entries if e.get("show_id") is not None}
    movie_tmdb_ids = {
        e["movie_tmdb_id"] for e in entries if e.get("entry_type") == "movie" and e.get("movie_tmdb_id")
    }
    media_by_key: dict[tuple, int] = {}
    if show_ids:
        media_rows = (await db.execute(
            select(Media.show_id, Media.season_number, Media.episode_number, Media.id)
            .where(Media.show_id.in_(show_ids), Media.media_type == MediaType.episode)
        )).all()
        media_by_key = {(sid, sn, en): mid for sid, sn, en, mid in media_rows}
    movie_by_tmdb: dict[int, int] = {}
    if movie_tmdb_ids:
        movie_by_tmdb = dict((await db.execute(
            select(Media.tmdb_id, Media.id)
            .where(Media.tmdb_id.in_(movie_tmdb_ids), Media.media_type == MediaType.movie)
        )).all())
    media_ids = [*media_by_key.values(), *movie_by_tmdb.values()]
    collected_ids: set[int] = set()
    watched_ids: set[int] = set()
    if media_ids:
        collected_ids = {
            r[0] for r in (await db.execute(
                select(Collection.media_id).where(Collection.media_id.in_(media_ids), Collection.user_id == user_id)
            )).all()
        }
        watched_ids = {
            r[0] for r in (await db.execute(
                select(WatchEvent.media_id).where(
                    WatchEvent.media_id.in_(media_ids), WatchEvent.user_id == user_id, WatchEvent.completed == True,
                )
            )).all()
        }
    for e in entries:
        if e.get("entry_type") == "movie":
            media_id = movie_by_tmdb.get(e.get("movie_tmdb_id"))
        else:
            media_id = media_by_key.get((e.get("show_id"), e["season_number"], e["episode_number"]))
        e["collected"] = media_id in collected_ids if media_id else False
        e["watched"] = media_id in watched_ids if media_id else False


# Radarr's three release kinds, in the order a movie normally reaches them.
_RADARR_RELEASES = (
    ("inCinemas", "cinema"),
    ("digitalRelease", "digital"),
    ("physicalRelease", "physical"),
)
_TMDB_IMAGE = re.compile(r"^https?://image\.tmdb\.org/t/p/[^/]+(/.+)$")


def _radarr_poster(images: object) -> str | None:
    """Poster from Radarr's image list. A TMDB URL is reduced to its path so
    the frontend serves it through the usual proxy at a small size; Radarr's
    own /MediaCover paths aren't reachable from the browser and are skipped."""
    if not isinstance(images, list):
        return None
    for image in images:
        if not isinstance(image, dict) or image.get("coverType") != "poster":
            continue
        url = image.get("remoteUrl")
        if not isinstance(url, str):
            continue
        tmdb = _TMDB_IMAGE.match(url)
        if tmdb:
            return tmdb.group(1)
        if url.startswith(("http://", "https://")):
            return url
    return None


def _radarr_calendar_entries(rows: list[dict], start: date, end: date) -> list[dict]:
    """One movie entry per Radarr release date that falls inside the window."""
    out = []
    for movie in rows:
        if not isinstance(movie, dict):
            continue
        for field, release_type in _RADARR_RELEASES:
            value = movie.get(field)
            air_date = value[:10] if isinstance(value, str) else None
            try:
                day = date.fromisoformat(air_date) if air_date else None
            except ValueError:
                day = None
            if not day or not (start <= day <= end):
                continue
            out.append({
                "entry_type": "movie",
                "release_type": release_type,
                "air_date": air_date,
                "movie_tmdb_id": movie.get("tmdbId"),
                "show_id": None,
                "show_tmdb_id": None,
                "show_tvdb_id": None,
                "show_title": movie.get("title") or movie.get("originalTitle"),
                "poster_path": _radarr_poster(movie.get("images")),
                "season_number": None,
                "episode_number": None,
                "episode_name": None,
            })
    return out


def _seasons_to_scan(detail: dict, window_start: date) -> set[int]:
    """Season numbers worth fetching for one show's calendar entries.

    next_episode_to_air names the season still to come. Right after an episode
    airs TMDB often has no dated next episode at all (the rest of the season is
    undated), so that pointer is null and the episode that aired today or
    yesterday would vanish from the calendar even though it is well inside the
    lookback window - so the season of last_episode_to_air is scanned too
    whenever that episode aired inside the window (#518)."""
    season_numbers: set[int] = set()
    next_ep = detail.get("next_episode_to_air")
    if next_ep and next_ep.get("season_number") is not None:
        season_numbers.add(next_ep["season_number"])
    last_ep = detail.get("last_episode_to_air")
    if (
        last_ep
        and last_ep.get("season_number") is not None
        and (last_ep.get("air_date") or "") >= window_start.isoformat()
    ):
        season_numbers.add(last_ep["season_number"])
    # Specials (season 0) never surface as next_episode_to_air, so pull
    # that season explicitly whenever the show has one and scan it for
    # anything landing in the window too (#333).
    if any((s or {}).get("season_number") == 0 for s in detail.get("seasons") or []):
        season_numbers.add(0)
    return season_numbers


async def compute_calendar(db: AsyncSession, user_id: int) -> dict:
    from core import tmdb as tmdb_client
    from core import tvdb as tvdb_client
    from core import radarr as radarr_client
    from core.translations import get_user_metadata_language
    from routers.media import check_tmdb_key, get_user_tmdb_key
    from routers.shows import get_user_tvdb_key

    # Handed back in the payload too, so the frontend's Today/Yesterday/
    # Tomorrow labels use this same reference instead of the viewer's own
    # browser clock.
    today = _server_today()

    candidates = await _candidate_shows(db, user_id)
    radarr_cfg, _sonarr_cfg = await _arr_configs(db, user_id)
    watchlist_key = await _watchlist_key(db, user_id)

    api_key = await get_user_tmdb_key(db, user_id)
    tvdb_api_key = await get_user_tvdb_key(db, user_id)
    tmdb_ok = check_tmdb_key(api_key)
    # Each show is scheduled from the provider it's numbered by; a provider
    # with no usable key just drops its shows instead of blanking the calendar.
    candidates = [
        s for s in candidates
        if (tvdb_api_key if _is_tvdb_show(s) else (tmdb_ok and s.tmdb_id))
    ]
    if not candidates and not radarr_cfg:
        return {
            "schema": CALENDAR_SCHEMA, "generated_at": utcnow().isoformat(),
            "today": today.isoformat(), "shows_checked": 0, "entries": [],
            "watchlist_key": watchlist_key,
        }

    language = await get_user_metadata_language(db, user_id)
    window_start = today - timedelta(days=CALENDAR_LOOKBACK_DAYS)
    window_end = today + timedelta(days=CALENDAR_WINDOW_DAYS - 1)
    sem = asyncio.Semaphore(FETCH_CONCURRENCY)
    # Provider calls that failed (TMDB/TheTVDB down or rate limited). A failed
    # show is skipped, so the payload is incomplete and must not be trusted for
    # the rest of the day - see _is_cache_fresh.
    failures = 0

    async def _fetch_tvdb(show: Show) -> list[dict]:
        nonlocal failures
        async with sem:
            try:
                raw_eps = await tvdb_client.get_series_episodes(
                    show.tvdb_id, None, tvdb_api_key, language=tvdb_client.tvdb_language(language)
                )
            except Exception:
                failures += 1
                return []
        out = []
        for raw in raw_eps:
            ep = tvdb_client.format_episode(raw)
            air_date = ep["air_date"]
            if not air_date or not (window_start.isoformat() <= air_date <= window_end.isoformat()):
                continue
            out.append({
                "air_date": air_date,
                "show_id": show.id,
                "show_tmdb_id": None,
                "show_tvdb_id": show.tvdb_id,
                "show_title": show.title,
                "poster_path": show.poster_path,
                "season_number": ep["season_number"],
                "episode_number": ep["episode_number"],
                "episode_name": ep["name"],
                "from_watchlist": getattr(show, "_calendar_from_watchlist", False),
            })
        return out

    async def _fetch(show: Show) -> list[dict]:
        nonlocal failures
        if _is_tvdb_show(show):
            return await _fetch_tvdb(show)
        async with sem:
            try:
                detail = await tmdb_client.get_show_light(show.tmdb_id, api_key=api_key, language=language)
            except Exception:
                failures += 1
                return []
            season_numbers = _seasons_to_scan(detail, window_start)
            if not season_numbers:
                return []
            seasons: list[dict] = []
            for sn in season_numbers:
                try:
                    seasons.append(await tmdb_client.get_season(show.tmdb_id, sn, api_key=api_key, language=language))
                except Exception:
                    failures += 1
                    continue

        out = []
        for season in seasons:
            for ep in season.get("episodes") or []:
                air_date = ep.get("air_date")
                if not air_date or not (window_start.isoformat() <= air_date <= window_end.isoformat()):
                    continue
                out.append({
                    "air_date": air_date,
                    "show_id": show.id,
                    "show_tmdb_id": show.tmdb_id,
                    "show_tvdb_id": show.tvdb_id,
                    # detail was already fetched with language=language above -
                    # its name is the localized one for free, unlike the raw
                    # stored show.title (#404 follow-up: this endpoint already
                    # requested translated episode/season data but still
                    # stamped the untranslated show name on every entry).
                    "show_title": detail.get("name") or show.title,
                    "poster_path": show.poster_path,
                    "season_number": ep.get("season_number"),
                    "episode_number": ep.get("episode_number"),
                    "episode_name": ep.get("name"),
                    "from_watchlist": getattr(show, "_calendar_from_watchlist", False),
                })
        return out

    async def _fetch_radarr() -> list[dict]:
        if not radarr_cfg:
            return []
        # Radarr reads end as midnight, so ask one day past the window and
        # let _radarr_calendar_entries trim to the exact range.
        rows = await radarr_client.get_calendar(
            radarr_cfg.radarr_url, radarr_cfg.radarr_token,
            window_start.isoformat(), (window_end + timedelta(days=1)).isoformat(),
        )
        return _radarr_calendar_entries(rows, window_start, window_end)

    fetched, movies = await asyncio.gather(
        asyncio.gather(*(_fetch(s) for s in candidates)), _fetch_radarr()
    )
    entries = [e for group in fetched for e in group]

    # collected/watched are deliberately NOT resolved here - this payload
    # (specifically the TMDB-derived schedule) is what gets cached, and
    # those two flags change far more often than the schedule does. They're
    # merged in fresh, from local DB queries only, every time a payload is
    # served - see _resolve_watch_status - so marking something watched/
    # collected shows up on the calendar immediately instead of waiting for
    # the next full recompute (up to 24h later). show_id stays on each entry
    # (never sent to the frontend, which only reads show_tmdb_id/
    # show_tvdb_id) so that resolution can happen against a cached payload
    # too, not just a freshly computed one.

    # #174: render each entry in the ordering the user picked for that show.
    order_keys = await get_order_keys_for_series(
        db, user_id, list({e["show_tmdb_id"] for e in entries if e.get("show_tmdb_id")})
    )
    if order_keys:
        by_pair = await get_positions_for_series(
            db, [(sid, key) for sid, key in order_keys.items()]
        )
        flat: dict[tuple[int, int, int], object] = {}
        for (sid, _key), canon_map in by_pair.items():
            for (cs, ce), pos in canon_map.items():
                flat[(sid, cs, ce)] = pos
        for e in entries:
            key = order_keys.get(e.get("show_tmdb_id"))
            if not key:
                continue
            e["show_episode_order"] = key
            pos = flat.get((e["show_tmdb_id"], e["season_number"], e["episode_number"]))
            if pos:
                e["display_season_number"] = pos.display_season
                e["display_episode_number"] = pos.display_episode

    entries.extend(movies)
    entries.sort(key=lambda e: (
        e["air_date"], e["show_title"] or "",
        e["season_number"] if e["season_number"] is not None else 0,
        e["episode_number"] if e["episode_number"] is not None else 0,
    ))
    return {
        "schema": CALENDAR_SCHEMA,
        "generated_at": utcnow().isoformat(),
        "today": today.isoformat(),
        "shows_checked": len(candidates),
        "failed_fetches": failures,
        "entries": entries,
        "watchlist_key": watchlist_key,
    }


def _is_incomplete(payload: dict) -> bool:
    """Did enough provider calls fail that shows are likely missing? A single
    show that always errors (bad id) must not force a full recompute every
    few minutes, so small failure counts are tolerated."""
    failed = payload.get("failed_fetches") or 0
    return failed > 0 and failed >= INCOMPLETE_MIN_RATIO * max(payload.get("shows_checked") or 0, 1)


def _is_cache_fresh(row: UserCalendarCache | None, watchlist_key: list[int] | None = None) -> bool:
    if not row or (utcnow() - row.computed_at) >= CALENDAR_TTL:
        return False
    payload = row.payload or {}
    if payload.get("schema") != CALENDAR_SCHEMA:
        return False
    # Built before a show was added to or removed from the watchlist (#396).
    if watchlist_key is not None and payload.get("watchlist_key") != watchlist_key:
        return False
    # Computed while TMDB/TheTVDB was failing for some shows: those shows are
    # missing, so retry soon instead of serving a near-empty calendar (and an
    # empty airing-today widget) until midnight.
    if _is_incomplete(payload) and (utcnow() - row.computed_at) >= INCOMPLETE_RETRY:
        return False
    # A cache built before local midnight is stale the instant the calendar
    # day rolls over, even if it's still within the raw TTL - 24h is a
    # rolling duration, not a "still the same calendar day" guarantee, so a
    # payload computed at 17:20 yesterday would otherwise still read as
    # fresh this morning with every Today/Yesterday/Tomorrow label (and the
    # airing-today widget's "today" filter) pointing at yesterday.
    return payload.get("today") == _server_today().isoformat()


def _is_cache_usable(
    row: UserCalendarCache | None, max_age: timedelta = timedelta(hours=48)
) -> bool:
    """A cache row good enough to show immediately even when _is_cache_fresh
    rejected it for the calendar-day rollover.

    Any payload computed in the last couple of days still has a 14-day forward
    window that covers today, so the airing-today widget can serve it right
    away and recompute in the background instead of blocking its first load
    after local midnight on a full TMDB fan-out (#194). Deliberately ignores
    the day-match and the 24h TTL - staleness within max_age is the point.
    """
    if not row or (utcnow() - row.computed_at) >= max_age:
        return False
    return (row.payload or {}).get("schema") == CALENDAR_SCHEMA


async def _load_or_compute(db: AsyncSession, user_id: int, force: bool) -> dict:
    row = (
        await db.execute(select(UserCalendarCache).where(UserCalendarCache.user_id == user_id))
    ).scalars().first()
    if not force and _is_cache_fresh(row, await _watchlist_key(db, user_id)):
        await _resolve_watch_status(db, user_id, row.payload.get("entries", []))
        return {"computed_at": row.computed_at.isoformat(), "cached": True, "calendar": row.payload}
    payload = await compute_calendar(db, user_id)
    if row:
        row.payload = payload
        row.computed_at = utcnow()
    else:
        row = UserCalendarCache(user_id=user_id, payload=payload, computed_at=utcnow())
        db.add(row)
    await db.commit()
    await _resolve_watch_status(db, user_id, payload.get("entries", []))
    return {"computed_at": row.computed_at.isoformat(), "cached": False, "calendar": payload}


async def _background_compute(user_id: int) -> None:
    """Warm the calendar cache without blocking the caller."""
    if user_id in _computing:
        return
    _computing.add(user_id)
    try:
        from db import engine

        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as bg_db:
            await _load_or_compute(bg_db, user_id, force=False)
    except Exception as e:
        print(f"Calendar background compute failed: {e}")
    finally:
        _computing.discard(user_id)


def _trim_window(result: dict, days: int) -> dict:
    """The cached payload spans CALENDAR_WINDOW_DAYS ahead; hand back only the
    first `days` of it (today counts as day one)."""
    calendar = result.get("calendar") or {}
    entries = calendar.get("entries")
    if not entries or days >= CALENDAR_WINDOW_DAYS:
        return result
    today = calendar.get("today") or _server_today().isoformat()
    last = (date.fromisoformat(today) + timedelta(days=days - 1)).isoformat()
    return {**result, "calendar": {**calendar, "entries": [e for e in entries if e["air_date"] <= last]}}


async def _arr_configs(db: AsyncSession, user_id: int):
    """(radarr, sonarr) effective settings for the user, each None when unset."""
    from routers.media import _effective_radarr, _effective_sonarr, _get_global_settings

    user_settings = (await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))).scalar_one_or_none()
    global_settings = await _get_global_settings(db)
    return _effective_radarr(user_settings, global_settings), _effective_sonarr(user_settings, global_settings)


async def _apply_arr(
    db: AsyncSession, user_id: int, result: dict,
    sonarr_only: bool, sonarr_monitored: bool,
    radarr_only: bool = False, radarr_monitored: bool = False,
) -> dict:
    """Adds sonarr_configured/radarr_configured and applies the optional *arr
    filters (#501): the Sonarr pair keeps episodes of shows present in /
    monitored by Sonarr, the Radarr pair does the same for movies. Each pair
    only touches its own media type, so "In Sonarr" never hides a movie.
    Applied per request on top of the cached payload, like the watch flags.
    A side is left unfiltered when its server can't be reached, so a flaky
    Sonarr/Radarr doesn't read as an empty calendar. Movie entries are
    dropped once Radarr is no longer configured, so removing it takes effect
    without waiting for the cached payload to be recomputed."""
    from core import radarr as radarr_client
    from core import sonarr as sonarr_client

    radarr_cfg, sonarr_cfg = await _arr_configs(db, user_id)
    result = {**result, "sonarr_configured": sonarr_cfg is not None, "radarr_configured": radarr_cfg is not None}
    calendar = result.get("calendar") or {}
    entries = calendar.get("entries")
    if not entries:
        return result
    sonarr_ids = None
    if sonarr_cfg and (sonarr_only or sonarr_monitored):
        fetch = sonarr_client.get_monitored_series_ids if sonarr_monitored else sonarr_client.get_all_series_ids
        sonarr_ids = await fetch(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token)
    radarr_ids = None
    if radarr_cfg and (radarr_only or radarr_monitored):
        fetch = radarr_client.get_monitored_movie_tmdb_ids if radarr_monitored else radarr_client.get_all_movie_tmdb_ids
        radarr_ids = await fetch(radarr_cfg.radarr_url, radarr_cfg.radarr_token)
    if sonarr_ids is None and radarr_ids is None and radarr_cfg:
        return result

    def keep(e: dict) -> bool:
        if e.get("entry_type") == "movie":
            if not radarr_cfg:
                return False
            return radarr_ids is None or e.get("movie_tmdb_id") in radarr_ids
        if sonarr_ids is None:
            return True
        sonarr_tmdb, sonarr_tvdb = sonarr_ids
        return (e.get("show_tmdb_id") in sonarr_tmdb) or (e.get("show_tvdb_id") in sonarr_tvdb)

    return {**result, "calendar": {**calendar, "entries": [e for e in entries if keep(e)]}}


@router.get("")
async def get_calendar(
    cached_only: bool = Query(False),
    sonarr_only: bool = Query(False),
    sonarr_monitored: bool = Query(False),
    radarr_only: bool = Query(False),
    radarr_monitored: bool = Query(False),
    days: int = Query(CALENDAR_DEFAULT_DAYS, ge=1, le=CALENDAR_WINDOW_DAYS),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    if cached_only:
        row = (
            await db.execute(select(UserCalendarCache).where(UserCalendarCache.user_id == current_user.id))
        ).scalars().first()
        fresh = _is_cache_fresh(row, await _watchlist_key(db, current_user.id))
        # A same-day-stale but still-usable cache (see _is_cache_usable) is
        # served immediately too, not just an exact-day match - the schedule
        # itself rarely changes day to day, and collected/watched are always
        # resolved live below regardless of how old the cached schedule is.
        # Matches the airing-today widget's own fallback (#194) so the
        # calendar page stops blocking page load on a full TMDB recompute
        # for anything short of a truly cold cache.
        if fresh or _is_cache_usable(row):
            await _resolve_watch_status(db, current_user.id, row.payload.get("entries", []))
            if not fresh:
                asyncio.create_task(_background_compute(current_user.id))
            result = _trim_window(
                {"computed_at": row.computed_at.isoformat(), "cached": True, "calendar": row.payload}, days
            )
            return await _apply_arr(
                db, current_user.id, result, sonarr_only, sonarr_monitored, radarr_only, radarr_monitored
            )
        asyncio.create_task(_background_compute(current_user.id))
        return await _apply_arr(
            db, current_user.id, {"computed_at": None, "cached": False, "calendar": {"entries": []}}, False, False
        )
    result = _trim_window(await _load_or_compute(db, current_user.id, force=False), days)
    return await _apply_arr(
        db, current_user.id, result, sonarr_only, sonarr_monitored, radarr_only, radarr_monitored
    )


@router.post("/refresh")
async def refresh_calendar(
    days: int = Query(CALENDAR_DEFAULT_DAYS, ge=1, le=CALENDAR_WINDOW_DAYS),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    return _trim_window(await _load_or_compute(db, current_user.id, force=True), days)
