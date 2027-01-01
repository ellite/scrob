import asyncio
import httpx
import logging
import math
import re
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Annotated, Optional

logger = logging.getLogger(__name__)
from pydantic import AfterValidator, BaseModel, Field
from fastapi import APIRouter, Depends, Query, HTTPException, Request
from fastapi.responses import StreamingResponse, Response
from starlette.background import BackgroundTask
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_, delete, func, cast as sa_cast, Text, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from db import get_db, AsyncSessionLocal
from models.media import Media
from models.collection import Collection, CollectionFile
from models.connections import MediaServerConnection
from models.events import WatchEvent
from models.ratings import Rating
from models.base import MediaType, CollectionSource
from models.lists import List as UserList, ListItem
from models.media_request import MediaRequest, RequestStatus
from models.episode_order import EpisodeOrderMapping, UserShowEpisodeOrder, ShowEpisodePosition
from core.episode_order import (
    get_episode_orders_for_series,
    get_tmdb_to_tvdb_positions,
    get_order_keys_for_series,
    get_positions_for_series,
    canonical_pairs_for_display_season,
    normalize_order_key,
    is_aired_order,
)
from models.profile import UserProfileData
from core import tmdb
from core.identity import find_media
from core.watch_stats import get_watch_stats
from core.limiter import limiter
from core.networks import search_curated_networks
from core.rewatch import get_active_rewatches_for_shows
from models.rewatch import ShowRewatch, RewatchProgress
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    upsert_media_translation,
    apply_media_translations,
)
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user_or_api_key, ANON_USER_ID, require_admin
from models.users import User, UserSettings
from models.show import Show as ShowModel
from models.global_settings import GlobalSettings
from models.calendar_cache import UserCalendarCache

router = APIRouter()

# One "my rating" filter value. The bounds must sit on the item type: Query(ge=, le=)
# on a list[int] parameter is applied to the list itself, not to each value.
MyRatingValue = Annotated[int, Field(ge=1, le=10)]


# Which my_rating value a stored rating counts as. Ratings are floats and media
# servers can send halves, so round half up (7.5 -> 8) instead of matching exactly.
# The SQL and Python forms must stay the same rule.
def my_rating_value_sql(rating):
    return func.floor(rating + 0.5)


def my_rating_value(rating: float) -> int:
    return math.floor(rating + 0.5)


_PLAYABLE_COLLECTION_SOURCES = {
    CollectionSource.jellyfin,
    CollectionSource.emby,
    CollectionSource.plex,
}


class SessionReportRequest(BaseModel):
    connection_id: int
    state: str  # "playing" | "progress" | "paused" | "stopped"
    position_ms: int = 0
    duration_ms: int = 0
    file_id: int | None = None
    plex_session_id: str | None = None  # Plex Universal Transcoder session ID for keepalive pings


# Simple TTL cache for the /for-you endpoint — keyed by user_id
import time as _time
_FOR_YOU_CACHE: dict[int, tuple[float, dict]] = {}
_FOR_YOU_TTL = 900  # 15 minutes

# Ceiling for a live-TMDB fan-out that only refines already-usable data (aired
# episode counts from stored metadata). If TMDB is slow/down we'd rather render
# the page with slightly-stale percentages than block the request. tmdb._get's
# circuit breaker makes everything after the first failure instant anyway.
_TMDB_FANOUT_TIMEOUT = 6.0

# TMDB genre name → ID mappings (used to convert filter names to discover API IDs)
MOVIE_GENRE_IDS: dict[str, int] = {
    "Action": 28, "Adventure": 12, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18, "Family": 10751,
    "Fantasy": 14, "History": 36, "Horror": 27, "Music": 10402,
    "Mystery": 9648, "Romance": 10749, "Science Fiction": 878,
    "Thriller": 53, "War": 10752, "Western": 37,
}

TV_GENRE_IDS: dict[str, int] = {
    "Action & Adventure": 10759, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18, "Family": 10751,
    "Kids": 10762, "Mystery": 9648, "News": 10763, "Reality": 10764,
    "Sci-Fi & Fantasy": 10765, "Soap": 10766, "Talk": 10767,
    "War & Politics": 10768, "Western": 37,
}

MOVIE_GENRE_NAMES: dict[int, str] = {v: k for k, v in MOVIE_GENRE_IDS.items()}
TV_GENRE_NAMES: dict[int, str] = {v: k for k, v in TV_GENRE_IDS.items()}


def _genre_weight(genre_ids: list[int], liked: set[str], disliked: set[str], name_map: dict[int, str]) -> float:
    """Weighted random score for an item based on user genre preferences.

    Liked genres add +2, disliked genres subtract 1.5.  Items with only
    disliked genres get a near-zero weight; mixed items can still surface.
    """
    if not liked and not disliked:
        return 1.0
    score = 1.0
    for gid in genre_ids:
        name = name_map.get(gid)
        if name in liked:
            score += 2.0
        elif name in disliked:
            score -= 1.5
    return max(0.05, score)


def _filter_disliked(
    results: list[dict],
    disliked: set[str],
    liked: set[str],
    name_map: dict[int, str],
) -> list[dict]:
    """Drop items whose only genres are disliked and none are liked."""
    if not disliked:
        return results
    out = []
    for r in results:
        gids = r.get("genre_ids", [])
        names = {name_map.get(gid) for gid in gids} - {None}
        has_liked = bool(names & liked)
        has_only_disliked = bool(names) and names <= disliked
        if not has_only_disliked or has_liked:
            out.append(r)
    return out


TV_STATUS_IDS: dict[str, int] = {
    "Returning Series": 0, "Planned": 1, "In Production": 2,
    "Ended": 3, "Canceled": 4,
}


def _attach_episode_order_fields(
    item: dict,
    order_keys: dict[int, str],
    order_positions: dict[tuple[int, int], "ShowEpisodePosition"],
) -> None:
    """Attaches show_episode_order + display_season_number/display_episode_number
    so every surface renders a show's episodes in the ordering the user picked
    for it (#174). A pure function over the already-batched lookups,
    deliberately DB-free so it's trivial to unit test without a session.

    `order_positions` is keyed `(series_tmdb_id, canonical_season,
    canonical_episode) -> ShowEpisodePosition` (flattened from
    get_positions_for_series).
    """
    t = item.get("type")
    if t == "series":
        series_id = item.get("tmdb_id")
    elif t == "episode":
        series_id = item.get("show_tmdb_id")
    else:
        return

    key = order_keys.get(series_id)
    if not key or is_aired_order(key):
        return
    item["show_episode_order"] = key

    season = item.get("season_number")
    episode = item.get("episode_number")
    # tvdb_sourced episodes (no TMDB counterpart at all) already store their
    # OWN season_number/episode_number as TVDB-native values, not canonical
    # ones - looking those up risks a coincidental wrong match. Skip them; the
    # frontend uses their season_number/episode_number directly in that case.
    if t == "episode" and season is not None and episode is not None and not item.get("tvdb_sourced"):
        pos = order_positions.get((series_id, season, episode))
        if pos:
            item["display_season_number"] = pos.display_season
            item["display_episode_number"] = pos.display_episode
    elif t == "series" and season is not None:
        # Season list item - no single episode, so pick a representative
        # display season from the lowest-numbered mapped episode in this
        # canonical season.
        candidates = sorted(
            (p for (sid, s, _e), p in order_positions.items() if sid == series_id and s == season),
            key=lambda p: p.tmdb_episode_number,
        )
        if candidates:
            item["display_season_number"] = candidates[0].display_season


async def enrich_with_state(
    db: AsyncSession,
    user_id: int,
    items: list[dict],
) -> list[dict]:
    """Add watched, in_lists, collection_pct, and is_monitored fields to a list of media items."""
    movie_tmdb_ids = [i["tmdb_id"] for i in items if i.get("type") == "movie" and i.get("tmdb_id")]
    show_tmdb_ids  = [i["tmdb_id"] for i in items if i.get("type") == "series" and i.get("tmdb_id")]
    ep_tmdb_ids    = [i["tmdb_id"] for i in items if i.get("type") == "episode" and i.get("tmdb_id")]
    all_tmdb_ids   = [i["tmdb_id"] for i in items if i.get("tmdb_id")]
    # A "series" item with season_number set is a season list item (see routers/lists.py) -
    # it shares its tmdb_id with the whole show, so its watch/collection state and list
    # membership need computing separately from the show's own, below.
    season_items = [
        (i["tmdb_id"], i["season_number"])
        for i in items
        if i.get("type") == "series" and i.get("season_number") is not None and i.get("tmdb_id")
    ]
    season_watched_count_map: dict[tuple[int, int], int] = {}
    season_collected_count_map: dict[tuple[int, int], int] = {}

    if not all_tmdb_ids:
        return items

    # --- Episode-order preference / display-position translation (#174) ---
    # A show's episode/season numbers should render in the ordering the user
    # picked for that show (DVD, absolute, a TMDB episode group, ...), on every
    # surface an episode appears. Every item needing this shares a show's
    # series_tmdb_id: a season/whole-show item's own tmdb_id, or an episode
    # item's show_tmdb_id.
    episode_order_series_ids = set(show_tmdb_ids) | {
        i["show_tmdb_id"] for i in items
        if i.get("type") == "episode" and i.get("show_tmdb_id")
    }
    order_keys: dict[int, str] = {}
    # Flat lookup: (series_tmdb_id, canonical_season, canonical_episode) -> position.
    order_positions: dict[tuple[int, int, int], ShowEpisodePosition] = {}
    if episode_order_series_ids:
        # Only shows actually on a non-aired order come back here - the common
        # case (nobody switched) stays at one indexed lookup and no more.
        order_keys = await get_order_keys_for_series(
            db, user_id, list(episode_order_series_ids)
        )
        if order_keys:
            by_pair = await get_positions_for_series(
                db, [(sid, key) for sid, key in order_keys.items()]
            )
            for (sid, _key), canon_map in by_pair.items():
                for (cs, ce), pos in canon_map.items():
                    order_positions[(sid, cs, ce)] = pos

    # --- Radarr / Sonarr state (Request button logic) ---
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = settings_q.scalar_one_or_none()
    gs = await _get_global_settings(db)

    monitored_status = {} # tmdb_id -> bool
    request_enabled_map = {} # tmdb_id -> bool

    radarr_cfg = _effective_radarr(settings, gs)
    sonarr_cfg = _effective_sonarr(settings, gs)
    if radarr_cfg or sonarr_cfg:
        radarr_ready = radarr_cfg is not None
        sonarr_ready = sonarr_cfg is not None
        for item in items:
            tid = item.get("tmdb_id")
            t = item.get("type")
            if t == "movie": request_enabled_map[tid] = radarr_ready
            elif t == "series": request_enabled_map[tid] = sonarr_ready

    # Mark items already in Radarr/Sonarr (cached bulk lists); best-effort.
    if radarr_cfg and movie_tmdb_ids:
        from core import radarr as radarr_client

        radarr_ids = await radarr_client.get_all_movie_tmdb_ids(
            radarr_cfg.radarr_url, radarr_cfg.radarr_token
        )
        if radarr_ids:
            for tid in movie_tmdb_ids:
                if tid in radarr_ids:
                    monitored_status[tid] = True
    if sonarr_cfg and show_tmdb_ids:
        from core import sonarr as sonarr_client

        sonarr_ids = await sonarr_client.get_all_series_ids(
            sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token
        )
        if sonarr_ids:
            sonarr_tmdb, sonarr_tvdb = sonarr_ids
            # Sonarr pre-v4 has no tmdbId - fall back to TVDB ids of local shows.
            tvdb_map: dict[int, int] = {}
            if sonarr_tvdb:
                tvdb_q = await db.execute(
                    select(ShowModel.tmdb_id, ShowModel.tvdb_id).where(
                        ShowModel.tmdb_id.in_(show_tmdb_ids),
                        ShowModel.tvdb_id.isnot(None),
                    )
                )
                tvdb_map = {r[0]: r[1] for r in tvdb_q.all()}
            for tid in show_tmdb_ids:
                if tid in sonarr_tmdb or tvdb_map.get(tid) in sonarr_tvdb:
                    monitored_status[tid] = True

    # --- Pending/rejected request state ---
    request_status_map: dict[int, str] = {}
    if len(items) == 1:
        item = items[0]
        tid = item.get("tmdb_id")
        t   = item.get("type")
        if t in ("movie", "series") and tid:
            req_q = await db.execute(
                select(MediaRequest)
                .where(
                    MediaRequest.user_id == user_id,
                    MediaRequest.tmdb_id == tid,
                    MediaRequest.media_type == t,
                    MediaRequest.status.in_([RequestStatus.pending, RequestStatus.rejected]),
                )
                .order_by(MediaRequest.updated_at.desc())
                .limit(1)
            )
            req = req_q.scalar_one_or_none()
            if req:
                request_status_map[tid] = req.status.value

    # --- Watched state ---
    watched_movies: set[int] = set()
    if movie_tmdb_ids:
        q = await db.execute(
            select(Media.tmdb_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.tmdb_id.in_(movie_tmdb_ids), Media.media_type == MediaType.movie)
            .distinct()
        )
        watched_movies = {r[0] for r in q.all()}

    watched_shows: set[int] = set()
    show_watched_count_map: dict[int, int] = {}
    # tmdb_id -> ShowRewatch, for shows currently mid-rewatch. Their watched
    # counts come from that rewatch's progress instead of full history below.
    show_active_rewatch_by_tmdb: dict[int, ShowRewatch] = {}
    if show_tmdb_ids:
        # Count distinct watched episodes per show, deduplicated by (season, episode).
        # Use a join on ShowModel by tmdb_id to group episodes by their show's TMDB ID.
        # This handles cases where multiple Show rows might exist for the same TMDB ID.
        # Count distinct watched episodes per show, deduplicated by (season, episode).
        # We need to find all watched episodes for these shows.
        # Most episodes will be linked via Media.show_id -> ShowModel.id -> ShowModel.tmdb_id.
        # But some might have a null show_id. We can find those by matching their TMDB ID
        # if we know which episode TMDB IDs belong to which show.
        # To keep it efficient and avoid extra TMDB lookups, let's use the show_id join
        # but also allow matching by show_id directly if we have the local Show IDs.

        # 1. Get local Show IDs for the TMDB IDs we are interested in.
        show_id_map_q = await db.execute(
            select(ShowModel.tmdb_id, ShowModel.id)
            .where(ShowModel.tmdb_id.in_(show_tmdb_ids))
        )
        show_tmdb_to_local_id = {r[0]: r[1] for r in show_id_map_q.all()}
        local_show_ids = list(show_tmdb_to_local_id.values())

        active_rewatches_by_show_id = await get_active_rewatches_for_shows(db, user_id, local_show_ids)
        show_active_rewatch_by_tmdb = {
            tid: active_rewatches_by_show_id[lid]
            for tid, lid in show_tmdb_to_local_id.items()
            if lid in active_rewatches_by_show_id
        }
        non_rewatching_tmdb_ids = [t for t in show_tmdb_ids if t not in show_active_rewatch_by_tmdb]

        if non_rewatching_tmdb_ids:
            watched_eps_sq = (
                select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
                .join(WatchEvent, WatchEvent.media_id == Media.id)
                .join(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    WatchEvent.user_id == user_id,
                    WatchEvent.completed == True,
                    Media.media_type == MediaType.episode,
                    Media.season_number.isnot(None),
                    Media.season_number != 0,
                    Media.episode_number.isnot(None),
                    ShowModel.tmdb_id.in_(non_rewatching_tmdb_ids),
                )
                .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
                .subquery()
            )
            watched_count_q = await db.execute(
                select(watched_eps_sq.c.show_tmdb_id, func.count())
                .group_by(watched_eps_sq.c.show_tmdb_id)
            )
            show_watched_count_map = {r[0]: r[1] for r in watched_count_q.all()}

        # 2. Add episodes that might have a null show_id but are watched.
        # This is harder without knowing episode TMDB IDs.
        # But if the user marked them watched via Scrob, they SHOULD have show_id set.
        # Let's check if there are any episodes with null show_id that belong to these shows.
        # Actually, let's just make the existing logic more robust by ensuring show_id is set
        # when marking as watched (which we already do in history.py).

        # 3. Shows currently mid-rewatch: watched count comes from that
        # rewatch's progress, not full history.
        if show_active_rewatch_by_tmdb:
            rewatch_id_to_tmdb = {r.id: tid for tid, r in show_active_rewatch_by_tmdb.items()}
            progress_count_q = await db.execute(
                select(RewatchProgress.rewatch_id, func.count(func.distinct(RewatchProgress.media_id)))
                .where(RewatchProgress.rewatch_id.in_(rewatch_id_to_tmdb.keys()))
                .group_by(RewatchProgress.rewatch_id)
            )
            for rewatch_id, count in progress_count_q.all():
                show_watched_count_map[rewatch_id_to_tmdb[rewatch_id]] = count

    watched_episodes: set[int] = set()
    if ep_tmdb_ids:
        ep_show_q = await db.execute(
            select(Media.tmdb_id, Media.id, Media.show_id)
            .where(Media.tmdb_id.in_(ep_tmdb_ids), Media.media_type == MediaType.episode)
        )
        ep_rows = ep_show_q.all()
        ep_show_ids = [row[2] for row in ep_rows if row[2] is not None]
        active_rewatches_by_show = await get_active_rewatches_for_shows(db, user_id, ep_show_ids)

        rewatching_media_ids = {row[1] for row in ep_rows if row[2] in active_rewatches_by_show}
        # Own name: these are episode TMDB ids. Reusing the show block's
        # non_rewatching_tmdb_ids here made the season/show counts below filter
        # ShowModel.tmdb_id by episode ids - season items in mixed lists got 0.
        non_rewatching_ep_tmdb_ids = [row[0] for row in ep_rows if row[2] not in active_rewatches_by_show]

        if non_rewatching_ep_tmdb_ids:
            q = await db.execute(
                select(Media.tmdb_id)
                .join(WatchEvent, WatchEvent.media_id == Media.id)
                .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.tmdb_id.in_(non_rewatching_ep_tmdb_ids), Media.media_type == MediaType.episode)
                .distinct()
            )
            watched_episodes = {r[0] for r in q.all()}

        if rewatching_media_ids:
            media_id_to_tmdb = {row[1]: row[0] for row in ep_rows}
            progress_q = await db.execute(
                select(RewatchProgress.media_id).where(RewatchProgress.media_id.in_(rewatching_media_ids))
            )
            watched_episodes |= {media_id_to_tmdb[r[0]] for r in progress_q.all()}

    # --- List membership ---
    user_list_ids_q = await db.execute(select(UserList.id).where(UserList.user_id == user_id))
    user_list_ids = [r[0] for r in user_list_ids_q.all()]

    # Split by season_number so a season-only list item doesn't make the whole
    # show (or vice versa) appear "in that list" elsewhere in the app.
    list_membership: dict[tuple[str, int], list[int]] = {}
    season_list_membership: dict[tuple[int, int], list[int]] = {}
    if user_list_ids and all_tmdb_ids:
        q = await db.execute(
            select(Media.tmdb_id, Media.media_type, ListItem.season_number, ListItem.list_id)
            .join(ListItem, ListItem.media_id == Media.id)
            .where(ListItem.list_id.in_(user_list_ids), Media.tmdb_id.in_(all_tmdb_ids))
            .distinct()
        )
        for row_tmdb_id, row_media_type, row_season_number, list_id in q.all():
            if row_season_number is None:
                list_membership.setdefault((row_media_type.value, row_tmdb_id), []).append(list_id)
            else:
                season_list_membership.setdefault((row_tmdb_id, row_season_number), []).append(list_id)

    # --- Collection pct and watched status for shows ---
    show_pct: dict[int, int] = {}
    show_aired_count: dict[int, int] = {}
    if show_tmdb_ids:
        # Total episodes from TMDB metadata.
        # Check local DB first for existing show rows.
        shows_meta_q = await db.execute(
            select(ShowModel.tmdb_id, ShowModel.tmdb_data, ShowModel.status)
            .where(ShowModel.tmdb_id.in_(show_tmdb_ids))
        )
        total_map: dict[int, int] = {}
        show_status_map: dict[int, str] = {}
        show_seasons_map: dict[int, list] = {}
        show_ep_tmdb_ids: dict[int, set[int]] = {} # show_tmdb_id -> {ep_tmdb_id, ...}

        for show_tmdb_id, tmdb_data, status in shows_meta_q.all():
            seasons = (tmdb_data or {}).get("seasons", [])
            show_status_map[show_tmdb_id] = status or ""
            show_seasons_map[show_tmdb_id] = seasons
            total_map[show_tmdb_id] = sum(
                s.get("episode_count", 0) for s in seasons if s.get("season_number", 0) != 0
            )

        # 2. For shows not in local DB (or to ensure accuracy), fetch details from TMDB
        missing_show_ids = [tid for tid in show_tmdb_ids if tid not in total_map]
        
        # We also need to get ALL episode TMDB IDs for these shows to correctly identify
        # watched episodes that might not have a show_id link.
        # This is expensive, so we only do it if the user has watched episodes.
        tmdb_key = await get_user_tmdb_key(db, user_id)
        if show_tmdb_ids and check_tmdb_key(tmdb_key):
            async def fetch_show_and_seasons(tid: int):
                try:
                    data = await tmdb.get_show(tid, api_key=tmdb_key)
                    ep_ids = set()
                    # We need to fetch each season to get the episode IDs.
                    # This is too slow for 20 shows. 
                    # INSTEAD: Let's use the show_id join but ALSO try to match by TMDB ID 
                    # if we can find which episodes belong to which show.
                    # Actually, mark_show_watched ALREADY ENSURES show_id is set.
                    # If it's NOT set, it's a legacy or sync issue.
                    return tid, data, ep_ids
                except Exception:
                    return tid, None, set()

            if missing_show_ids:
                try:
                    missing_results = await asyncio.wait_for(
                        asyncio.gather(*[fetch_show_and_seasons(tid) for tid in missing_show_ids]),
                        timeout=_TMDB_FANOUT_TIMEOUT,
                    )
                except (asyncio.TimeoutError, tmdb.TMDBUnavailable):
                    missing_results = []
                for tid, data, _ in missing_results:
                    if data:
                        seasons = data.get("seasons", [])
                        show_status_map[tid] = data.get("status", "")
                        show_seasons_map[tid] = seasons
                        total_map[tid] = sum(
                            s.get("episode_count", 0) for s in seasons if s.get("season_number", 0) != 0
                        )

        # Count distinct watched episodes per show, deduplicated by (season, episode).
        # We find episodes by their show_id link.
        # Primary path: show_id -> ShowModel.id -> ShowModel.tmdb_id
        # Recomputed here from scratch (duplicates the "Watched state" block
        # above) - shows mid-rewatch must stay excluded and keep the
        # progress-based counts computed there, not be overwritten with
        # full-history counts.
        if non_rewatching_tmdb_ids:
            watched_eps_sq = (
                select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
                .join(WatchEvent, WatchEvent.media_id == Media.id)
                .join(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    WatchEvent.user_id == user_id,
                    WatchEvent.completed == True,
                    Media.media_type == MediaType.episode,
                    Media.season_number.isnot(None),
                    Media.season_number != 0,
                    Media.episode_number.isnot(None),
                    ShowModel.tmdb_id.in_(non_rewatching_tmdb_ids),
                )
                .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
                .subquery()
            )
            watched_count_q = await db.execute(
                select(watched_eps_sq.c.show_tmdb_id, func.count())
                .group_by(watched_eps_sq.c.show_tmdb_id)
            )
            show_watched_count_map.update({r[0]: r[1] for r in watched_count_q.all()})

            # Season-scoped watched counts, from the same dedup subquery. Shows
            # currently mid-rewatch are excluded here too (they're excluded from
            # non_rewatching_tmdb_ids above), so a season of a show being rewatched
            # will under-count until the rewatch finishes - a known limitation.
            if season_items:
                season_watched_q = await db.execute(
                    select(watched_eps_sq.c.show_tmdb_id, watched_eps_sq.c.season_number, func.count())
                    .group_by(watched_eps_sq.c.show_tmdb_id, watched_eps_sq.c.season_number)
                )
                season_watched_count_map = {(r[0], r[1]): r[2] for r in season_watched_q.all()}

        # Count distinct collected episodes per show
        ep_dedup_sq = (
            select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
            .join(Collection, Collection.media_id == Media.id)
            .join(ShowModel, ShowModel.id == Media.show_id)
            .where(
                Collection.user_id == user_id,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
                ShowModel.tmdb_id.in_(show_tmdb_ids),
            )
            .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
            .subquery()
        )
        collected_q = await db.execute(
            select(ep_dedup_sq.c.show_tmdb_id, func.count())
            .group_by(ep_dedup_sq.c.show_tmdb_id)
        )
        collected_map = {r[0]: r[1] for r in collected_q.all()}

        if season_items:
            season_collected_q = await db.execute(
                select(ep_dedup_sq.c.show_tmdb_id, ep_dedup_sq.c.season_number, func.count())
                .group_by(ep_dedup_sq.c.show_tmdb_id, ep_dedup_sq.c.season_number)
            )
            season_collected_count_map = {(r[0], r[1]): r[2] for r in season_collected_q.all()}

        for tmdb_id in show_tmdb_ids:
            total = total_map.get(tmdb_id, 0)
            collected = collected_map.get(tmdb_id, 0)
            show_pct[tmdb_id] = min(100, int((collected / total) * 100)) if total > 0 else 0

        # --- Aired counts for 'watched' logic ---
        show_aired_count = {tid: total_map.get(tid, 0) for tid in show_tmdb_ids}

        # For shows between 0–100% that are still active (not Ended/Canceled), the stored
        # episode_count includes unaired episodes. Make parallelised live TMDB calls to get
        # last_episode_to_air and calculate against actually-aired episodes only.
        # If a caller already has last_episode_to_air (e.g. detail page), it can pre-populate
        # _last_episode_to_air on the item to skip the redundant fetch.
        prefetched: dict[int, dict] = {
            item["tmdb_id"]: item["_last_episode_to_air"]
            for item in items
            if item.get("type") == "series" and item.get("_last_episode_to_air")
        }
        FINAL_STATUSES = {"Ended", "Canceled"}
        needs_live_call = [
            tid for tid in show_tmdb_ids
            if tid not in prefetched
            and (0 < show_pct.get(tid, 0) < 100 or 0 < show_watched_count_map.get(tid, 0))
            and show_status_map.get(tid, "") not in FINAL_STATUSES
        ]
        if needs_live_call:
            tmdb_key = await get_user_tmdb_key(db, user_id)
            if check_tmdb_key(tmdb_key):
                async def fetch_last_aired(tid: int) -> tuple[int, dict | None]:
                    try:
                        return tid, await tmdb.get_show_light(tid, api_key=tmdb_key)
                    except Exception:
                        return tid, None

                try:
                    live_results = await asyncio.wait_for(
                        asyncio.gather(*[fetch_last_aired(tid) for tid in needs_live_call]),
                        timeout=_TMDB_FANOUT_TIMEOUT,
                    )
                except (asyncio.TimeoutError, tmdb.TMDBUnavailable):
                    live_results = []
                for tid, data in live_results:
                    if data and data.get("last_episode_to_air"):
                        prefetched[tid] = data["last_episode_to_air"]

        for tid, last_ep in prefetched.items():
            if not last_ep:
                continue
            last_season = last_ep.get("season_number", 0)
            last_ep_num = last_ep.get("episode_number", 0)
            seasons = show_seasons_map.get(tid, [])
            # Sum completed seasons before the current airing season, plus episodes aired so far in it.
            aired_total = sum(
                s.get("episode_count", 0)
                for s in seasons
                if 0 < s.get("season_number", 0) < last_season
            ) + last_ep_num
            show_aired_count[tid] = aired_total
            collected = collected_map.get(tid, 0)
            show_pct[tid] = min(100, int((collected / aired_total) * 100)) if aired_total > 0 else 0

        # Now we can accurately set watched_shows
        watched_shows = {
            tid for tid in show_tmdb_ids
            if show_watched_count_map.get(tid, 0) > 0
            and show_watched_count_map.get(tid, 0) >= show_aired_count.get(tid, 0)
        }

    # --- Collection state for movies/episodes ---
    collected_movie_ids: set[int] = set()
    if movie_tmdb_ids:
        coll_q = await db.execute(
            select(Media.tmdb_id)
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == user_id, Media.tmdb_id.in_(movie_tmdb_ids), Media.media_type == MediaType.movie)
            .distinct()
        )
        collected_movie_ids = {r[0] for r in coll_q.all()}

    collected_ep_ids: set[int] = set()
    if ep_tmdb_ids:
        coll_q = await db.execute(
            select(Media.tmdb_id)
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == user_id, Media.tmdb_id.in_(ep_tmdb_ids), Media.media_type == MediaType.episode)
            .distinct()
        )
        collected_ep_ids = {r[0] for r in coll_q.all()}

    # --- User ratings ---
    # Only fetch show/movie-level ratings (season_number IS NULL); season-specific ratings
    # are fetched separately in the show detail endpoints.
    user_ratings: dict[tuple, float] = {}
    if all_tmdb_ids:
        ratings_q = await db.execute(
            select(Media.tmdb_id, Media.media_type, func.max(Rating.rating))
            .join(Rating, Rating.media_id == Media.id)
            .where(
                Rating.user_id == user_id,
                Media.tmdb_id.in_(all_tmdb_ids),
                Rating.season_number.is_(None),
            )
            .group_by(Media.tmdb_id, Media.media_type)
        )
        for tmdb_id, media_type, rating_val in ratings_q.all():
            user_ratings[(tmdb_id, media_type.value)] = rating_val

    # --- Play count (detail view only) ---
    play_count_map: dict[int, int] = {}
    if len(items) == 1:
        item0 = items[0]
        tid0 = item0.get("tmdb_id")
        t0 = item0.get("type")
        if tid0 and t0 in ("movie", "episode"):
            mt0 = MediaType.movie if t0 == "movie" else MediaType.episode
            pc_q = await db.execute(
                select(func.count(WatchEvent.id))
                .join(Media, Media.id == WatchEvent.media_id)
                .where(
                    WatchEvent.user_id == user_id,
                    Media.tmdb_id == tid0,
                    Media.media_type == mt0,
                )
            )
            play_count_map[tid0] = pc_q.scalar() or 0

    # --- Most recent play date (#317) ---
    # Movies and episodes only; plays with an unknown date don't count.
    last_watched_map: dict = {}
    play_tmdb_ids = movie_tmdb_ids + ep_tmdb_ids
    if play_tmdb_ids:
        lw_q = await db.execute(
            select(Media.tmdb_id, Media.media_type, func.max(WatchEvent.watched_at))
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == user_id,
                WatchEvent.completed == True,
                WatchEvent.watched_at.isnot(None),
                Media.tmdb_id.in_(play_tmdb_ids),
                Media.media_type.in_([MediaType.movie, MediaType.episode]),
            )
            .group_by(Media.tmdb_id, Media.media_type)
        )
        for lw_tmdb_id, lw_type, lw_at in lw_q.all():
            last_watched_map[(lw_tmdb_id, lw_type.value)] = lw_at

    # --- Apply to items ---
    for item in items:
        tid = item.get("tmdb_id")
        t = item.get("type")
        if t == "movie":
            item["watched"] = tid in watched_movies
            in_lib = tid in collected_movie_ids
            item["in_library"] = in_lib
            item["collection_pct"] = 100 if in_lib else 0
        elif t == "series" and item.get("season_number") is not None:
            # A season list item - state scoped to just that season's episodes,
            # not the whole show (see season_items above).
            sn = item["season_number"]
            season_total = next(
                (s.get("episode_count", 0) for s in show_seasons_map.get(tid, []) if s.get("season_number") == sn),
                0,
            )
            collected = season_collected_count_map.get((tid, sn), 0)
            watched = season_watched_count_map.get((tid, sn), 0)
            item["collection_pct"] = min(100, int((collected / season_total) * 100)) if season_total > 0 else 0
            item["in_library"] = collected > 0
            item["watch_pct"] = min(100, int((watched / season_total) * 100)) if season_total > 0 else 0
            item["watched"] = season_total > 0 and watched >= season_total
            item["watch_started"] = watched > 0
        elif t == "series":
            item["watched"] = tid in watched_shows
            pct = show_pct.get(tid, 0)
            item["collection_pct"] = pct
            item["in_library"] = pct > 0
            _w = show_watched_count_map.get(tid, 0)
            _a = show_aired_count.get(tid, 0)
            item["watch_pct"] = min(100, int((_w / _a) * 100)) if _a > 0 else 0
            # watch_pct rounds down to 0 for e.g. 1 watched out of 200+ episodes -
            # this is the exact boolean the "watched" state pill needs, so it
            # doesn't have to (mis)infer "any progress" from a rounded percentage.
            item["watch_started"] = _w > 0
        elif t == "episode":
            item["watched"] = tid in watched_episodes
            in_lib = tid in collected_ep_ids
            item["in_library"] = in_lib
            item["collection_pct"] = 100 if in_lib else 0
        else:
            item["watched"] = False
            item["collection_pct"] = 0
            item["in_library"] = False

        if t == "series" and item.get("season_number") is not None:
            item["in_lists"] = season_list_membership.get((tid, item["season_number"]), [])
        else:
            item["in_lists"] = list_membership.get((t, tid), [])
        item["is_monitored"] = monitored_status.get(tid, False)
        item["request_enabled"] = request_enabled_map.get(tid, False)
        item["request_status"] = request_status_map.get(tid)
        item["user_rating"] = user_ratings.get((tid, t))
        item["play_count"] = play_count_map.get(tid, 0)
        if t in ("movie", "episode"):
            lw = last_watched_map.get((tid, t)) if item["watched"] else None
            item["last_watched_at"] = lw.isoformat() if lw else None
        _attach_episode_order_fields(item, order_keys, order_positions)

    return items


async def _get_global_settings(db: AsyncSession) -> GlobalSettings | None:
    if "global_settings" not in db.info:
        result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
        db.info["global_settings"] = result.scalar_one_or_none()
    return db.info["global_settings"]


async def require_anon_nav_allowed(db: AsyncSession) -> None:
    """Raise 401 unless the admin has enabled logged-out navigation and a
    global TMDB key is set. Called by read-only detail/list endpoints when
    their optional-auth dependency resolves to no user - re-checked here
    since these endpoints are reachable directly, not just through a page
    the frontend middleware already gated."""
    gs = await _get_global_settings(db)
    if not (gs and gs.enable_logged_out_navigation and gs.tmdb_api_key):
        raise HTTPException(status_code=401, detail="Not authenticated")


async def get_user_tmdb_key(db: AsyncSession, user_id: int) -> str | None:
    cache_key = f"tmdb_key_{user_id}"
    if cache_key not in db.info:
        result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
        settings_row = result.scalar_one_or_none()
        if settings_row and settings_row.tmdb_api_key:
            db.info[cache_key] = settings_row.tmdb_api_key
        else:
            gs = await _get_global_settings(db)
            db.info[cache_key] = gs.tmdb_api_key if gs else None
    return db.info[cache_key]


def _effective_radarr(user_settings: UserSettings | None, global_settings: GlobalSettings | None):
    """Return the settings object whose Radarr config is fully configured, user first."""
    for s in (user_settings, global_settings):
        if s and all([s.radarr_url, s.radarr_token, s.radarr_root_folder, s.radarr_quality_profile]):
            return s
    return None


def _effective_sonarr(user_settings: UserSettings | None, global_settings: GlobalSettings | None):
    """Return the settings object whose Sonarr config is fully configured, user first."""
    for s in (user_settings, global_settings):
        if s and all([s.sonarr_url, s.sonarr_token, s.sonarr_root_folder, s.sonarr_quality_profile]):
            return s
    return None


def check_tmdb_key(api_key: str | None) -> bool:
    if api_key:
        return True
    return bool(getattr(tmdb.settings, "tmdb_api_key", None))


def _extract_movie_certification(data: dict, country: str = "US") -> str | None:
    for entry in data.get("release_dates", {}).get("results", []):
        if entry.get("iso_3166_1") == country:
            for rd in entry.get("release_dates", []):
                cert = rd.get("certification", "").strip()
                if cert:
                    return cert
    return None


def _extract_movie_release_dates(data: dict, country: str = "US") -> dict:
    results = data.get("release_dates", {}).get("results", [])
    us_entry = next((e for e in results if e.get("iso_3166_1") == country), None)
    digital = physical = None
    if us_entry:
        for rd in us_entry.get("release_dates", []):
            t = rd.get("type")
            d = (rd.get("release_date") or "")[:10] or None
            if t == 4 and not digital:
                digital = d
            elif t == 5 and not physical:
                physical = d
    return {"digital": digital, "physical": physical}


def _extract_show_content_rating(data: dict, country: str = "US") -> str | None:
    for entry in data.get("content_ratings", {}).get("results", []):
        if entry.get("iso_3166_1") == country:
            rating = entry.get("rating", "").strip()
            if rating:
                return rating
    return None


def format_media(media: Media) -> dict:
    from core.enrichment import is_unmapped_tvdb_episode

    cast = []
    raw_cast = (media.tmdb_data or {}).get("cast", [])
    for c in raw_cast:
        cast.append(
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path"))
                if c.get("profile_path")
                else None,
            }
        )

    return {
        "id": media.id,
        "tmdb_id": media.tmdb_id,
        "tvdb_id": media.tvdb_id,
        "imdb_id": media.imdb_id,
        "type": media.media_type,
        "title": media.title,
        "original_title": media.original_title,
        "overview": media.overview,
        "poster_path": media.poster_path,
        "backdrop_path": media.backdrop_path,
        "release_date": media.release_date,
        "runtime": media.runtime,
        "tmdb_rating": media.tmdb_rating,
        "tagline": media.tagline,
        "status": media.status,
        "season_number": media.season_number,
        "episode_number": media.episode_number,
        "show_title": media.show.title if media.show else None,
        "show_tmdb_id": media.show.tmdb_id if media.show else None,
        "show_tvdb_id": media.show.tvdb_id if media.show else None,
        "show_poster_path": media.show.poster_path if media.show else None,
        "show_backdrop_path": media.show.backdrop_path if media.show else None,
        "tvdb_sourced": is_unmapped_tvdb_episode(media),
        "genres": (media.tmdb_data or {}).get("genres", []),
        "cast": cast[:12],
        "collection": (media.tmdb_data or {}).get("collection"),
        "adult": media.adult,
        "has_mid_credits_scene": (media.tmdb_data or {}).get("has_mid_credits_scene", False),
        "has_post_credits_scene": (media.tmdb_data or {}).get("has_post_credits_scene", False),
    }


@router.get("")
async def list_media(
    type: MediaType | None = Query(None),
    sort: str = Query(default="created_at"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    genre: list[str] = Query(default=[]),
    year: list[int] = Query(default=[]),
    watched: list[str] = Query(default=[]),
    my_rating: list[MyRatingValue] = Query(default=[]),
    # in_list = in|out: membership of any of the user's lists (#255).
    in_list: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    offset = (page - 1) * page_size

    filters = [Collection.user_id == current_user.id]
    if in_list in ("in", "out"):
        in_list_exists = (
            select(ListItem.id)
            .join(UserList, UserList.id == ListItem.list_id)
            .where(ListItem.media_id == Media.id, UserList.user_id == current_user.id)
            .exists()
        )
        filters.append(in_list_exists if in_list == "in" else ~in_list_exists)
    if type:
        filters.append(Media.media_type == type)
    if genre:
        filters.append(or_(*[
            sa_cast(Media.tmdb_data["genres"], Text).contains(f'"{g}"') for g in genre
        ]))
    if year:
        filters.append(or_(*[Media.release_date.like(f'{y}%') for y in year]))
    if my_rating:
        # Personal title ratings are user-scoped. Season ratings use the same
        # table, so exclude them explicitly from collection-level filters.
        rated_media_ids = select(Rating.media_id).where(
            Rating.user_id == current_user.id,
            Rating.season_number.is_(None),
            my_rating_value_sql(Rating.rating).in_(my_rating),
        )
        filters.append(Media.id.in_(rated_media_ids))
    watched_states = set(watched)
    if watched_states and watched_states != {"watched", "unwatched"}:
        watched_exists = (
            select(WatchEvent.id)
            .where(WatchEvent.media_id == Media.id, WatchEvent.user_id == current_user.id, WatchEvent.completed == True)
            .exists()
        )
        filters.append(watched_exists if "watched" in watched_states else ~watched_exists)

    base_query = (
        select(Media)
        .options(joinedload(Media.show))
        .join(Collection, Collection.media_id == Media.id)
        .where(*filters)
    )

    # Count total
    count_query = (
        select(func.count())
        .select_from(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(*filters)
    )
    total_result = await db.execute(count_query)
    total_count = total_result.scalar_one()
    total_pages = (total_count + page_size - 1) // page_size

    # Sort and Paginate
    # Every sort here is paginated, so each one needs a unique final key or rows
    # shift between pages and items get shown twice or skipped entirely.
    if sort == "last_watched":
        last_watched_sq = (
            select(WatchEvent.media_id, func.max(WatchEvent.watched_at).label("last_watched_at"))
            .where(WatchEvent.user_id == current_user.id)
            .group_by(WatchEvent.media_id)
            .subquery()
        )
        query = (
            base_query
            .outerjoin(last_watched_sq, last_watched_sq.c.media_id == Media.id)
            .order_by(last_watched_sq.c.last_watched_at.desc().nulls_last(), Media.id.desc())
            .offset(offset).limit(page_size)
        )
    elif sort == "user_rating":
        query = (
            base_query
            .outerjoin(
                Rating,
                and_(
                    Rating.media_id == Media.id,
                    Rating.user_id == current_user.id,
                    Rating.season_number.is_(None),
                ),
            )
            .order_by(Rating.rating.desc().nulls_last(), Media.tmdb_rating.desc().nulls_last(), Media.id.desc())
            .offset(offset).limit(page_size)
        )
    else:
        sort_map = {
            "rating": Media.tmdb_rating.desc().nulls_last(),
            "release_date": Media.release_date.desc().nulls_last(),
            "title": func.lower(Media.title).asc(),
            "created_at": Collection.added_at.desc(),
        }
        order = sort_map.get(sort, Collection.added_at.desc())
        query = base_query.order_by(order, Media.id.desc()).offset(offset).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()

    results = [format_media(m) for m in items]
    await enrich_with_state(db, current_user.id, results)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        media_ids = [r["id"] for r in results if r.get("id")]
        translations = await get_media_translations(db, media_ids, lang)
        apply_media_translations(results, translations)
    return {
        "page": page,
        "page_size": page_size,
        "total_results": total_count,
        "total_pages": total_pages,
        "results": results,
    }


@router.get("/years")
async def list_media_years(
    type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Distinct release years present in the user's collection, for the year filter."""
    result = await db.execute(
        select(func.substr(Media.release_date, 1, 4))
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == type,
            Media.release_date.isnot(None),
            Media.release_date != "",
        )
        .distinct()
    )
    years = sorted(
        {int(row[0]) for row in result.all() if row[0] and row[0].isdigit()},
        reverse=True,
    )
    return {"years": years}


@router.get("/find-by-imdb")
async def find_by_imdb(
    imdb_id: str = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Resolve an IMDB ID to a TMDB TV show via the TMDB /find endpoint."""
    imdb_id = imdb_id.strip()
    if not imdb_id.startswith("tt"):
        raise HTTPException(status_code=400, detail="Invalid IMDB ID — must start with 'tt'")
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=400, detail="TMDB API key required")
    try:
        data = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TMDB lookup failed: {e}")
    return [
        {
            "tmdb_id": r["id"],
            "title": r.get("name") or r.get("original_name"),
            "first_air_date": r.get("first_air_date"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
        }
        for r in data.get("tv_results", [])
    ]


@router.get("/search-tvdb")
async def search_tvdb(
    q: str = Query(..., min_length=2),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    from routers.shows import get_user_tvdb_key
    from core import tvdb as tvdb_client

    api_key = await get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    try:
        results = await tvdb_client.search_series(q, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB search failed: {e}")
    return results


async def _apply_search_translations(db: AsyncSession, user_id: int, items: list[dict], lang: str | None) -> None:
    """Overlay the user's stored metadata-language translations onto library
    rows in search results, so a French profile doesn't see English titles (#417)."""
    if not lang:
        return
    media_ids = [i["id"] for i in items if i.get("id")]
    if media_ids:
        apply_media_translations(items, await get_media_translations(db, media_ids, lang))


@router.get("/search")
async def search_media(
    q: str = Query(..., min_length=2),
    type: str | None = Query(None),
    year: int | None = Query(None),
    page: int = Query(1, ge=1),
    in_library: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    lang = await get_user_metadata_language(db, effective_user_id)

    valid_types = {m.value for m in MediaType} | {"person", "collection", "network", "studio"}
    if type is not None and type not in valid_types:
        type = None

    # Collection search: TMDB only, no local DB
    if type == "collection":
        tmdb_key = await get_user_tmdb_key(db, effective_user_id)
        if not check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await tmdb.search_collection(q, page=page, api_key=tmdb_key)
            collections = [
                {
                    "id": None,
                    "tmdb_id": c.get("id"),
                    "type": "collection",
                    "title": c.get("name"),
                    "poster_path": tmdb.poster_url(c.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(c.get("backdrop_path"), size="w1280"),
                    "overview": c.get("overview"),
                    "in_library": False,
                }
                for c in data.get("results", [])
            ]
        except Exception as e:
            print(f"TMDB collection search error: {e}")
            collections = []
            data = {}
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": collections,
        }

    # People search: TMDB only, no local DB
    if type == "person":
        tmdb_key = await get_user_tmdb_key(db, effective_user_id)
        if not check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await tmdb.search_people(q, page=page, api_key=tmdb_key)
            people = [
                {
                    "id": None,
                    "tmdb_id": p.get("id"),
                    "type": "person",
                    "title": p.get("name"),
                    "poster_path": tmdb.poster_url(p.get("profile_path")),
                    "known_for_department": p.get("known_for_department"),
                    "in_library": False,
                }
                for p in data.get("results", [])
            ]
        except Exception as e:
            print(f"TMDB people search error: {e}")
            people = []
            data = {}
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": people,
        }

    # Studio (production company) search: TMDB /search/company. Results link to
    # the /studio/{id} browse page.
    if type == "studio":
        tmdb_key = await get_user_tmdb_key(db, effective_user_id)
        if not check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await tmdb.search_company(q, page=page, api_key=tmdb_key)
        except Exception as e:
            print(f"TMDB company search error: {e}")
            data = {}
        studios = [
            {
                "id": None,
                "tmdb_id": c.get("id"),
                "type": "studio",
                "title": c.get("name"),
                "logo_path": tmdb.poster_url(c.get("logo_path")) if c.get("logo_path") else None,
                "origin_country": c.get("origin_country") or None,
                "in_library": False,
            }
            for c in data.get("results", [])
            if c.get("id")
        ]
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", len(studios)),
            "results": studios,
        }

    # Network search: TMDB has no network-search endpoint, so match a curated
    # list of major networks (core/networks.py) unioned with the networks
    # actually attached to shows in the local DB. Results link to /network/{id}.
    if type == "network":
        db_rows = await db.execute(
            text(
                """
                SELECT (n->>'id')::int AS id,
                       max(n->>'name') AS name,
                       max(n->>'logo_path') AS logo_path,
                       max(n->>'origin_country') AS origin_country,
                       count(*) AS shows
                FROM shows, jsonb_array_elements(coalesce(tmdb_data->'networks', '[]'::jsonb)) n
                WHERE n->>'id' IS NOT NULL AND n->>'name' ILIKE :pat
                GROUP BY 1
                ORDER BY shows DESC
                LIMIT 60
                """
            ),
            {"pat": f"%{q}%"},
        )
        by_id: dict[int, dict] = {}
        for row in db_rows:
            logo = row.logo_path
            by_id[row.id] = {
                "id": None,
                "tmdb_id": row.id,
                "type": "network",
                "title": row.name,
                "logo_path": (logo if (logo or "").startswith("http") else tmdb.poster_url(logo)) if logo else None,
                "origin_country": row.origin_country or None,
                "in_library": False,
                "_shows": row.shows,
            }
        for cur in search_curated_networks(q):
            by_id.setdefault(
                cur["id"],
                {
                    "id": None,
                    "tmdb_id": cur["id"],
                    "type": "network",
                    "title": cur["name"],
                    "logo_path": None,
                    "origin_country": cur.get("origin_country") or None,
                    "in_library": False,
                    "_shows": 0,
                },
            )
        networks = sorted(by_id.values(), key=lambda n: (-n["_shows"], n["title"].lower()))
        for n in networks:
            n.pop("_shows", None)
        return {
            "page": 1,
            "total_pages": 1,
            "total_results": len(networks),
            "results": networks,
        }

    # Episode search: local DB only (TMDB has no episode search endpoint)
    if type == MediaType.episode:
        db_query = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .where(Media.media_type == MediaType.episode)
            .limit(50)
        )
        result = await db.execute(db_query)
        items = result.scalars().all()
        formatted = [format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        await _apply_search_translations(db, effective_user_id, formatted, lang)
        return {"page": 1, "total_pages": 1, "total_results": len(formatted), "results": formatted}

    # Collection-only filter: search local DB, skip TMDB entirely
    if in_library:
        PAGE_SIZE = 24
        lib_q = (
            select(Media)
            .options(joinedload(Media.show))
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == effective_user_id,
                or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")),
            )
        )
        if type and type in {m.value for m in MediaType}:
            lib_q = lib_q.where(Media.media_type == type)
        else:
            lib_q = lib_q.where(Media.media_type != MediaType.episode)
        count_result = await db.execute(select(func.count()).select_from(lib_q.subquery()))
        total = count_result.scalar_one()
        lib_q = lib_q.order_by(Media.title).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
        items_result = await db.execute(lib_q)
        items = items_result.scalars().all()
        formatted = [format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        await _apply_search_translations(db, effective_user_id, formatted, lang)
        return {
            "page": page,
            "total_pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "total_results": total,
            "results": formatted,
        }

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)

    # No TMDB key: fall back to local title search
    if not check_tmdb_key(tmdb_key):
        db_query = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .limit(30)
        )
        if type:
            db_query = db_query.where(Media.media_type == type)
        else:
            db_query = db_query.where(Media.media_type != MediaType.episode)
        result = await db.execute(db_query)
        items = result.scalars().all()
        formatted = [format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        await _apply_search_translations(db, effective_user_id, formatted, lang)
        return {"page": 1, "total_pages": 1, "total_results": len(formatted), "results": formatted}

    # 1. Search TMDB (primary source for ordering)
    raw_results = []
    total_pages = 1
    total_results = 0
    try:
        if type == MediaType.movie:
            data = await tmdb.search_movies(q, page=page, year=year, api_key=tmdb_key, language=lang)
            raw_results = data.get("results", [])
            for res in raw_results:
                res["media_type"] = "movie"
            total_pages = data.get("total_pages", 1)
            total_results = data.get("total_results", 0)
        elif type == MediaType.series:
            data = await tmdb.search_shows(q, page=page, year=year, api_key=tmdb_key, language=lang)
            raw_results = data.get("results", [])
            for res in raw_results:
                res["media_type"] = "tv"
            total_pages = data.get("total_pages", 1)
            total_results = data.get("total_results", 0)
        else:
            # "All": movies + shows + people, interleaved by TMDB popularity score
            movie_data, show_data, people_data = await asyncio.gather(
                tmdb.search_movies(q, page=page, api_key=tmdb_key, language=lang),
                tmdb.search_shows(q, page=page, api_key=tmdb_key, language=lang),
                tmdb.search_people(q, page=page, api_key=tmdb_key),
            )
            movie_results = movie_data.get("results", [])
            for res in movie_results:
                res["media_type"] = "movie"
            show_results = show_data.get("results", [])
            for res in show_results:
                res["media_type"] = "tv"
            people_results = people_data.get("results", [])
            for res in people_results:
                res["media_type"] = "person"
            # Interleave by popularity so relevance is preserved across all three lists
            raw_results = sorted(
                movie_results + show_results + people_results,
                key=lambda x: x.get("popularity", 0),
                reverse=True,
            )
            total_pages = max(
                movie_data.get("total_pages", 1),
                show_data.get("total_pages", 1),
                people_data.get("total_pages", 1),
            )
            total_results = (
                movie_data.get("total_results", 0)
                + show_data.get("total_results", 0)
                + people_data.get("total_results", 0)
            )
    except Exception as e:
        print(f"TMDB search error: {e}")

    # 2. Check which TMDB results are in the local library.
    # Must filter by media_type: TMDB movie/show IDs are in separate namespaces but the
    # integers can collide with episode tmdb_ids in the local DB, corrupting the map.
    tmdb_ids_on_page = [res.get("id") for res in raw_results if res.get("id")]
    local_map: dict[tuple[int, str], Media] = {}
    if tmdb_ids_on_page:
        local_q = (
            select(Media)
            .options(joinedload(Media.show))
            .where(Media.tmdb_id.in_(tmdb_ids_on_page))
        )
        if type == MediaType.movie:
            local_q = local_q.where(Media.media_type == MediaType.movie)
        elif type == MediaType.series:
            local_q = local_q.where(Media.media_type == MediaType.series)
        else:
            # "All" search: only movies and series — episodes have their own separate tab
            local_q = local_q.where(Media.media_type.in_([MediaType.movie, MediaType.series]))
        local_result = await db.execute(local_q)
        local_map = {(m.tmdb_id, m.media_type.value): m for m in local_result.scalars().all()}

    # 3. Build enriched list preserving TMDB relevance order
    enriched = []
    seen_tmdb_ids = set()
    for res in raw_results:
        tmdb_id = res.get("id")
        media_type = res.get("media_type")
        if media_type == "tv":
            media_type = "series"
        if media_type not in ("movie", "series", "person"):
            continue

        seen_tmdb_ids.add(tmdb_id)

        if media_type == "person":
            enriched.append({
                "id": None,
                "tmdb_id": tmdb_id,
                "type": "person",
                "title": res.get("name"),
                "poster_path": tmdb.poster_url(res.get("profile_path")),
                "known_for_department": res.get("known_for_department"),
                "in_library": False,
            })
            continue

        local = local_map.get((tmdb_id, media_type))
        if local:
            item = format_media(local)
            item["type"] = media_type  # TMDB source of truth; local row may differ
            item["in_library"] = True
            if lang:
                # Library rows carry the default-language title; the search result
                # is already in the user's language (#417). A stored translation
                # still wins - it's overlaid below.
                item["title"] = res.get("title") or res.get("name") or item.get("title")
                item["overview"] = res.get("overview") or item.get("overview")
            # Fill in missing display fields from TMDB search result
            if not item.get("poster_path"):
                item["poster_path"] = tmdb.poster_url(res.get("poster_path"))
            if not item.get("release_date"):
                item["release_date"] = res.get("release_date") or res.get("first_air_date")
            if not item.get("title"):
                item["title"] = res.get("title") or res.get("name")
        else:
            item = {
                "id": None,
                "tmdb_id": tmdb_id,
                "type": media_type,
                "title": res.get("title") or res.get("name"),
                "original_title": res.get("original_title") or res.get("original_name"),
                "overview": res.get("overview"),
                "poster_path": tmdb.poster_url(res.get("poster_path")),
                "backdrop_path": tmdb.poster_url(res.get("backdrop_path"), size="w1280"),
                "release_date": res.get("release_date") or res.get("first_air_date"),
                "tmdb_rating": res.get("vote_average"),
                "in_library": False,
                "adult": res.get("adult", False),
            }
        enriched.append(item)

    # 4. On page 1, append local library items that TMDB didn't return
    if page == 1:
        fallback_q = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .where(Media.tmdb_id.notin_(seen_tmdb_ids))
            .limit(10)
        )
        if type:
            fallback_q = fallback_q.where(Media.media_type == type)
        else:
            fallback_q = fallback_q.where(Media.media_type != MediaType.episode)
        fallback_result = await db.execute(fallback_q)
        for m in fallback_result.scalars().all():
            item = format_media(m)
            item["in_library"] = True
            enriched.append(item)

    await enrich_with_state(db, effective_user_id, enriched)
    await _apply_search_translations(db, effective_user_id, enriched, lang)
    return {
        "page": page,
        "total_pages": total_pages,
        "total_results": total_results,
        "results": enriched,
    }


async def _sync_trending(
    type: MediaType,
    page: int = 1,
    api_key: str | None = None,
):
    """Fetch trending data from TMDB."""
    if not check_tmdb_key(api_key):
        return {"results": [], "page": 1, "total_pages": 1, "total_results": 0}

    try:
        if type == MediaType.movie:
            data = await tmdb.get_trending_movies(page=page, api_key=api_key)
        else:
            data = await tmdb.get_trending_shows(page=page, api_key=api_key)
        return data
    except Exception as e:
        print(f"Error fetching trending from TMDB: {e}")
        return {"results": [], "page": 1, "total_pages": 1, "total_results": 0}


@router.get("/trending/movies")
async def trending_movies(
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    data = await _sync_trending(MediaType.movie, page, api_key=tmdb_key)
    tmdb_results = data.get("results", [])

    if not tmdb_results:
        return {"page": page, "total_pages": 1, "total_results": 0, "results": []}

    tmdb_ids = [res["id"] for res in tmdb_results]
    query = (
        select(Media)
        .options(joinedload(Media.show))
        .where(Media.tmdb_id.in_(tmdb_ids), Media.media_type == MediaType.movie)
    )
    result = await db.execute(query)
    local_map = {m.tmdb_id: m for m in result.scalars().all()}

    enriched = []
    for res in tmdb_results:
        tmdb_id = res["id"]
        if tmdb_id in local_map:
            enriched.append({**format_media(local_map[tmdb_id]), "in_library": True})
        else:
            enriched.append(
                {
                    "id": None,
                    "tmdb_id": tmdb_id,
                    "type": MediaType.movie,
                    "title": res.get("title"),
                    "poster_path": tmdb.poster_url(res.get("poster_path")),
                    "release_date": res.get("release_date"),
                    "tmdb_rating": res.get("vote_average"),
                    "in_library": False,
                    "adult": res.get("adult", False),
                }
            )
    await enrich_with_state(db, effective_user_id, enriched)
    return {
        "page": data.get("page", 1),
        "total_pages": data.get("total_pages", 1),
        "total_results": data.get("total_results", 0),
        "results": enriched,
    }


@router.get("/trending/shows")
async def trending_shows(
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    data = await _sync_trending(MediaType.series, page, api_key=tmdb_key)
    tmdb_results = data.get("results", [])

    if not tmdb_results:
        return {"page": page, "total_pages": 1, "total_results": 0, "results": []}

    tmdb_ids = [res["id"] for res in tmdb_results]

    # Collect which of these show TMDB IDs the user has in their library
    collected_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == effective_user_id, ShowModel.tmdb_id.in_(tmdb_ids))
        .distinct()
    )
    in_library: set[int] = {row[0] for row in collected_q.all()}

    enriched = []
    for res in tmdb_results:
        tmdb_id = res["id"]
        enriched.append(
            {
                "id": None,
                "tmdb_id": tmdb_id,
                "type": MediaType.series,
                "title": res.get("name"),
                "poster_path": tmdb.poster_url(res.get("poster_path")),
                "backdrop_path": tmdb.poster_url(res.get("backdrop_path"), size="w1280"),
                "release_date": res.get("first_air_date"),
                "tmdb_rating": res.get("vote_average"),
                "in_library": tmdb_id in in_library,
                "adult": res.get("adult", False),
            }
        )
    await enrich_with_state(db, effective_user_id, enriched)
    return {
        "page": data.get("page", 1),
        "total_pages": data.get("total_pages", 1),
        "total_results": data.get("total_results", 0),
        "results": enriched,
    }


_poster_wall_cache: dict = {"data": None, "ts": 0.0}
_POSTER_WALL_TTL = 3600

# Point-in-time snapshot of trending titles, used as the poster-wall fallback
# for instances with no TMDB key configured (or when a live fetch fails), so
# the logged-out landing page still shows real posters instead of abstract
# tiles. Will look dated over time - that's an acceptable tradeoff since it's
# only ever a fallback.
_FALLBACK_POSTERS: list[dict] = [
    {"poster_path": "/iPOn6DinuVyLY17YM9mKuPofV08.jpg", "title": "Spider-Man: Brand New Day", "media_type": "movie"},
    {"poster_path": "/4LwvU9SZc8QQzW1X1FAPhNbXnEU.jpg", "title": "Minions & Monsters", "media_type": "movie"},
    {"poster_path": "/5rhTDKUhPYvpdQIijFIs5VoWsON.jpg", "title": "The Odyssey", "media_type": "movie"},
    {"poster_path": "/sfQtVlIHljToOwYjhe21KPGzZWK.jpg", "title": "Toy Story 5", "media_type": "movie"},
    {"poster_path": "/fYXqpgPmHMphSF2W30GbTeJVIa5.jpg", "title": "The End of Oak Street", "media_type": "movie"},
    {"poster_path": "/b7Dr8Chzse8VagexAporUu2RtLx.jpg", "title": "The Invite", "media_type": "movie"},
    {"poster_path": "/bRwnj8WEKBCvmfeUNOukJPwB43K.jpg", "title": "Obsession", "media_type": "movie"},
    {"poster_path": "/6JU7E8Vv2M11egkctWVOScxWR75.jpg", "title": "The Last House", "media_type": "movie"},
    {"poster_path": "/jzPwsojjFStf5lR5Nm07w2hH56G.jpg", "title": "Avengers: Doomsday", "media_type": "movie"},
    {"poster_path": "/dgTKahWonzVLeN8Lm22WR2S7D0A.jpg", "title": "Don't Say Good Luck", "media_type": "movie"},
    {"poster_path": "/rS7byWK9cfPfdLeFNlRIaJxH9mN.jpg", "title": "Camp Rock 3", "media_type": "movie"},
    {"poster_path": "/rhGx6E3qRNMgj3i5su2oukNHwIQ.jpg", "title": "Backrooms", "media_type": "movie"},
    {"poster_path": "/1QCWdqzTfh2x9UylVpspIU6QTuM.jpg", "title": "Supergirl", "media_type": "movie"},
    {"poster_path": "/AnJ8IQJI23hNpYXVNaythu061Ru.jpg", "title": "Disclosure Day", "media_type": "movie"},
    {"poster_path": "/6CdoTKnRQHJkjRGxTefFGkPQplB.jpg", "title": "Young Washington", "media_type": "movie"},
    {"poster_path": "/yihdXomYb5kTeSivtFndMy5iDmf.jpg", "title": "Project Hail Mary", "media_type": "movie"},
    {"poster_path": "/4tTrW9dXCByS5wt2pXVWb58zNjz.jpg", "title": "Insidious: Out of the Further", "media_type": "movie"},
    {"poster_path": "/zP19YO60jwEsfKd5Qf1UvA5uJu8.jpg", "title": "The Furious", "media_type": "movie"},
    {"poster_path": "/uRxrNXQWkHoENm3nwVOZDYSCx2F.jpg", "title": "Evil Dead Burn", "media_type": "movie"},
    {"poster_path": "/3sgnSfNT27Bx5O5ukr7B26mhEQq.jpg", "title": "Avatar Aang: The Last Airbender", "media_type": "movie"},
    {"poster_path": "/gpC7h43xPMEV3goYMQShfJbTtLq.jpg", "title": "Lanterns", "media_type": "series"},
    {"poster_path": "/f1VCQIG2iCyOookdgOzwtUpwWC0.jpg", "title": "Reacher", "media_type": "series"},
    {"poster_path": "/7V0Ebks0GgpKvQ7QbLAIdX5dos4.jpg", "title": "House of the Dragon", "media_type": "series"},
    {"poster_path": "/dB4EDhre2dsC2kxYDavyKWqLQwi.jpg", "title": "One Piece", "media_type": "series"},
    {"poster_path": "/gMYZZvnkVNTqSVnVCphWbPXwWwb.jpg", "title": "Silo", "media_type": "series"},
    {"poster_path": "/rzpHPSEgPTpRs8EHbygwsOw7jC0.jpg", "title": "Lioness", "media_type": "series"},
    {"poster_path": "/xsrkiXg8EuNNtbPtbmvCxg95gK7.jpg", "title": "Lucky", "media_type": "series"},
    {"poster_path": "/uRHsiw1wLxPHFXkkv4Ix1s0O6f4.jpg", "title": "Ted Lasso", "media_type": "series"},
    {"poster_path": "/2HKBc5UiFw8JrruHq8S1Y7TnlW0.jpg", "title": "X-Men '97", "media_type": "series"},
    {"poster_path": "/2EewmxXe72ogD0EaWM8gqa0ccIw.jpg", "title": "Bleach", "media_type": "series"},
    {"poster_path": "/7yUY1HUyQuybbvkAAhLzQ7x1l9g.jpg", "title": "A Shop for Killers", "media_type": "series"},
    {"poster_path": "/eM8bbTn8C8vUwwS6upzzm7gX31u.jpg", "title": "Futurama", "media_type": "series"},
    {"poster_path": "/43iXOUo8dw7KfllwOnuu8JSyqFt.jpg", "title": "Forging Justice", "media_type": "series"},
    {"poster_path": "/oHqYrPAsIiTD5m4DuxumV4er8BU.jpg", "title": "Re:ZERO -Starting Life in Another World-", "media_type": "series"},
    {"poster_path": "/fhpa8B6USatHybK04XBbPAB6Mlz.jpg", "title": "My Brilliant Career", "media_type": "series"},
    {"poster_path": "/Q9u5ZSrthOuwkULV41VUqE8vRV.jpg", "title": "Mystic Nine", "media_type": "series"},
    {"poster_path": "/cThLWEGs6BEqY0QZMbU4FAeWwPT.jpg", "title": "Sterling Point", "media_type": "series"},
    {"poster_path": "/in1R2dDc421JxsoRWaIIAqVI2KE.jpg", "title": "The Boys", "media_type": "series"},
    {"poster_path": "/WGyAyBPncfuu8MZhLY9RtfZPM0.jpg", "title": "VisionQuest", "media_type": "series"},
    {"poster_path": "/wP0GdqwVu2g1y3q1KzBXuSrdTvX.jpg", "title": "The Shards", "media_type": "series"},
]


@router.get("/public/poster-wall")
@limiter.limit("20/minute")
async def public_poster_wall(request: Request, db: AsyncSession = Depends(get_db)):
    """Decorative trending posters for the logged-out landing page.

    Unauthenticated by design - only ever returns bare TMDB poster paths and
    titles, never library or user data, so it's safe regardless of the
    instance's public-profile setting.
    """
    now = _time.monotonic()
    if _poster_wall_cache["data"] is not None and now - _poster_wall_cache["ts"] < _POSTER_WALL_TTL:
        return _poster_wall_cache["data"]

    gs = await _get_global_settings(db)
    api_key = gs.tmdb_api_key if gs else None
    if not check_tmdb_key(api_key):
        return {"posters": _FALLBACK_POSTERS}

    posters: list[dict] = []
    try:
        movies, shows = await asyncio.gather(
            tmdb.get_trending_movies(time_window="week", api_key=api_key),
            tmdb.get_trending_shows(time_window="week", api_key=api_key),
        )
        for res in movies.get("results", []):
            if res.get("poster_path") and not res.get("adult"):
                posters.append({"poster_path": res["poster_path"], "title": res.get("title"), "media_type": "movie"})
        for res in shows.get("results", []):
            if res.get("poster_path") and not res.get("adult"):
                posters.append({"poster_path": res["poster_path"], "title": res.get("name"), "media_type": "series"})
    except Exception as e:
        print(f"Error fetching poster wall from TMDB: {e}")
        return {"posters": _FALLBACK_POSTERS}

    if not posters:
        posters = _FALLBACK_POSTERS

    data = {"posters": posters}
    _poster_wall_cache["data"] = data
    _poster_wall_cache["ts"] = now
    return data


@router.get("/on-air-today")
async def on_air_today(
    page: int = Query(default=1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": [], "page": 1, "total_pages": 1, "total_results": 0}
    # No browser timezone to go on here (plain SSR fetch, unlike the homepage
    # widget) - use the server's configured TZ instead of defaulting to UTC.
    data = await tmdb.get_on_air_today(page=page, api_key=tmdb_key, timezone=settings.tz)
    results = [
        {
            "id": None,
            "tmdb_id": s.get("id"),
            "type": "series",
            "title": s.get("name"),
            "poster_path": tmdb.poster_url(s.get("poster_path")),
            "backdrop_path": tmdb.poster_url(s.get("backdrop_path"), size="w780"),
            "tmdb_rating": s.get("vote_average"),
            "release_date": s.get("first_air_date"),
        }
        for s in data.get("results", [])
    ]
    await enrich_with_state(db, effective_user_id, results)
    return {
        "results": results,
        "page": data.get("page", page),
        "total_pages": data.get("total_pages", 1),
        "total_results": data.get("total_results", 0),
    }


@router.get("/airing-today/collected")
async def airing_today_collected(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """Return today's episodes for the user's collected/watched shows.

    Built from the same per-user calendar computation as /calendar (#194,
    #243) rather than TMDB's own /tv/airing_today list, which is a global
    "popular shows airing around now" feed - a collected show not in that
    feed's first 20 pages (or not TMDB-popular at all) used to be silently
    dropped here even though its actual episode aired today. Reusing the
    calendar's cache also guarantees this widget can't drift from the
    calendar's own Today row (#288).
    """
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    # No key gate here: compute_calendar schedules each show from whichever
    # provider it belongs to (TMDB or TheTVDB) and returns no entries when the
    # matching key is missing.
    from routers.calendar import (
        _background_compute,
        _is_cache_fresh,
        _is_cache_usable,
        _load_or_compute,
        _server_today,
        _watchlist_key,
    )

    # First load after local midnight would otherwise block this widget on a
    # full calendar recompute (two TMDB calls per still-running show).
    # Yesterday's cached payload already has a 14-day forward window that
    # covers today, so serve it immediately and recompute in the background -
    # the next load picks up the fresh row. Fall back to a blocking compute
    # only when there is no usable cache at all (new user, schema bump, or
    # >48h stale). #194
    row = (
        await db.execute(
            select(UserCalendarCache).where(UserCalendarCache.user_id == effective_user_id)
        )
    ).scalars().first()
    fresh = _is_cache_fresh(row, await _watchlist_key(db, effective_user_id))
    if fresh or _is_cache_usable(row):
        calendar = row.payload
        if not fresh:
            asyncio.create_task(_background_compute(effective_user_id))
    else:
        calendar = (await _load_or_compute(db, effective_user_id, force=False))["calendar"]
    # The real current date, not calendar["today"] - that field is stamped at
    # cache-compute time, and the payload served here can be up to ~48h stale,
    # so filtering entries by the live date is what keeps the widget from
    # showing yesterday's row as "today".
    today = _server_today().isoformat()

    results = [
        {
            "id": None,
            "tmdb_id": e.get("show_tmdb_id"),
            "type": "episode",
            "title": e.get("episode_name") or e.get("show_title"),
            "show_title": e.get("show_title"),
            "show_tmdb_id": e.get("show_tmdb_id"),
            "show_tvdb_id": e.get("show_tvdb_id"),
            "season_number": e.get("season_number"),
            "episode_number": e.get("episode_number"),
            "poster_path": e.get("poster_path"),
            "backdrop_path": e.get("poster_path"),
            "release_date": e.get("air_date"),
        }
        for e in calendar.get("entries", [])
        if e.get("air_date") == today
    ]
    await enrich_with_state(db, effective_user_id, results)
    return {"results": results}


def recently_added_order(max_added):
    """Ordering for the Recently Added rail.

    The add-date leads, but media servers stamp a batch of files with the same
    second, so without the rest of these keys Postgres is free to return a
    different arrangement every time and a season comes back shuffled. Grouping
    on show_id keeps one show's episodes together inside a shared timestamp,
    season and episode descending put the newest one first, and the id makes
    the result fully deterministic. Movies have no season/episode, hence
    nulls_last: a DESC sort in Postgres puts NULLs first otherwise."""
    return [
        max_added.desc(),
        Media.show_id.desc().nulls_last(),
        Media.season_number.desc().nulls_last(),
        Media.episode_number.desc().nulls_last(),
        Media.id.desc(),
    ]


@router.get("/recently-added")
async def recently_added(
    type: MediaType | None = Query(None),
    limit: int = Query(default=20, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    # Subquery: latest added_at per media for this user (deduplicates movies in both Plex+Jellyfin)
    coll_subq = (
        select(Collection.media_id, func.max(Collection.added_at).label("max_added"))
        .where(Collection.user_id == current_user.id)
        .group_by(Collection.media_id)
        .subquery()
    )
    media_filters = [
        # Exclude episodes missing season/episode numbers — they are unidentifiable
        # orphans (created by webhook before the show was synced) and cannot be displayed.
        or_(
            Media.media_type != MediaType.episode,
            and_(Media.season_number.isnot(None), Media.episode_number.isnot(None)),
        )
    ]
    if type:
        media_filters.append(Media.media_type == type)
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    user_settings = settings_q.scalar_one_or_none()
    if user_settings and user_settings.hide_watched_from_recently_added:
        watched_exists = (
            select(WatchEvent.id)
            .where(WatchEvent.media_id == Media.id, WatchEvent.user_id == current_user.id, WatchEvent.completed == True)
            .exists()
        )
        media_filters.append(~watched_exists)
    query = (
        select(Media)
        .join(coll_subq, coll_subq.c.media_id == Media.id)
        .options(joinedload(Media.show))
        .where(*media_filters)
        .order_by(*recently_added_order(coll_subq.c.max_added))
        .limit(limit)
    )
    result = await db.execute(query)
    items = [format_media(m) for m in result.scalars().all()]
    await enrich_with_state(db, current_user.id, items)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        media_ids = [i["id"] for i in items if i.get("id")]
        translations = await get_media_translations(db, media_ids, lang)
        apply_media_translations(items, translations)
    return {"results": items}


_PERSON_PAGE_SIZE = 20

@router.get("/person/{person_id}")
async def get_person_details(
    person_id: int,
    page: int = Query(1, ge=1),
    collection: str | None = Query(None),  # "in" | "out" | None (no filter)
    genre: list[str] = Query(default=[]),  # OR'd together — any selected genre matches
    year: list[int] = Query(default=[]),  # OR'd together — any selected year matches
    min_rating: str | None = Query(None),  # "9".."5" (N+ stars) or "lt5" (under 5 stars)
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    try:
        tmdb_key = await get_user_tmdb_key(db, effective_user_id)
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="TMDB API Key not configured")
        data = await tmdb.get_person(person_id, api_key=tmdb_key)
        credits = data.get("combined_credits", {})
        formatted_credits = []
        for c in credits.get("cast", []):
            m_type = "movie" if c.get("media_type") == "movie" else "series"
            popularity = c.get("popularity", 0)
            if c.get("media_type") == "tv":
                episode_count = c.get("episode_count") or 0
                role_weight = min(episode_count, 20) / 20.0
            else:
                order = c.get("order") or 0
                role_weight = max(0.05, 1.0 - order * 0.05)
            formatted_credits.append({
                "tmdb_id": c.get("id"),
                "type": m_type,
                "title": c.get("title") or c.get("name"),
                "poster_path": tmdb.poster_url(c.get("poster_path")),
                "release_date": c.get("release_date") or c.get("first_air_date"),
                "character": c.get("character"),
                "popularity": popularity,
                "adult": c.get("adult", False),
                "genre_ids": c.get("genre_ids", []),
                "vote_average": c.get("vote_average") or 0,
                "_score": popularity * max(role_weight, 0.05),
            })
        _crew_dept_weight = {"Directing": 1.0, "Writing": 0.9, "Production": 0.7, "Creator": 1.0}
        for c in credits.get("crew", []):
            m_type = "movie" if c.get("media_type") == "movie" else "series"
            popularity = c.get("popularity", 0)
            role_weight = _crew_dept_weight.get(c.get("department", ""), 0.5)
            formatted_credits.append({
                "tmdb_id": c.get("id"),
                "type": m_type,
                "title": c.get("title") or c.get("name"),
                "poster_path": tmdb.poster_url(c.get("poster_path")),
                "release_date": c.get("release_date") or c.get("first_air_date"),
                "character": c.get("job"),
                "popularity": popularity,
                "adult": c.get("adult", False),
                "genre_ids": c.get("genre_ids", []),
                "vote_average": c.get("vote_average") or 0,
                "_score": popularity * role_weight,
            })
        # Deduplicate by tmdb_id — a person may appear in multiple episodes of the
        # same show; keep the entry with the highest score.
        seen: dict[int, int] = {}  # tmdb_id -> index in formatted_credits
        deduped: list[dict] = []
        for credit in formatted_credits:
            tid = credit["tmdb_id"]
            if tid in seen:
                if credit["_score"] > deduped[seen[tid]]["_score"]:
                    deduped[seen[tid]] = credit
            else:
                seen[tid] = len(deduped)
                deduped.append(credit)
        deduped.sort(key=lambda x: x["_score"], reverse=True)
        for credit in deduped:
            del credit["_score"]

        # Cheap in-memory filters first (no DB work) to shrink the list before
        # the collection cross-reference below, which does need a DB round-trip.
        # Selections within a filter are OR'd (any selected genre/year matches);
        # the different filters are AND'd together.
        if genre:
            def _matches_any_genre(credit: dict) -> bool:
                genre_map = MOVIE_GENRE_IDS if credit["type"] == "movie" else TV_GENRE_IDS
                target_ids = {genre_map[g] for g in genre if g in genre_map}
                return bool(target_ids & set(credit.get("genre_ids", [])))
            deduped = [c for c in deduped if _matches_any_genre(c)]
        if year:
            year_strs = {str(y) for y in year}
            deduped = [c for c in deduped if (c.get("release_date") or "")[:4] in year_strs]
        if min_rating == "lt5":
            deduped = [c for c in deduped if c.get("vote_average", 0) < 5]
        elif min_rating:
            try:
                threshold = float(min_rating)
            except ValueError:
                threshold = None
            if threshold is not None:
                deduped = [c for c in deduped if c.get("vote_average", 0) >= threshold]

        for credit in deduped:
            credit.pop("genre_ids", None)
            credit.pop("vote_average", None)

        if collection in ("in", "out"):
            # Filter before paginating so total_credits/page counts reflect the
            # filtered set, not the full filmography (enrich_with_state is a
            # handful of batched queries regardless of list size, same as any
            # other listing endpoint here).
            await enrich_with_state(db, effective_user_id, deduped)
            wants_in_library = collection == "in"
            deduped = [c for c in deduped if bool(c.get("in_library")) == wants_in_library]

        total_credits = len(deduped)
        start = (page - 1) * _PERSON_PAGE_SIZE
        top_credits = deduped[start:start + _PERSON_PAGE_SIZE]
        if collection not in ("in", "out"):
            await enrich_with_state(db, effective_user_id, top_credits)

        # Which of the user's lists contain this person?
        user_list_ids_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
        user_list_ids = [r[0] for r in user_list_ids_q.all()]
        person_in_lists: list[int] = []
        if user_list_ids:
            li_q = await db.execute(
                select(ListItem.list_id)
                .join(Media, Media.id == ListItem.media_id)
                .where(
                    ListItem.list_id.in_(user_list_ids),
                    Media.tmdb_id == person_id,
                    Media.media_type == MediaType.person,
                )
            )
            person_in_lists = [r[0] for r in li_q.all()]

        return {
            "tmdb_id": data.get("id"),
            "name": data.get("name"),
            "biography": data.get("biography"),
            "profile_path": tmdb.poster_url(data.get("profile_path"), size="h632"),
            "birthday": data.get("birthday"),
            "place_of_birth": data.get("place_of_birth"),
            "known_for_department": data.get("known_for_department"),
            "credits": top_credits,
            "total_credits": total_credits,
            "page": page,
            "page_size": _PERSON_PAGE_SIZE,
            "collection": collection,
            "in_lists": person_in_lists,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Person not found: {e}")


@router.get("/collection/{collection_id}")
async def get_collection_details(
    collection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    try:
        tmdb_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="TMDB API Key not configured")

        data, genre_data = await asyncio.gather(
            tmdb.get_collection(collection_id, api_key=tmdb_key),
            tmdb.get_genre_list(api_key=tmdb_key),
        )

        genre_map = {g["id"]: g["name"] for g in genre_data.get("genres", [])}
        parts_data = sorted(data.get("parts", []), key=lambda x: x.get("release_date") or "")

        # Fetch credits for all parts in parallel (cap at 15 to avoid long waits)
        credit_results = await asyncio.gather(
            *[tmdb.get_movie_credits(p["id"], api_key=tmdb_key) for p in parts_data[:15]],
            return_exceptions=True,
        )

        # Aggregate unique genres from all parts
        all_genre_ids: set[int] = set()
        for p in parts_data:
            all_genre_ids.update(p.get("genre_ids", []))
        genres = [genre_map[gid] for gid in all_genre_ids if gid in genre_map]

        # Aggregate cast: rank by number of appearances across films, then popularity
        person_data: dict[int, dict] = {}
        for credits in credit_results:
            if isinstance(credits, Exception):
                continue
            for person in credits.get("cast", [])[:20]:
                pid = person.get("id")
                if pid not in person_data:
                    person_data[pid] = {
                        "tmdb_id": pid,
                        "name": person.get("name"),
                        "profile_path": tmdb.poster_url(person.get("profile_path"), size="w185"),
                        "appearances": 0,
                        "popularity": person.get("popularity", 0),
                    }
                person_data[pid]["appearances"] += 1

        cast = sorted(
            person_data.values(),
            key=lambda x: (-x["appearances"], -x["popularity"]),
        )[:15]

        parts = [
            {
                "tmdb_id": p.get("id"),
                "type": "movie",
                "title": p.get("title"),
                "poster_path": tmdb.poster_url(p.get("poster_path")),
                "backdrop_path": tmdb.poster_url(p.get("backdrop_path"), size="w1280"),
                "release_date": p.get("release_date"),
                "tmdb_rating": p.get("vote_average"),
                "overview": p.get("overview"),
            }
            for p in parts_data
        ]
        await enrich_with_state(db, current_user.id, parts)

        return {
            "id": data.get("id"),
            "name": data.get("name"),
            "overview": data.get("overview"),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(data.get("backdrop_path"), size="w1280"),
            "genres": genres,
            "cast": cast,
            "parts": parts,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Collection not found: {e}")


def _format_studio(data: dict) -> dict:
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "logo_path": tmdb.poster_url(data.get("logo_path"), size="w500") if data.get("logo_path") else None,
        "origin_country": data.get("origin_country") or None,
        "homepage": data.get("homepage") or None,
    }


@router.get("/network/{network_id}")
async def get_network_details(
    network_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """Header data for the /network/{id} browse page (its titles come from
    /media/tmdb/list?network=)."""
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    try:
        return _format_studio(await tmdb.get_network(network_id, api_key=tmdb_key))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Network not found: {e}")


@router.get("/company/{company_id}")
async def get_company_details(
    company_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """Header data for the /studio/{id} browse page (its titles come from
    /media/tmdb/list?company=)."""
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    try:
        return _format_studio(await tmdb.get_company(company_id, api_key=tmdb_key))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Company not found: {e}")


_COLLECTION_CHECKS = {
    "in": lambda i: bool(i.get("in_library")),
    "out": lambda i: not i.get("in_library"),
}
_WATCH_CHECKS = {
    "watched": lambda i: bool(i.get("watched")),
    "unwatched": lambda i: not i.get("watched") and not i.get("watch_started"),
    "started": lambda i: bool(i.get("watch_started")) and not i.get("watched"),
}
_ARR_CHECKS = {
    "added": lambda i: bool(i.get("is_monitored")),
    "notadded": lambda i: not i.get("is_monitored"),
}
# in_list = in|out: membership of any of the user's lists (#255).
_IN_LIST_CHECKS = {
    "in": lambda i: bool(i.get("in_lists")),
    "out": lambda i: not i.get("in_lists"),
}
# dropped = in|out: titles you dropped, e.g. to keep them out of Explore (#532).
_DROPPED_CHECKS = {
    "in": lambda i: bool(i.get("dropped")),
    "out": lambda i: not i.get("dropped"),
}


def _apply_local_filters(
    items: list[dict], collection: list[str], watch: list[str], arr: list[str], year: list[int] | None = None,
    in_list: list[str] | None = None, my_rating: list[int] | None = None,
    dropped: list[str] | None = None,
) -> list[dict]:
    """Local-only filters get_tmdb_list applies after TMDB enrichment.

    collection/watch/arr/my_rating can't be expressed by TMDB's discover API at all.
    year could (primary_release_year/first_air_date_year), but only as a
    single value - TMDB has no "year A OR year B" for discover, so a
    multi-year selection is applied locally here instead, same as the others.

    Each category is OR'd internally (an item matching any selected value in
    that category passes) and AND'd across categories - same convention as
    the genre/year filters on /media/list. An unrecognized value contributes
    no check, so a category made up entirely of unrecognized values is a
    no-op rather than matching nothing.
    """
    for values, checks in (
        (collection, _COLLECTION_CHECKS), (watch, _WATCH_CHECKS), (arr, _ARR_CHECKS),
        (in_list or [], _IN_LIST_CHECKS), (dropped or [], _DROPPED_CHECKS),
    ):
        if not values:
            continue
        active = [checks[v] for v in values if v in checks]
        if active:
            items = [i for i in items if any(c(i) for c in active)]
    if year:
        wanted = {str(y) for y in year}
        items = [i for i in items if (i.get("release_date") or "")[:4] in wanted]
    if my_rating:
        wanted_ratings = set(my_rating)
        items = [
            i for i in items
            if i.get("user_rating") is not None and my_rating_value(i["user_rating"]) in wanted_ratings
        ]
    return items


def _expand_excluded_languages(codes: list[str]) -> set[str]:
    """Lower-cased set of original-language codes to hide. TMDB files
    Cantonese-language titles under "cn" rather than "zh", so excluding
    Chinese has to cover both or those titles keep showing up."""
    excluded = {c.strip().lower() for c in codes if c and c.strip()}
    if "zh" in excluded:
        excluded.add("cn")
    return excluded


def _paginate_matches(matched: list[dict], page: int, page_size: int) -> tuple[list[dict], int]:
    """Slice a full scanned-and-filtered match list into one fixed-size page.

    total_pages is an approximation: the real total isn't knowable without
    scanning every remaining TMDB page, so this only ever advertises one page
    ahead of the current one when a next page is known to exist.
    """
    page_items = matched[(page - 1) * page_size : page * page_size]
    has_more = len(matched) > page * page_size
    total_pages = page + 1 if has_more else max(page, 1)
    return page_items, total_pages


@router.get("/tmdb/list")
async def get_tmdb_list(
    type: MediaType = Query(...),
    category: str = Query("popular"),
    page: int = Query(1, ge=1),
    genre: list[str] = Query(default=[]),  # OR'd together via TMDB's own with_genres "|" syntax
    # year can't be OR'd in a single TMDB discover request (no multi-value
    # param for it) - applied as a local filter alongside collection/watch/arr
    # below instead, so a multi-year selection still works in one response.
    year: list[int] = Query(default=[]),
    min_rating: float | None = Query(None),
    status: str | None = Query(None),
    original_language: str | None = Query(None),
    # Original languages to leave out. TMDB's discover has no "without"
    # counterpart to with_original_language, so these are dropped locally
    # from each scanned page, like the collection/watch filters below.
    exclude_language: list[str] = Query(default=[]),
    # Genres to leave out. Unlike language, TMDB discover supports this
    # natively (without_genres), so it is pushed upstream rather than
    # filtered locally.
    exclude_genre: list[str] = Query(default=[]),
    # Restrict discover to one TV network (with_networks, TV only) or one
    # production company (with_companies, movie or TV). Powers the
    # /network/{id} and /studio/{id} browse pages.
    network: int | None = Query(None),
    company: int | None = Query(None),
    # Local-state filters, applied after TMDB enrichment (OR'd within each,
    # same convention as genre above): collection = in|out,
    # watch = watched|unwatched|started, arr = added|notadded.
    collection: list[str] = Query(default=[]),
    watch: list[str] = Query(default=[]),
    arr: list[str] = Query(default=[]),
    # in_list = in|out: membership of any of the user's lists (#255).
    in_list: list[str] = Query(default=[]),
    my_rating: list[MyRatingValue] = Query(default=[]),
    # dropped = in|out: titles you dropped (#532).
    dropped: list[str] = Query(default=[]),
    # Titles hidden from Explore (#187) are left out of Explore; hidden=in lists
    # only them instead, so they can be found and shown again.
    hidden: list[str] = Query(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        # Anonymous browsing is only allowed when the admin has opted in and a
        # global TMDB key is actually set - mirrors the check in
        # /profile/public-access-status, which the frontend middleware gates
        # page access on. Re-checked here since this endpoint is reachable
        # directly, not just through the page.
        gs = await _get_global_settings(db)
        if not (gs and gs.enable_logged_out_navigation and gs.tmdb_api_key):
            raise HTTPException(status_code=401, detail="Not authenticated")
        tmdb_key = gs.tmdb_api_key
        # No personal library/watch history to filter on without a user.
        collection, watch, arr, my_rating, dropped, hidden = [], [], [], [], [], []
    else:
        tmdb_key = await get_user_tmdb_key(db, current_user.id)

    # with_networks is a TV-only discover constraint - a /network/{id} page only
    # ever wants shows regardless of what `type` the client passed.
    if network is not None:
        type = MediaType.series

    try:
        if not check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}

        category_sort_map = {
            "popular": "popularity.desc",
            "top_rated": "vote_average.desc",
            "trending": "popularity.desc",
        }
        # A network/company constraint always goes through discover (there's no
        # "popular titles on network X" list endpoint).
        by_studio = network is not None or company is not None
        has_filters = bool(genre or exclude_genre or min_rating or status or original_language) or by_studio

        # Explore cards render straight from these TMDB responses, so ask TMDB
        # for the user's Metadata Language directly - detail pages and list
        # cards already translate, Explore was the one place still hardcoded
        # to TMDB's default English (#235 follow-up). No profile to read a
        # language from when browsing anonymously.
        metadata_lang = await get_user_metadata_language(db, current_user.id) if current_user else None

        async def _fetch_tmdb_page(fetch_page: int) -> dict:
            if has_filters:
                sort_by = category_sort_map.get(category, "popularity.desc")
                # Browsing a whole network/company catalogue: drop the default
                # vote-count floor so older/low-vote back-catalogue still shows
                # (popularity sort keeps the obscure stuff at the bottom).
                studio_vote_min = 0 if by_studio else None
                if type == MediaType.movie:
                    genre_ids = [MOVIE_GENRE_IDS[g] for g in genre if g in MOVIE_GENRE_IDS]
                    without_ids = [MOVIE_GENRE_IDS[g] for g in exclude_genre if g in MOVIE_GENRE_IDS]
                    return await tmdb.discover_movies(
                        page=fetch_page, genre_ids=genre_ids or None,
                        without_genre_ids=without_ids or None,
                        min_rating=min_rating, sort_by=sort_by,
                        vote_count_min=studio_vote_min,
                        with_original_language=original_language,
                        with_companies=company, api_key=tmdb_key,
                        language=metadata_lang,
                    )
                genre_ids = [TV_GENRE_IDS[g] for g in genre if g in TV_GENRE_IDS]
                without_ids = [TV_GENRE_IDS[g] for g in exclude_genre if g in TV_GENRE_IDS]
                status_id = TV_STATUS_IDS.get(status) if status else None
                return await tmdb.discover_shows(
                    page=fetch_page, genre_ids=genre_ids or None,
                    without_genre_ids=without_ids or None,
                    min_rating=min_rating, sort_by=sort_by,
                    vote_count_min=studio_vote_min,
                    status=status_id, with_original_language=original_language,
                    with_networks=network, with_companies=company,
                    api_key=tmdb_key, language=metadata_lang,
                )
            if type == MediaType.movie:
                if category == "top_rated":
                    return await tmdb.get_top_rated_movies(page=fetch_page, api_key=tmdb_key, language=metadata_lang)
                if category == "trending":
                    return await tmdb.get_trending_movies(page=fetch_page, api_key=tmdb_key, language=metadata_lang)
                return await tmdb.get_popular_movies(page=fetch_page, api_key=tmdb_key, language=metadata_lang)
            # series/episode
            if category == "top_rated":
                return await tmdb.get_top_rated_shows(page=fetch_page, api_key=tmdb_key, language=metadata_lang)
            if category == "trending":
                return await tmdb.get_trending_shows(page=fetch_page, api_key=tmdb_key, language=metadata_lang)
            return await tmdb.get_popular_shows(page=fetch_page, api_key=tmdb_key, language=metadata_lang)

        async def _build_enriched(results: list[dict]) -> list[dict]:
            tmdb_ids = [res["id"] for res in results]

            # Check local library. Anonymous visitors have no personal
            # collection to match against, so shows never come back "in
            # library" for them (movies below aren't user-scoped, so those
            # are unaffected).
            if type == MediaType.series and current_user is not None:
                # Match against Show.tmdb_id — never use episode tmdb_ids here,
                # as TMDB IDs across shows and episodes share the same number space
                # and collide (causing episodes to appear in show listings).
                show_q = (
                    select(ShowModel.tmdb_id)
                    .join(Media, Media.show_id == ShowModel.id)
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == current_user.id,
                        ShowModel.tmdb_id.in_(tmdb_ids),
                    )
                    .distinct()
                )
                show_result = await db.execute(show_q)
                library_tmdb_ids = {row[0] for row in show_result.all()}
            elif type == MediaType.series:
                library_tmdb_ids = set()
            else:
                query = (
                    select(Media)
                    .where(Media.tmdb_id.in_(tmdb_ids), Media.media_type == MediaType.movie)
                )
                result = await db.execute(query)
                library_tmdb_ids = {m.tmdb_id for m in result.scalars().all()}

            enriched = []
            for res in results:
                tmdb_id = res["id"]
                enriched.append(
                    {
                        "id": None,
                        "tmdb_id": tmdb_id,
                        "type": type,
                        "title": res.get("title") or res.get("name"),
                        "poster_path": tmdb.poster_url(res.get("poster_path")),
                        "release_date": res.get("release_date") or res.get("first_air_date"),
                        "tmdb_rating": res.get("vote_average"),
                        # Shown by the Shows/Movies list view (#120).
                        "overview": res.get("overview") or None,
                        "in_library": tmdb_id in library_tmdb_ids,
                        "adult": res.get("adult", False),
                    }
                )
            if current_user is not None:
                await enrich_with_state(db, current_user.id, enriched)
            return enriched

        excluded_languages = _expand_excluded_languages(exclude_language)

        dropped_ids: set[int] = set()
        if dropped and current_user is not None:
            dropped_movies, dropped_shows = await _dropped_tmdb_ids(db, current_user.id)
            dropped_ids = dropped_movies if type == MediaType.movie else dropped_shows

        # Hidden titles only apply to Explore itself, not to the full
        # catalogue on a /network/{id} or /studio/{id} page.
        hidden_ids: set[int] = set()
        only_hidden = False
        if current_user is not None and not by_studio:
            hidden_ids = await _explore_hidden_tmdb_ids(db, current_user.id, type)
            only_hidden = "in" in hidden
        if only_hidden and not hidden_ids:
            # Nothing hidden: no need to scan TMDB pages for no matches.
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}

        if not (collection or watch or arr or year or in_list or excluded_languages or my_rating or dropped or only_hidden):
            data = await _fetch_tmdb_page(page)
            # Leaving hidden titles out of the one fetched page (instead of
            # rescanning) keeps Explore at one TMDB request; the page is just
            # shorter by the titles hidden on it.
            results = [r for r in data.get("results", []) if r["id"] not in hidden_ids]
            enriched = await _build_enriched(results)
            return {
                "page": data.get("page", 1),
                "total_pages": data.get("total_pages", 1),
                "total_results": data.get("total_results", 0),
                "results": enriched,
            }

        # The local filters drop an unpredictable share of each TMDB page, so
        # scan pages forward and rebuild fixed-size pages of matches.
        PAGE_SIZE = 20
        MAX_SCAN_PAGES = 30
        SCAN_BATCH = 5
        needed = page * PAGE_SIZE
        matched: list[dict] = []
        seen_ids: set[int] = set()
        scan_page = 1
        total_tmdb_pages: int | None = None
        while scan_page <= MAX_SCAN_PAGES and len(matched) <= needed:
            batch_end = min(scan_page + SCAN_BATCH - 1, MAX_SCAN_PAGES)
            if total_tmdb_pages is not None:
                batch_end = min(batch_end, total_tmdb_pages)
            batch_pages = list(range(scan_page, batch_end + 1))
            if not batch_pages:
                break
            datas = await asyncio.gather(*(_fetch_tmdb_page(p) for p in batch_pages))
            if total_tmdb_pages is None:
                total_tmdb_pages = datas[0].get("total_pages", 1)
            batch_results = []
            for d in datas:
                for res in d.get("results", []):
                    # popular/trending ordering shifts between fetches - dedupe
                    if res["id"] not in seen_ids:
                        seen_ids.add(res["id"])
                        batch_results.append(res)
            if excluded_languages:
                batch_results = [
                    r for r in batch_results
                    if (r.get("original_language") or "").lower() not in excluded_languages
                ]
            if only_hidden:
                batch_results = [r for r in batch_results if r["id"] in hidden_ids]
            elif hidden_ids:
                batch_results = [r for r in batch_results if r["id"] not in hidden_ids]
            if batch_results:
                enriched = await _build_enriched(batch_results)
                for item in enriched:
                    item["dropped"] = item.get("tmdb_id") in dropped_ids
                matched.extend(_apply_local_filters(enriched, collection, watch, arr, year, in_list, my_rating, dropped))
            scan_page = batch_end + 1
            if total_tmdb_pages is not None and scan_page > total_tmdb_pages:
                break

        page_items, total_pages = _paginate_matches(matched, page, PAGE_SIZE)
        return {
            "page": page,
            "total_pages": total_pages,
            "total_results": len(matched),
            "results": page_items,
        }
    except Exception as e:
        print(f"Error fetching TMDB list: {e}")
        return {"page": page, "total_pages": 1, "total_results": 0, "results": []}


from sqlalchemy import delete as sa_delete
from pydantic import BaseModel as PydanticModel


def _collected_at_utc(value: datetime) -> datetime:
    """Collection.added_at is naive UTC; a date without an offset is taken as UTC."""
    try:
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
    except OverflowError:
        raise ValueError("collected_at is out of range")
    if value.year == 1:  # .NET's empty date, not a real one
        raise ValueError("collected_at is out of range")
    return value


CollectedAt = Annotated[datetime, AfterValidator(_collected_at_utc)]


class CollectRequest(PydanticModel):
    # Any one of media_id / tmdb_id / tvdb_id identifies the item (a
    # TVDB-only episode has no tmdb_id - see core/identity.py). Creating a
    # row that doesn't exist yet still needs tmdb_id.
    tmdb_id: Optional[int] = None
    tvdb_id: Optional[int] = None
    media_id: Optional[int] = None
    media_type: MediaType
    # Episode context — required when collecting an episode that doesn't exist in the DB yet
    series_tmdb_id: Optional[int] = None
    season_number: Optional[int] = None
    episode_number: Optional[int] = None
    collected_at: Optional[CollectedAt] = None  # omitted or null = now; an item already collected keeps its date


class CollectSeasonRequest(PydanticModel):
    series_tmdb_id: int
    season_number: int
    episode_order: Optional[str] = None
    collected_at: Optional[CollectedAt] = None  # as on CollectRequest, for every episode added


def _enrich_movie_list(results: list[dict], library_ids: set[int]) -> list[dict]:
    return [
        {
            "id": None,
            "tmdb_id": r["id"],
            "type": MediaType.movie,
            "title": r.get("title"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
            "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
            "release_date": r.get("release_date"),
            "tmdb_rating": r.get("vote_average"),
            "in_library": r["id"] in library_ids,
            "adult": r.get("adult", False),
        }
        for r in results if r.get("id")
    ]


def _enrich_show_list(results: list[dict], library_ids: set[int]) -> list[dict]:
    return [
        {
            "id": None,
            "tmdb_id": r["id"],
            "type": MediaType.series,
            "title": r.get("name"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
            "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
            "release_date": r.get("first_air_date"),
            "tmdb_rating": r.get("vote_average"),
            "in_library": r["id"] in library_ids,
            "adult": r.get("adult", False),
        }
        for r in results if r.get("id")
    ]


async def _movie_library_ids(db: AsyncSession, user_id: int, tmdb_ids: list[int]) -> set[int]:
    q = await db.execute(
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Media.tmdb_id.in_(tmdb_ids), Media.media_type == MediaType.movie)
        .distinct()
    )
    return {row[0] for row in q.all()}


async def _show_library_ids(db: AsyncSession, user_id: int, tmdb_ids: list[int]) -> set[int]:
    q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, ShowModel.tmdb_id.in_(tmdb_ids))
        .distinct()
    )
    return {row[0] for row in q.all()}


async def _dropped_tmdb_ids(db: AsyncSession, user_id: int) -> tuple[set[int], set[int]]:
    """Dropped movie/show tmdb_ids for a user, so any recommendation surface
    can exclude them (#117) - dropped_movies/dropped_shows store local ids,
    so this resolves them to the tmdb_id space recommendation results live in."""
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = settings_q.scalar_one_or_none()
    if not settings:
        return set(), set()

    movie_ids: set[int] = set()
    if settings.dropped_movies:
        q = await db.execute(select(Media.tmdb_id).where(Media.id.in_(settings.dropped_movies), Media.tmdb_id.isnot(None)))
        movie_ids = {row[0] for row in q.all()}

    show_ids: set[int] = set()
    if settings.dropped_shows:
        q = await db.execute(select(ShowModel.tmdb_id).where(ShowModel.id.in_(settings.dropped_shows), ShowModel.tmdb_id.isnot(None)))
        show_ids = {row[0] for row in q.all()}

    return movie_ids, show_ids


from sqlalchemy.orm.attributes import flag_modified


def _explore_hidden_field(media_type: MediaType) -> str:
    if media_type == MediaType.movie:
        return "explore_hidden_movies"
    if media_type == MediaType.series:
        return "explore_hidden_shows"
    raise HTTPException(status_code=400, detail="Only movies and shows can be hidden from Explore")


async def _explore_hidden_tmdb_ids(db: AsyncSession, user_id: int, media_type: MediaType) -> set[int]:
    """TMDB ids the user hid from Explore (#187) for one media type."""
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = settings_q.scalar_one_or_none()
    if not settings or media_type not in (MediaType.movie, MediaType.series):
        return set()
    return set(getattr(settings, _explore_hidden_field(media_type)) or [])


class ExploreHideRequest(PydanticModel):
    tmdb_id: int
    media_type: MediaType


@router.post("/explore/hide")
async def hide_from_explore(
    body: ExploreHideRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Hide one title from Explore (#187). Only Explore leaves it out - the
    collection, history, lists and detail pages are unaffected."""
    field = _explore_hidden_field(body.media_type)
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        raise HTTPException(status_code=404, detail="Settings not found")
    hidden = list(getattr(settings, field) or [])
    if body.tmdb_id not in hidden:
        hidden.append(body.tmdb_id)
        setattr(settings, field, hidden)
        flag_modified(settings, field)
        await db.commit()
    return {"status": "ok"}


@router.delete("/explore/hide")
async def unhide_from_explore(
    tmdb_id: int = Query(...),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    field = _explore_hidden_field(media_type)
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if settings:
        hidden = list(getattr(settings, field) or [])
        if tmdb_id in hidden:
            hidden.remove(tmdb_id)
            setattr(settings, field, hidden)
            flag_modified(settings, field)
            await db.commit()
    return {"status": "ok"}


@router.get("/now-playing")
async def now_playing(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_now_playing(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _movie_library_ids(db, effective_user_id, ids)
        items = _enrich_movie_list(results, lib)
        await enrich_with_state(db, effective_user_id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/trending/trailers")
async def trending_trailers(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_trending_movies(time_window="week", api_key=tmdb_key)
        movies = data.get("results", [])[:16]

        async def fetch_trailer(movie: dict) -> dict | None:
            try:
                vdata = await tmdb.get_movie_videos(movie["id"], api_key=tmdb_key)
                videos = vdata.get("results", [])
                trailer = next(
                    (v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("official")),
                    next((v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer"), None),
                )
                if not trailer:
                    return None
                return {
                    "tmdb_id": movie["id"],
                    "title": movie.get("title") or movie.get("name"),
                    "poster_path": tmdb.poster_url(movie.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(movie.get("backdrop_path"), size="w780"),
                    "release_date": movie.get("release_date"),
                    "trailer_key": trailer["key"],
                    "trailer_name": trailer.get("name", ""),
                }
            except Exception:
                return None

        results_raw = await asyncio.gather(*[fetch_trailer(m) for m in movies])
        results = [r for r in results_raw if r is not None]
        return {"results": results}
    except Exception:
        return {"results": []}


@router.get("/upcoming")
async def upcoming_movies(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_upcoming_movies(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _movie_library_ids(db, effective_user_id, ids)
        items = _enrich_movie_list(results, lib)
        await enrich_with_state(db, effective_user_id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/on-air-this-week")
async def on_air_this_week(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_on_air_this_week(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _show_library_ids(db, effective_user_id, ids)
        items = _enrich_show_list(results, lib)
        await enrich_with_state(db, effective_user_id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/hidden-gems")
async def hidden_gems(
    type: MediaType = Query(MediaType.movie),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    import random
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        page = random.randint(1, 5)
        if type == MediaType.movie:
            data = await tmdb.discover_movies(
                page=page, sort_by="vote_average.desc",
                min_rating=7.5, vote_count_min=150, vote_count_max=3000,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _movie_library_ids(db, effective_user_id, ids)
            items = _enrich_movie_list(results, lib)
            await enrich_with_state(db, effective_user_id, items)
            return {"results": items}
        else:
            data = await tmdb.discover_shows(
                page=page, sort_by="vote_average.desc",
                min_rating=7.5, vote_count_min=150, vote_count_max=3000,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _show_library_ids(db, effective_user_id, ids)
            items = _enrich_show_list(results, lib)
            await enrich_with_state(db, effective_user_id, items)
            return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/top-rated-movies")
async def top_rated_movies(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_top_rated_movies(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _movie_library_ids(db, effective_user_id, ids)
        items = _enrich_movie_list(results, lib)
        await enrich_with_state(db, effective_user_id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/top-rated-shows")
async def top_rated_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_top_rated_shows(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _show_library_ids(db, effective_user_id, ids)
        items = _enrich_show_list(results, lib)
        await enrich_with_state(db, effective_user_id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


# TMDB watch provider IDs for reference:
# Netflix=8, Amazon Prime=9, Apple TV+=350, Disney+=337, Max=1899, Hulu=15
@router.get("/for-you")
async def for_you(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    import random
    from models.profile import UserProfileData

    cached = _FOR_YOU_CACHE.get(current_user.id)
    if cached and (_time.monotonic() - cached[0]) < _FOR_YOU_TTL:
        return cached[1]

    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    profile_q = await db.execute(
        select(UserProfileData).where(UserProfileData.user_id == current_user.id)
    )
    profile = profile_q.scalar_one_or_none()

    if not profile:
        return {"results": []}

    movie_genres = profile.movie_genres or []
    show_genres = profile.show_genres or []
    disliked_genres: set[str] = set(profile.disliked_genres or [])
    language: str | None = getattr(profile, "content_language", None)

    if not movie_genres and not show_genres:
        return {"results": []}

    selected_movie_genres = random.sample(movie_genres, min(2, len(movie_genres)))
    selected_show_genres = random.sample(show_genres, min(2, len(show_genres)))

    movie_coros = []
    show_coros = []

    for genre_name in selected_movie_genres:
        genre_id = MOVIE_GENRE_IDS.get(genre_name)
        if genre_id:
            movie_coros.append(tmdb.discover_movies(
                genre_id=genre_id,
                sort_by="popularity.desc",
                with_original_language=language,
                api_key=tmdb_key,
            ))

    for genre_name in selected_show_genres:
        genre_id = TV_GENRE_IDS.get(genre_name)
        if genre_id:
            show_coros.append(tmdb.discover_shows(
                genre_id=genre_id,
                sort_by="popularity.desc",
                with_original_language=language,
                api_key=tmdb_key,
            ))

    if not movie_coros and not show_coros:
        return {"results": []}

    all_results = await asyncio.gather(*(movie_coros + show_coros), return_exceptions=True)

    num_movie_coros = len(movie_coros)
    movie_raw: list[dict] = []
    show_raw: list[dict] = []

    for i, res in enumerate(all_results):
        if isinstance(res, Exception):
            continue
        raw = res.get("results", [])[:8]
        if i < num_movie_coros:
            movie_raw.extend(raw)
        else:
            show_raw.extend(raw)

    movie_liked_set = set(movie_genres)
    show_liked_set = set(show_genres)

    seen: set[int] = set()
    unique_movies: list[dict] = []
    for r in _filter_disliked(movie_raw, disliked_genres, movie_liked_set, MOVIE_GENRE_NAMES):
        rid = r.get("id")
        if rid and rid not in seen:
            seen.add(rid)
            unique_movies.append(r)

    seen2: set[int] = set()
    unique_shows: list[dict] = []
    for r in _filter_disliked(show_raw, disliked_genres, show_liked_set, TV_GENRE_NAMES):
        rid = r.get("id")
        if rid and rid not in seen2:
            seen2.add(rid)
            unique_shows.append(r)

    movie_ids = [r["id"] for r in unique_movies]
    show_ids = [r["id"] for r in unique_shows]

    movie_lib = await _movie_library_ids(db, current_user.id, movie_ids) if movie_ids else set()
    show_lib = await _show_library_ids(db, current_user.id, show_ids) if show_ids else set()

    movie_items = _enrich_movie_list(unique_movies, movie_lib)
    show_items = _enrich_show_list(unique_shows, show_lib)

    combined = movie_items + show_items
    random.shuffle(combined)

    await enrich_with_state(db, current_user.id, combined)
    # Dropped items must never come back as a recommendation (#117).
    dropped_movie_ids, dropped_show_ids = await _dropped_tmdb_ids(db, current_user.id)
    unwatched = [
        item for item in combined
        if not item.get("watched")
        and item.get("tmdb_id") not in (dropped_movie_ids if item.get("type") == MediaType.movie else dropped_show_ids)
    ]
    result = {"results": unwatched[:20]}
    _FOR_YOU_CACHE[current_user.id] = (_time.monotonic(), result)
    return result


@router.get("/streaming")
async def streaming(
    provider_id: int,
    type: MediaType = Query(MediaType.movie),
    watch_region: str = Query("US"),
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        if type == MediaType.movie:
            data = await tmdb.discover_movies(
                watch_provider_id=provider_id,
                watch_region=watch_region,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _movie_library_ids(db, effective_user_id, ids)
            items = _enrich_movie_list(results, lib)
        else:
            data = await tmdb.discover_shows(
                watch_provider_id=provider_id,
                watch_region=watch_region,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _show_library_ids(db, effective_user_id, ids)
            items = _enrich_show_list(results, lib)
        await enrich_with_state(db, effective_user_id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/new-episodes")
async def new_episodes(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_on_air_this_week(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _show_library_ids(db, current_user.id, ids)
        items = _enrich_show_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        # Only return shows the user has in their library
        library_items = [i for i in items if i.get("in_library")]
        return {"results": library_items}
    except Exception:
        return {"results": []}



async def recommended(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    import random
    from models.profile import UserProfileData
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    profile_q = await db.execute(select(UserProfileData).where(UserProfileData.user_id == current_user.id))
    _rec_profile = profile_q.scalar_one_or_none()
    _rec_disliked: set[str] = set(_rec_profile.disliked_genres or []) if _rec_profile else set()
    _rec_movie_liked: set[str] = set(_rec_profile.movie_genres or []) if _rec_profile else set()
    _rec_show_liked: set[str] = set(_rec_profile.show_genres or []) if _rec_profile else set()

    # Bulk-load all collected IDs for filtering later
    all_movie_ids_q = await db.execute(
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id, Media.media_type == MediaType.movie)
        .distinct()
    )
    all_collected_movie_ids: set[int] = {row[0] for row in all_movie_ids_q.all()}

    all_show_ids_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id)
        .distinct()
    )
    all_collected_show_ids: set[int] = {row[0] for row in all_show_ids_q.all()}

    if not all_collected_movie_ids and not all_collected_show_ids:
        return {"results": []}

    # Dropped items must never come back as a recommendation (#117) - kept as
    # their own set rather than folded into all_collected_*_ids, which is
    # also used below to pick seed items and would wrongly exclude every
    # collected (non-dropped) item as a seed if merged.
    dropped_movie_tmdb_ids, dropped_show_tmdb_ids = await _dropped_tmdb_ids(db, current_user.id)

    # Sample seed items from most recently added
    recent_movies_q = await db.execute(
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id, Media.media_type == MediaType.movie)
        .order_by(Collection.added_at.desc())
        .limit(10)
    )
    recent_movie_ids = [row[0] for row in recent_movies_q.all() if row[0] not in dropped_movie_tmdb_ids]

    recent_shows_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id)
        .order_by(Collection.added_at.desc())
        .distinct()
        .limit(5)
    )
    recent_show_ids = [row[0] for row in recent_shows_q.all() if row[0] not in dropped_show_tmdb_ids]

    seed_movies = random.sample(recent_movie_ids, min(3, len(recent_movie_ids)))
    seed_shows = random.sample(recent_show_ids, min(2, len(recent_show_ids)))

    semaphore = asyncio.Semaphore(10)

    async def fetch_recs(tmdb_id: int, is_show: bool) -> list[dict]:
        async with semaphore:
            try:
                if is_show:
                    data = await tmdb.get_show_recommendations(tmdb_id, api_key=tmdb_key)
                else:
                    data = await tmdb.get_movie_recommendations(tmdb_id, api_key=tmdb_key)
                return data.get("results", [])
            except Exception:
                return []

    all_results = await asyncio.gather(
        *[fetch_recs(mid, False) for mid in seed_movies],
        *[fetch_recs(sid, True) for sid in seed_shows],
    )

    seen: set[int] = set()
    enriched: list[dict] = []
    n_movies = len(seed_movies)

    for i, batch in enumerate(all_results):
        is_show = i >= n_movies
        name_map = TV_GENRE_NAMES if is_show else MOVIE_GENRE_NAMES
        liked_set = _rec_show_liked if is_show else _rec_movie_liked
        filtered_batch = _filter_disliked(batch, _rec_disliked, liked_set, name_map)
        for item in filtered_batch:
            tmdb_id = item.get("id")
            if not tmdb_id or tmdb_id in seen:
                continue
            seen.add(tmdb_id)
            if is_show and (tmdb_id in all_collected_show_ids or tmdb_id in dropped_show_tmdb_ids):
                continue
            if not is_show and (tmdb_id in all_collected_movie_ids or tmdb_id in dropped_movie_tmdb_ids):
                continue
            if is_show:
                enriched.append({
                    "id": None,
                    "tmdb_id": tmdb_id,
                    "type": MediaType.series,
                    "title": item.get("name"),
                    "poster_path": tmdb.poster_url(item.get("poster_path")),
                    "release_date": item.get("first_air_date"),
                    "tmdb_rating": item.get("vote_average"),
                    "in_library": False,
                    "adult": item.get("adult", False),
                })
            else:
                enriched.append({
                    "id": None,
                    "tmdb_id": tmdb_id,
                    "type": MediaType.movie,
                    "title": item.get("title"),
                    "poster_path": tmdb.poster_url(item.get("poster_path")),
                    "release_date": item.get("release_date"),
                    "tmdb_rating": item.get("vote_average"),
                    "in_library": False,
                    "adult": item.get("adult", False),
                })

    random.shuffle(enriched)
    final = enriched[:20]
    await enrich_with_state(db, current_user.id, final)
    return {"results": final}


@router.post("/collect")
async def manually_collect(
    body: CollectRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Manually add a movie to the user's collection."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not (body.tmdb_id or body.tvdb_id or body.media_id):
        raise HTTPException(status_code=400, detail="One of tmdb_id, tvdb_id or media_id is required")

    # Find or create media record
    media = await find_media(
        db, body.media_type, media_id=body.media_id, tmdb_id=body.tmdb_id, tvdb_id=body.tvdb_id,
    )
    if not media and not body.tmdb_id:
        raise HTTPException(status_code=404, detail="Media not found")

    # If the episode row exists but is missing its show_id, link it now so season/show
    # collection percentages and season-page "collected" indicators stay consistent.
    if media and body.media_type == MediaType.episode and not media.show_id and body.series_tmdb_id:
        from models.show import Show as ShowModel
        show_link_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == body.series_tmdb_id))
        show_link = show_link_q.scalar_one_or_none()
        if show_link:
            media.show_id = show_link.id

    if not media:
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="Media not found and no TMDB key configured")
        try:
            from core.enrichment import enrich_media, create_media_safely, enrich_media_safely
            if body.media_type == MediaType.movie:
                data = await tmdb.get_movie(body.tmdb_id, api_key=tmdb_key)
                title = data.get("title", "")
                media, _created = await create_media_safely(db, body.tmdb_id, body.media_type, title=title)
                await enrich_media(media, api_key=tmdb_key)
            elif body.media_type == MediaType.episode:
                if not body.series_tmdb_id or body.season_number is None or body.episode_number is None:
                    raise HTTPException(
                        status_code=400,
                        detail="series_tmdb_id, season_number, and episode_number are required to collect a new episode",
                    )
                
                # Link to parent show
                from models.show import Show as ShowModel
                show_q = await db.execute(
                    select(ShowModel).where(ShowModel.tmdb_id == body.series_tmdb_id)
                )
                show = show_q.scalar_one_or_none()
                if not show:
                    # If show doesn't exist locally, create it first so the episode has a show_id
                    show_data = await tmdb.get_show(body.series_tmdb_id, api_key=tmdb_key)
                    show = ShowModel(
                        tmdb_id=body.series_tmdb_id,
                        title=show_data.get("name", ""),
                        poster_path=tmdb.poster_url(show_data.get("poster_path")),
                        backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
                        tmdb_rating=show_data.get("vote_average"),
                        status=show_data.get("status"),
                        first_air_date=show_data.get("first_air_date"),
                        last_air_date=show_data.get("last_air_date"),
                        tmdb_data={
                            "genres": [g["name"] for g in show_data.get("genres", [])],
                            "seasons": [
                                {
                                    "season_number": s["season_number"],
                                    "poster_path": tmdb.poster_url(s.get("poster_path")),
                                    "episode_count": s["episode_count"],
                                    "name": s["name"],
                                }
                                for s in show_data.get("seasons", [])
                            ],
                            "networks": [
                                {
                                    "id": n.get("id"),
                                    "name": n.get("name"),
                                    "logo_path": n.get("logo_path"),
                                    "origin_country": n.get("origin_country"),
                                }
                                for n in show_data.get("networks", [])
                            ],
                        }
                    )
                    db.add(show)
                    await db.flush()

                ep_data = await tmdb.get_episode(
                    body.series_tmdb_id, body.season_number, body.episode_number, api_key=tmdb_key
                )
                media, _created = await create_media_safely(
                    db,
                    body.tmdb_id,
                    MediaType.episode,
                    title=ep_data.get("name", ""),
                    season_number=body.season_number,
                    episode_number=body.episode_number,
                    show_id=show.id,
                )
                media = await enrich_media_safely(db, media, api_key=tmdb_key, series_tmdb_id=body.series_tmdb_id)
            else:
                raise HTTPException(status_code=400, detail=f"Manual collection not supported for type: {body.media_type}")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"TMDB lookup failed: {e}")

    # Check for existing collection entry
    existing_q = await db.execute(
        select(Collection).where(
            Collection.user_id == current_user.id,
            Collection.media_id == media.id,
        )
    )
    if existing_q.scalars().first():
        return {"status": "ok", "message": "Already in collection"}

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    coll_stmt = pg_insert(Collection).values(
        user_id=current_user.id, media_id=media.id, added_at=body.collected_at or func.now(),
    )
    coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
    result = await db.execute(coll_stmt)
    await db.flush()
    coll_q = await db.execute(
        select(Collection).where(Collection.user_id == current_user.id, Collection.media_id == media.id)
    )
    coll = coll_q.scalar_one()
    db.add(CollectionFile(
        collection_id=coll.id,
        source=CollectionSource.manual,
        source_id=str(body.tmdb_id),
    ))
    await db.commit()
    await _push_collection_change(db, current_user.id, {media.id}, added=True)
    return {"status": "ok", "message": "Added to collection"}


async def _push_collection_change(
    db: AsyncSession,
    user_id: int,
    media_ids: set[int],
    *,
    added: bool,
) -> None:
    """Fan out a local collection mutation to enabled push targets."""
    if not media_ids:
        return
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = settings_result.scalar_one_or_none()
    from routers.sync import _fan_out_changes_to_other_connections

    await _fan_out_changes_to_other_connections(
        db,
        user_id,
        None,
        set(),
        {},
        settings=settings,
        new_collected_ids=media_ids if added else set(),
        removed_collected_ids=set() if added else media_ids,
    )


@router.delete("/collect/all")
async def clear_collection(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    media_ids_q = await db.execute(
        select(Collection.media_id).where(Collection.user_id == current_user.id)
    )
    media_ids = {row[0] for row in media_ids_q.all()}

    await db.execute(delete(Collection).where(Collection.user_id == current_user.id))
    await db.commit()

    # Pushing removals to every target can take minutes on a large collection,
    # long enough for the proxy to drop the request, so do it off the request.
    user_id = current_user.id

    async def _push_in_background() -> None:
        try:
            async with AsyncSessionLocal() as push_db:
                await _push_collection_change(push_db, user_id, media_ids, added=False)
        except Exception:
            logger.exception("Pushing cleared collection for user %s failed", user_id)

    if media_ids:
        asyncio.create_task(_push_in_background())
    return {"status": "ok"}


@router.delete("/collect")
async def manually_uncollect(
    tmdb_id: int | None = Query(None),
    tvdb_id: int | None = Query(None),
    media_id: int | None = Query(None, alias="id"),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove a manually-added item from the user's collection."""
    if not (tmdb_id or tvdb_id or media_id):
        raise HTTPException(status_code=400, detail="One of tmdb_id, tvdb_id or id is required")

    media = await find_media(db, media_type, media_id=media_id, tmdb_id=tmdb_id, tvdb_id=tvdb_id)
    if not media:
        return {"status": "ok"}

    await db.execute(
        sa_delete(Collection).where(
            Collection.user_id == current_user.id,
            Collection.media_id == media.id,
        )
    )
    await db.commit()

    await _push_collection_change(db, current_user.id, {media.id}, added=False)
    return {"status": "ok", "message": "Removed from collection"}


async def _resolve_season_episodes(
    db: AsyncSession, show: "ShowModel", series_tmdb_id: int, season_number: int, tmdb_key: str | None
) -> list:
    """Return all Media rows for a season, creating or adopting rows as needed.

    Always uses TMDB as the authoritative episode list so that:
    - shows with no Media rows yet get them created
    - orphaned episodes (show_id=NULL) get adopted
    - already-linked episodes are returned as-is
    """
    if not check_tmdb_key(tmdb_key):
        q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == season_number,
            )
        )
        return q.scalars().all()

    try:
        season_data = await tmdb.get_season(series_tmdb_id, season_number, api_key=tmdb_key)
    except Exception:
        q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == season_number,
            )
        )
        return q.scalars().all()

    tmdb_episodes = season_data.get("episodes", [])
    if not tmdb_episodes:
        return []

    tmdb_ids = [ep["id"] for ep in tmdb_episodes if ep.get("id")]
    existing_q = await db.execute(
        select(Media).where(
            Media.tmdb_id.in_(tmdb_ids),
            Media.media_type == MediaType.episode,
        )
    )
    existing_by_tmdb: dict[int, Media] = {m.tmdb_id: m for m in existing_q.scalars().all()}

    result: list[Media] = []
    for ep in tmdb_episodes:
        tid = ep.get("id")
        if not tid:
            continue
        media = existing_by_tmdb.get(tid)
        if media:
            if not media.show_id:
                media.show_id = show.id
        else:
            from core.enrichment import create_media_safely
            media, _created = await create_media_safely(
                db,
                tid,
                MediaType.episode,
                title=ep.get("name", ""),
                season_number=season_number,
                episode_number=ep.get("episode_number"),
                show_id=show.id,
                overview=ep.get("overview"),
                release_date=ep.get("air_date"),
                tmdb_rating=ep.get("vote_average"),
                poster_path=tmdb.poster_url(ep.get("still_path"), size="w500"),
            )
        result.append(media)

    await db.flush()
    return result


async def _resolve_season_episodes_from_tvdb(
    db: AsyncSession, show: "ShowModel", tvdb_id: int, season_number: int, tvdb_key: str,
    language: str | None = None,
) -> list:
    """TVDB equivalent of _resolve_season_episodes, for a season TMDB doesn't
    have at all (see #101). Enriches new rows via enrich_episode_from_tvdb,
    which stores the TVDB episode id as a disguised tmdb_id — see
    core/enrichment.py for why that's safe."""
    import core.tvdb as tvdb_client
    from core.enrichment import enrich_episode_from_tvdb

    try:
        raw_eps = await tvdb_client.get_series_episodes(tvdb_id, season_number, tvdb_key, language=language)
    except Exception:
        q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == season_number,
            )
        )
        return q.scalars().all()

    tvdb_eps = [tvdb_client.format_episode(e) for e in raw_eps]
    if not tvdb_eps:
        return []

    existing_q = await db.execute(
        select(Media).where(
            Media.show_id == show.id,
            Media.media_type == MediaType.episode,
            Media.season_number == season_number,
        )
    )
    existing_by_episode = {m.episode_number: m for m in existing_q.scalars().all()}

    result: list[Media] = []
    for ep in tvdb_eps:
        ep_num = ep.get("episode_number")
        if ep_num is None:
            continue
        media = existing_by_episode.get(ep_num)
        if not media:
            media = Media(
                media_type=MediaType.episode,
                season_number=season_number,
                episode_number=ep_num,
                show_id=show.id,
            )
            # tmdb_id isn't known until enrich_episode_from_tvdb resolves it, so
            # this can't go through create_media_safely up front - flushed
            # explicitly here instead, inside a savepoint, so a conflict with a
            # concurrently-created row for this exact episode is caught right
            # here instead of failing the whole batch's flush at the end.
            await enrich_episode_from_tvdb(media, ep)
            try:
                async with db.begin_nested():
                    db.add(media)
                    await db.flush()
            except IntegrityError:
                existing_result = await db.execute(
                    select(Media)
                    .where(Media.tmdb_id == media.tmdb_id, Media.media_type == MediaType.episode)
                    .order_by(Media.id)
                )
                existing = existing_result.scalars().first()
                if not existing:
                    raise
                media = existing
        result.append(media)

    await db.flush()
    return result


async def _collect_episodes(
    db: AsyncSession, user_id: int, episodes: list, collected_at: datetime | None = None,
) -> int:
    """Insert Collection + CollectionFile(manual) for each episode, skipping existing ones."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    added = 0
    for ep in episodes:
        coll_stmt = pg_insert(Collection).values(
            user_id=user_id, media_id=ep.id, added_at=collected_at or func.now(),
        )
        coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
        await db.execute(coll_stmt)
        await db.flush()
        coll_q = await db.execute(
            select(Collection).where(Collection.user_id == user_id, Collection.media_id == ep.id)
        )
        coll = coll_q.scalar_one_or_none()
        if not coll:
            continue
        existing_file_q = await db.execute(
            select(CollectionFile).where(
                CollectionFile.collection_id == coll.id,
                CollectionFile.source == CollectionSource.manual,
            )
        )
        if not existing_file_q.scalars().first():
            db.add(CollectionFile(
                collection_id=coll.id,
                source=CollectionSource.manual,
                source_id=str(ep.tmdb_id or ep.id),
            ))
            added += 1
    return added


@router.post("/collect-season")
async def collect_season(
    body: CollectSeasonRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Manually add all episodes in a season to the user's collection."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    tmdb_key = await get_user_tmdb_key(db, current_user.id)

    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == body.series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="Show not found and no TMDB key configured")
        show_data = await tmdb.get_show(body.series_tmdb_id, api_key=tmdb_key)
        show = ShowModel(
            tmdb_id=body.series_tmdb_id,
            title=show_data.get("name", ""),
            poster_path=tmdb.poster_url(show_data.get("poster_path")),
            backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
            tmdb_rating=show_data.get("vote_average"),
            status=show_data.get("status"),
            first_air_date=show_data.get("first_air_date"),
            last_air_date=show_data.get("last_air_date"),
            tmdb_data={
                "genres": [g["name"] for g in show_data.get("genres", [])],
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "poster_path": tmdb.poster_url(s.get("poster_path")),
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    }
                    for s in show_data.get("seasons", [])
                ],
                "networks": [
                    {
                        "id": n.get("id"),
                        "name": n.get("name"),
                        "logo_path": n.get("logo_path"),
                        "origin_country": n.get("origin_country"),
                    }
                    for n in show_data.get("networks", [])
                ],
            },
        )
        db.add(show)
        await db.flush()

    _collect_order = normalize_order_key(body.episode_order)
    if not is_aired_order(_collect_order):
        target_positions = await canonical_pairs_for_display_season(
            db, body.series_tmdb_id, _collect_order, body.season_number
        )
        if not target_positions:
            # tvdb:official can still resolve straight from TVDB when the
            # mapping hasn't been computed and TMDB lacks the season (#101);
            # every other order must be built on the show page first.
            season_on_tmdb = any(
                s.get("season_number") == body.season_number
                for s in (show.tmdb_data or {}).get("seasons", [])
            )
            if _collect_order != "tvdb:official" or season_on_tmdb or not show.tvdb_id:
                raise HTTPException(status_code=400, detail="This episode order is not available for this show")
            from routers.shows import get_user_tvdb_key
            import core.tvdb as tvdb_client

            tvdb_key = await get_user_tvdb_key(db, current_user.id)
            if not tvdb_key:
                raise HTTPException(status_code=400, detail="TVDB API key not configured")
            tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))
            episodes = await _resolve_season_episodes_from_tvdb(
                db, show, show.tvdb_id, body.season_number, tvdb_key, language=tvdb_lang
            )
        else:
            episodes = []
            for canonical_season in sorted({season for season, _ in target_positions}):
                resolved = await _resolve_season_episodes(
                    db,
                    show,
                    body.series_tmdb_id,
                    canonical_season,
                    tmdb_key,
                )
                episodes.extend(
                    episode
                    for episode in resolved
                    if (episode.season_number, episode.episode_number) in target_positions
                )
    else:
        episodes = await _resolve_season_episodes(
            db,
            show,
            body.series_tmdb_id,
            body.season_number,
            tmdb_key,
        )
    if not episodes:
        return {"status": "ok", "count": 0}

    added = await _collect_episodes(db, current_user.id, episodes, body.collected_at)
    await db.commit()
    await _push_collection_change(
        db,
        current_user.id,
        {episode.id for episode in episodes},
        added=True,
    )
    return {"status": "ok", "count": added}


@router.post("/collect-show")
async def collect_show(
    body: CollectRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Manually collect all aired seasons/episodes for a show."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=400, detail="TMDB key required to collect a show")

    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == body.tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        show_data = await tmdb.get_show(body.tmdb_id, api_key=tmdb_key)
        show = ShowModel(
            tmdb_id=body.tmdb_id,
            title=show_data.get("name", ""),
            poster_path=tmdb.poster_url(show_data.get("poster_path")),
            backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
            tmdb_rating=show_data.get("vote_average"),
            status=show_data.get("status"),
            first_air_date=show_data.get("first_air_date"),
            last_air_date=show_data.get("last_air_date"),
            tmdb_data={
                "genres": [g["name"] for g in show_data.get("genres", [])],
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "poster_path": tmdb.poster_url(s.get("poster_path")),
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    }
                    for s in show_data.get("seasons", [])
                ],
                "networks": [
                    {
                        "id": n.get("id"),
                        "name": n.get("name"),
                        "logo_path": n.get("logo_path"),
                        "origin_country": n.get("origin_country"),
                    }
                    for n in show_data.get("networks", [])
                ],
            },
        )
        db.add(show)
        await db.flush()

    season_numbers = [
        s["season_number"]
        for s in (show.tmdb_data or {}).get("seasons", [])
        if s.get("season_number", 0) != 0
    ]

    total_added = 0
    collected_media_ids: set[int] = set()
    for sn in season_numbers:
        episodes = await _resolve_season_episodes(db, show, body.tmdb_id, sn, tmdb_key)
        total_added += await _collect_episodes(db, current_user.id, episodes, body.collected_at)
        collected_media_ids.update(episode.id for episode in episodes)

    # Seasons TVDB has but TMDB doesn't (see #101) — only reachable once this
    # show is linked to a TVDB id (set once the user visits its TVDB page).
    if show.tvdb_id:
        from routers.shows import get_user_tvdb_key
        import core.tvdb as tvdb_client

        tvdb_key = await get_user_tvdb_key(db, current_user.id)
        if tvdb_key:
            tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))
            tmdb_season_numbers = set(season_numbers)
            try:
                tvdb_show_data = tvdb_client.format_series(await tvdb_client.get_series(show.tvdb_id, tvdb_key), language=tvdb_lang)
            except Exception:
                tvdb_show_data = None

            if tvdb_show_data:
                tvdb_only_seasons = [
                    s["season_number"] for s in tvdb_show_data.get("seasons", [])
                    if s.get("season_number") and s["season_number"] > 0 and s["season_number"] not in tmdb_season_numbers
                ]
                for sn in tvdb_only_seasons:
                    episodes = await _resolve_season_episodes_from_tvdb(db, show, show.tvdb_id, sn, tvdb_key, language=tvdb_lang)
                    total_added += await _collect_episodes(db, current_user.id, episodes, body.collected_at)
                    collected_media_ids.update(episode.id for episode in episodes)

    await db.commit()
    await _push_collection_change(db, current_user.id, collected_media_ids, added=True)
    return {"status": "ok", "count": total_added}


@router.delete("/collect-show")
async def uncollect_show(
    tmdb_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove all collection entries for every episode in a show."""
    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        return {"status": "ok"}

    episode_ids_q = await db.execute(
        select(Media.id).where(
            Media.show_id == show.id,
            Media.media_type == MediaType.episode,
        )
    )
    episode_ids = [r[0] for r in episode_ids_q.all()]
    if episode_ids:
        await db.execute(
            sa_delete(Collection).where(
                Collection.user_id == current_user.id,
                Collection.media_id.in_(episode_ids),
            )
        )
        await db.commit()
        await _push_collection_change(db, current_user.id, set(episode_ids), added=False)
    return {"status": "ok"}


@router.delete("/collect-season")
async def uncollect_season(
    series_tmdb_id: int = Query(...),
    season_number: int = Query(...),
    episode_order: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Remove all collection entries for all episodes in a season."""
    from models.show import Show as ShowModel

    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        return {"status": "ok"}

    media_filters = [
        Media.show_id == show.id,
        Media.media_type == MediaType.episode,
    ]
    _uncollect_order = normalize_order_key(episode_order)
    if not is_aired_order(_uncollect_order):
        pairs = await canonical_pairs_for_display_season(
            db, series_tmdb_id, _uncollect_order, season_number
        )
        if not pairs:
            # No positions. tvdb:official with a TVDB-only season means the
            # episodes were tracked under raw TVDB numbers (#101) - match those.
            season_on_tmdb = any(
                s.get("season_number") == season_number
                for s in (show.tmdb_data or {}).get("seasons", [])
            )
            if season_on_tmdb or _uncollect_order != "tvdb:official":
                return {"status": "ok"}
            media_filters.append(Media.season_number == season_number)
        else:
            media_filters.append(or_(*[
                and_(Media.season_number == cs, Media.episode_number == ce)
                for cs, ce in pairs
            ]))
    else:
        media_filters.append(Media.season_number == season_number)
    episodes_q = await db.execute(select(Media.id).where(*media_filters))
    episode_ids = [r[0] for r in episodes_q.all()]
    if not episode_ids:
        return {"status": "ok"}

    await db.execute(
        sa_delete(Collection).where(
            Collection.user_id == current_user.id,
            Collection.media_id.in_(episode_ids),
        )
    )
    await db.commit()

    await _push_collection_change(db, current_user.id, set(episode_ids), added=False)
    return {"status": "ok"}


@router.get("/request-status")
async def get_request_status(
    tmdb_id: int | None = Query(None),
    tvdb_id: int | None = Query(None),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Check whether a movie/series is already monitored in Radarr/Sonarr."""
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_q.scalar_one_or_none()
    gs = await _get_global_settings(db)

    monitored = False

    # A TheTVDB-only show has no TMDB id at all, so its own tvdb_id must be
    # passed as tvdb_id - never as tmdb_id, which would resolve to a
    # different show.
    if media_type == MediaType.movie and tmdb_id is None:
        raise HTTPException(status_code=422, detail="tmdb_id is required for movies")
    if media_type == MediaType.series and tmdb_id is None and tvdb_id is None:
        raise HTTPException(status_code=422, detail="tmdb_id or tvdb_id is required")

    try:
        if media_type == MediaType.movie:
            radarr_cfg = _effective_radarr(settings, gs)
            if not radarr_cfg:
                raise HTTPException(status_code=503, detail="Radarr not configured")
            url = radarr_cfg.radarr_url.rstrip("/")
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(
                    f"{url}/api/v3/movie/lookup",
                    params={"apiKey": radarr_cfg.radarr_token, "term": f"tmdb:{tmdb_id}"},
                )
                if res.status_code == 200:
                    for entry in res.json():
                        if entry.get("id"):
                            monitored = True
                            break

        elif media_type == MediaType.series:
            sonarr_cfg = _effective_sonarr(settings, gs)
            if not sonarr_cfg:
                raise HTTPException(status_code=503, detail="Sonarr not configured")
            if not tvdb_id:
                show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == tmdb_id))
                show_row = show_q.scalar_one_or_none()
                if show_row and show_row.tmdb_data:
                    tvdb_id = (show_row.tmdb_data.get("external_ids") or {}).get("tvdb_id")
            if not tvdb_id:
                from core import tmdb as tmdb_core
                tmdb_key = await get_user_tmdb_key(db, current_user.id)
                ext_ids = await tmdb_core.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
                tvdb_id = ext_ids.get("tvdb_id")
            if tvdb_id:
                url = sonarr_cfg.sonarr_url.rstrip("/")
                async with httpx.AsyncClient(timeout=5.0) as client:
                    res = await client.get(
                        f"{url}/api/v3/series/lookup",
                        params={"apiKey": sonarr_cfg.sonarr_token, "term": f"tvdb:{tvdb_id}"},
                    )
                    if res.status_code == 200:
                        for entry in res.json():
                            if entry.get("id"):
                                monitored = True
                                break

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Service unavailable")

    return {"monitored": monitored}


@router.get("/{type}/customize-options")
async def get_customize_options(
    type: MediaType,
    tmdb_id: int | None = None,
    tvdb_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Live root folders/quality profiles/tags for the customize-on-add
    popup, plus the connection's current defaults to pre-select. Admin-only,
    same as the popup itself - resolves the effective Radarr/Sonarr config
    server-side so the token never reaches the client."""
    settings_q = await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings = settings_q.scalar_one_or_none()
    gs = await _get_global_settings(db)

    if type == MediaType.movie:
        radarr_cfg = _effective_radarr(settings, gs)
        if not radarr_cfg:
            raise HTTPException(status_code=400, detail="Radarr not configured in settings")
        from core import radarr
        root_folders, quality_profiles, tags = await asyncio.gather(
            radarr.get_root_folders(radarr_cfg.radarr_url, radarr_cfg.radarr_token),
            radarr.get_quality_profiles(radarr_cfg.radarr_url, radarr_cfg.radarr_token),
            radarr.get_tags(radarr_cfg.radarr_url, radarr_cfg.radarr_token),
        )
        return {
            "root_folders": root_folders,
            "quality_profiles": quality_profiles,
            "tags": tags,
            "current": {
                "root_folder": radarr_cfg.radarr_root_folder,
                "quality_profile": radarr_cfg.radarr_quality_profile,
                "tags": radarr_cfg.radarr_tags or [],
            },
        }

    elif type == MediaType.series:
        sonarr_cfg = _effective_sonarr(settings, gs)
        if not sonarr_cfg:
            raise HTTPException(status_code=400, detail="Sonarr not configured in settings")
        from core import sonarr
        root_folders, quality_profiles, tags = await asyncio.gather(
            sonarr.get_root_folders(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token),
            sonarr.get_quality_profiles(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token),
            sonarr.get_tags(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token),
        )
        seasons: list = []
        try:
            if not tvdb_id and tmdb_id:
                from core import tmdb
                tmdb_key = await get_user_tmdb_key(db, current_user.id)
                ext_ids = await tmdb.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
                tvdb_id = ext_ids.get("tvdb_id")
            if tvdb_id:
                seasons = await sonarr.get_series_seasons(sonarr_cfg.sonarr_url, sonarr_cfg.sonarr_token, tvdb_id)
        except Exception:
            seasons = []
        return {
            "seasons": seasons,
            "root_folders": root_folders,
            "quality_profiles": quality_profiles,
            "tags": tags,
            "current": {
                "root_folder": sonarr_cfg.sonarr_root_folder,
                "quality_profile": sonarr_cfg.sonarr_quality_profile,
                "tags": sonarr_cfg.sonarr_tags or [],
                "season_folder": sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True,
            },
        }

    else:
        raise HTTPException(status_code=400, detail="Can only fetch options for movies or series")


class RequestOverrides(BaseModel):
    """Per-item root folder/quality profile/tags/season-folder override for
    an admin-initiated add - see radarr_customize_on_add/sonarr_customize_on_add.
    Only ever honored for admins (checked server-side below), regardless of
    what a client sends - the *_customize_on_add flags just control whether
    the frontend ever shows the picker that produces this body."""
    root_folder: str | None = None
    quality_profile: int | None = None
    tags: list[int] | None = None
    season_folder: bool | None = None
    seasons: list[int] | None = None


def _resolve_add_overrides(overrides: RequestOverrides | None, is_admin: bool) -> RequestOverrides | None:
    """Only an admin's own overrides are ever honored - a non-admin client
    sending this body just gets ignored, same as if it sent nothing. Pulled
    out as its own function so this rule is unit-testable without a full
    request/DB round-trip."""
    return overrides if (overrides and is_admin) else None


@router.post("/series/tvdb/{tvdb_id}/request")
async def request_series_by_tvdb(
    tvdb_id: int,
    overrides: RequestOverrides | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add a TheTVDB-only series (no TMDB counterpart) to Sonarr by its own
    TVDB id. The admin-approval queue is keyed by tmdb_id, so a request that
    would need approval can't be filed for these shows."""
    settings_q = await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings = settings_q.scalar_one_or_none()
    gs = await _get_global_settings(db)

    sonarr_cfg = _effective_sonarr(settings, gs)
    if not sonarr_cfg:
        raise HTTPException(status_code=400, detail="Sonarr not configured in settings")

    uses_global = gs and sonarr_cfg is gs and not current_user.is_admin
    if uses_global and gs.sonarr_require_approval:
        raise HTTPException(
            status_code=400,
            detail="Requests that need admin approval aren't supported for TheTVDB-only shows",
        )

    ov = _resolve_add_overrides(overrides, current_user.is_admin)

    from core import sonarr
    try:
        default_season_folder = sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True
        return await sonarr.add_series(
            url=sonarr_cfg.sonarr_url,
            token=sonarr_cfg.sonarr_token,
            tvdb_id=tvdb_id,
            root_folder=(ov.root_folder if ov and ov.root_folder is not None else sonarr_cfg.sonarr_root_folder),
            quality_profile_id=(ov.quality_profile if ov and ov.quality_profile is not None else sonarr_cfg.sonarr_quality_profile),
            tags=(ov.tags if ov and ov.tags is not None else sonarr_cfg.sonarr_tags),
            season_folder=(ov.season_folder if ov and ov.season_folder is not None else default_season_folder),
            seasons=(ov.seasons if ov else None),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Sonarr error: {e}")


@router.post("/{type}/{tmdb_id}/request")
async def request_media(
    type: MediaType,
    tmdb_id: int,
    overrides: RequestOverrides | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Request a movie (Radarr) or series (Sonarr)."""
    settings_q = await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings = settings_q.scalar_one_or_none()
    gs = await _get_global_settings(db)

    async def _upsert_request(media_type_str: str, title: str, poster_path: str | None) -> dict:
        """Create or update a pending media request, return 202 response."""
        existing_q = await db.execute(
            select(MediaRequest).where(
                MediaRequest.user_id == current_user.id,
                MediaRequest.tmdb_id == tmdb_id,
                MediaRequest.media_type == media_type_str,
            )
        )
        existing = existing_q.scalar_one_or_none()
        if existing:
            if existing.status == RequestStatus.approved:
                raise HTTPException(status_code=409, detail="Already approved and added")
            existing.status = RequestStatus.pending
            existing.updated_at = func.now()
        else:
            db.add(MediaRequest(
                user_id=current_user.id,
                tmdb_id=tmdb_id,
                media_type=media_type_str,
                title=title,
                poster_path=poster_path,
                status=RequestStatus.pending,
            ))
        await db.commit()
        return {"status": "pending_approval", "message": "Request submitted for admin approval"}

    if type == MediaType.movie:
        radarr_cfg = _effective_radarr(settings, gs)
        if not radarr_cfg:
            raise HTTPException(status_code=400, detail="Radarr not configured in settings")

        uses_global = gs and radarr_cfg is gs and not current_user.is_admin
        if uses_global and gs.radarr_require_approval:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            title, poster = "", None
            try:
                from core import tmdb as tmdb_core
                movie_data = await tmdb_core.get_movie(tmdb_id, api_key=tmdb_key)
                title = movie_data.get("title") or ""
                poster = tmdb_core.poster_url(movie_data.get("poster_path")) if movie_data.get("poster_path") else None
            except Exception: pass
            return await _upsert_request("movie", title, poster)

        ov = _resolve_add_overrides(overrides, current_user.is_admin)

        from core import radarr
        try:
            res = await radarr.add_movie(
                url=radarr_cfg.radarr_url,
                token=radarr_cfg.radarr_token,
                tmdb_id=tmdb_id,
                title="",
                root_folder=(ov.root_folder if ov and ov.root_folder is not None else radarr_cfg.radarr_root_folder),
                quality_profile_id=(ov.quality_profile if ov and ov.quality_profile is not None else radarr_cfg.radarr_quality_profile),
                tags=(ov.tags if ov and ov.tags is not None else radarr_cfg.radarr_tags),
            )
            return res
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Radarr error: {e}")

    elif type == MediaType.series:
        sonarr_cfg = _effective_sonarr(settings, gs)
        if not sonarr_cfg:
            raise HTTPException(status_code=400, detail="Sonarr not configured in settings")

        uses_global = gs and sonarr_cfg is gs and not current_user.is_admin
        if uses_global and gs.sonarr_require_approval:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            title, poster = "", None
            try:
                from core import tmdb as tmdb_core
                show_data = await tmdb_core.get_show(tmdb_id, api_key=tmdb_key)
                title = show_data.get("name") or ""
                poster = tmdb_core.poster_url(show_data.get("poster_path")) if show_data.get("poster_path") else None
            except Exception: pass
            return await _upsert_request("series", title, poster)

        ov = _resolve_add_overrides(overrides, current_user.is_admin)

        from core import sonarr, tmdb
        try:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            ext_ids = await tmdb.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
            tvdb_id = ext_ids.get("tvdb_id")

            if not tvdb_id:
                raise HTTPException(status_code=400, detail="Could not find TVDB ID for this show")

            default_season_folder = sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True
            res = await sonarr.add_series(
                url=sonarr_cfg.sonarr_url,
                token=sonarr_cfg.sonarr_token,
                tvdb_id=tvdb_id,
                root_folder=(ov.root_folder if ov and ov.root_folder is not None else sonarr_cfg.sonarr_root_folder),
                quality_profile_id=(ov.quality_profile if ov and ov.quality_profile is not None else sonarr_cfg.sonarr_quality_profile),
                tags=(ov.tags if ov and ov.tags is not None else sonarr_cfg.sonarr_tags),
                season_folder=(ov.season_folder if ov and ov.season_folder is not None else default_season_folder),
                seasons=(ov.seasons if ov else None),
            )
            return res
        except Exception as e:
            if isinstance(e, HTTPException): raise e
            raise HTTPException(status_code=500, detail=f"Sonarr error: {e}")

    else:
        raise HTTPException(status_code=400, detail="Can only request movies or series")


async def refresh_technical_data(db: AsyncSession, media_ids: list[int], user_id: int) -> None:
    """For every CollectionFile the user has for the given media IDs, fetch fresh
    technical data (resolution, codecs, languages) from Plex, Jellyfin, or Emby.
    Manual entries are upgraded to the real source by searching all connections."""
    import core.plex as plex_client
    import core.jellyfin as jellyfin_client
    import core.emby as emby_client
    import core.silo as silo_client
    from models.show import Show as ShowModel

    # Load all connections for this user, grouped by type
    conns_result = await db.execute(
        select(MediaServerConnection).where(MediaServerConnection.user_id == user_id)
    )
    all_conns = conns_result.scalars().all()
    conns_by_id: dict[int, MediaServerConnection] = {c.id: c for c in all_conns}
    plex_conns    = [c for c in all_conns if c.type == "plex"]
    jellyfin_conns = [c for c in all_conns if c.type == "jellyfin"]
    emby_conns    = [c for c in all_conns if c.type == "emby"]

    if not all_conns:
        return

    files_result = await db.execute(
        select(CollectionFile, Collection, Media)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .join(Media, Media.id == Collection.media_id)
        .where(
            Collection.user_id == user_id,
            Collection.media_id.in_(media_ids),
        )
    )
    rows = files_result.all()
    if not rows:
        return

    # Pre-load shows for any episode rows
    show_ids = {media.show_id for _, _, media in rows if media.show_id is not None}
    show_tmdb_map: dict[int, int] = {}
    if show_ids:
        shows_result = await db.execute(select(ShowModel).where(ShowModel.id.in_(show_ids)))
        for s in shows_result.scalars().all():
            show_tmdb_map[s.id] = s.tmdb_id

    for cf, coll, media in rows:
        quality: dict = {}
        new_source: Optional[CollectionSource] = None
        new_source_id: Optional[str] = None
        new_connection_id: Optional[int] = None

        # Resolve the connection for this file (non-manual sources have connection_id set)
        conn = conns_by_id.get(cf.connection_id) if cf.connection_id else None

        if cf.source == CollectionSource.plex and conn and cf.source_id:
            item = await plex_client.get_item(conn.url, conn.token, cf.source_id)
            if item:
                quality = plex_client.extract_quality(item.get("Media", []))

        elif cf.source in (CollectionSource.jellyfin, CollectionSource.emby) and conn and cf.source_id:
            client_mod = jellyfin_client if cf.source == CollectionSource.jellyfin else emby_client
            item = await client_mod.get_item(conn.url, conn.token, cf.source_id, user_id=conn.server_user_id)
            if item:
                quality = client_mod.extract_quality(item.get("MediaStreams", []))
                if not quality.get("file_path") and item.get("Path"):
                    quality["file_path"] = item["Path"]

        elif cf.source == CollectionSource.silo and conn and cf.source_id:
            item = await silo_client.get_item(conn.url, conn.token, cf.source_id, user_id=conn.server_user_id)
            if item:
                quality = item["Quality"]

        elif cf.source == CollectionSource.manual and media.tmdb_id:
            # Try to find the item across all connections by TMDB metadata
            item = None
            if media.media_type == MediaType.movie:
                for c in plex_conns:
                    item = await plex_client.find_movie_by_tmdb_id(c.url, c.token, media.tmdb_id)
                    if item:
                        new_source = CollectionSource.plex
                        new_source_id = str(item.get("ratingKey", ""))
                        new_connection_id = c.id
                        quality = plex_client.extract_quality(item.get("Media", []))
                        break
                if not item:
                    for c in jellyfin_conns:
                        item = await jellyfin_client.find_movie_by_tmdb_id(c.url, c.token, media.tmdb_id, user_id=c.server_user_id)
                        if item:
                            new_source = CollectionSource.jellyfin
                            new_source_id = item.get("Id", "")
                            new_connection_id = c.id
                            quality = jellyfin_client.extract_quality(item.get("MediaStreams", []))
                            if not quality.get("file_path") and item.get("Path"):
                                quality["file_path"] = item["Path"]
                            break
                if not item:
                    for c in emby_conns:
                        item = await emby_client.find_movie_by_tmdb_id(c.url, c.token, media.tmdb_id, user_id=c.server_user_id)
                        if item:
                            new_source = CollectionSource.emby
                            new_source_id = item.get("Id", "")
                            new_connection_id = c.id
                            quality = emby_client.extract_quality(item.get("MediaStreams", []))
                            if not quality.get("file_path") and item.get("Path"):
                                quality["file_path"] = item["Path"]
                            break

            elif media.media_type == MediaType.episode and media.season_number is not None and media.episode_number is not None:
                series_tmdb_id = show_tmdb_map.get(media.show_id) if media.show_id else None
                if series_tmdb_id:
                    for c in plex_conns:
                        item = await plex_client.find_episode_by_ids(
                            c.url, c.token, series_tmdb_id, media.season_number, media.episode_number,
                        )
                        if item:
                            new_source = CollectionSource.plex
                            new_source_id = str(item.get("ratingKey", ""))
                            new_connection_id = c.id
                            quality = plex_client.extract_quality(item.get("Media", []))
                            break
                    if not item:
                        for c in jellyfin_conns:
                            item = await jellyfin_client.find_episode_by_ids(
                                c.url, c.token, series_tmdb_id, media.season_number, media.episode_number,
                                user_id=c.server_user_id,
                            )
                            if item:
                                new_source = CollectionSource.jellyfin
                                new_source_id = item.get("Id", "")
                                new_connection_id = c.id
                                quality = jellyfin_client.extract_quality(item.get("MediaStreams", []))
                                if not quality.get("file_path") and item.get("Path"):
                                    quality["file_path"] = item["Path"]
                                break
                    if not item:
                        for c in emby_conns:
                            item = await emby_client.find_episode_by_ids(
                                c.url, c.token, series_tmdb_id, media.season_number, media.episode_number,
                                user_id=c.server_user_id,
                            )
                            if item:
                                new_source = CollectionSource.emby
                                new_source_id = item.get("Id", "")
                                new_connection_id = c.id
                                quality = emby_client.extract_quality(item.get("MediaStreams", []))
                                if not quality.get("file_path") and item.get("Path"):
                                    quality["file_path"] = item["Path"]
                                break

        if not quality.get("resolution"):
            continue

        # Upgrade manual entry to the real source so future syncs work
        if new_source and new_source_id:
            cf.source = new_source
            cf.source_id = new_source_id
        if new_connection_id:
            cf.connection_id = new_connection_id

        if quality.get("resolution"):    cf.resolution         = quality["resolution"]
        if quality.get("video_codec"):   cf.video_codec        = quality["video_codec"]
        if quality.get("audio_codec"):   cf.audio_codec        = quality["audio_codec"]
        if quality.get("audio_channels"): cf.audio_channels    = quality["audio_channels"]
        if quality.get("audio_languages") is not None: cf.audio_languages    = quality["audio_languages"]
        if quality.get("subtitle_languages") is not None: cf.subtitle_languages = quality["subtitle_languages"]
        if quality.get("file_path"):     cf.file_path          = quality["file_path"]


@router.post("/movie/{tmdb_id}/refresh")
async def refresh_movie_metadata(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Re-fetch TMDB metadata for a movie the user has in their library."""
    from core.enrichment import enrich_media

    result = await db.execute(
        select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.movie)
    )
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Movie not found")

    coll_result = await db.execute(
        select(Collection).where(Collection.user_id == current_user.id, Collection.media_id == media.id)
    )
    if not coll_result.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="Movie not in your library")

    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    # bypass_cache: this is the user explicitly asking for fresh data - see
    # the matching comment on enrich_media's bypass_cache parameter.
    await enrich_media(media, api_key=tmdb_key, bypass_cache=True)

    await refresh_technical_data(db, [media.id], current_user.id)

    await db.commit()
    return {"message": "Metadata refreshed successfully"}


async def get_where_to_watch(
    db: AsyncSession,
    user_id: int,
    tmdb_id: int,
    media_type: MediaType,
    media: "Media | None" = None,
    show: "ShowModel | None" = None,
    tmdb_key: str | None = None,
) -> list[dict]:
    """Return a deduplicated list of local servers and streaming services where this title is available."""
    sources: list[dict] = []
    seen_names: set[str] = set()

    def _add(entry: dict) -> None:
        key = (entry["type"], entry["name"])
        if key not in seen_names:
            seen_names.add(key)
            sources.append(entry)

    # ── Local media servers ───────────────────────────────────────────────────
    if media_type == MediaType.movie:
        # Query across ALL Media rows for this tmdb_id so that a manually-matched
        # movie whose CollectionFile lives on a different row is still found.
        all_media_ids_q = await db.execute(
            select(Media.id)
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Media.tmdb_id == tmdb_id,
                Media.media_type == MediaType.movie,
                Collection.user_id == user_id,
            )
        )
        all_media_ids = [r[0] for r in all_media_ids_q.all()]
        if all_media_ids:
            files_q = await db.execute(
                select(CollectionFile, MediaServerConnection)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
                .where(Collection.media_id.in_(all_media_ids), Collection.user_id == user_id)
            )
            for cf, conn in files_q.all():
                name = conn.name if conn else cf.source.value.title()
                _add({"type": cf.source.value, "name": name, "logo": None})

    elif media_type == MediaType.series and show:
        files_q = await db.execute(
            select(CollectionFile.connection_id, CollectionFile.source, MediaServerConnection.name)
            .distinct()
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .join(Media, Media.id == Collection.media_id)
            .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
            .where(
                Media.show_id == show.id,
                Collection.user_id == user_id,
                Media.media_type == MediaType.episode,
            )
        )
        for _cid, src, conn_name in files_q.all():
            name = conn_name if conn_name else src.value.title()
            _add({"type": src.value, "name": name, "logo": None})

    # ── TMDB streaming providers ──────────────────────────────────────────────
    if tmdb_key and check_tmdb_key(tmdb_key):
        try:
            profile_q = await db.execute(
                select(UserProfileData).where(UserProfileData.user_id == user_id)
            )
            profile = profile_q.scalar_one_or_none()
            country = (profile.country if profile and profile.country else None) or "US"
            user_streaming_ids = (
                {int(s) for s in (profile.streaming_services or [])} if profile else set()
            )

            if media_type == MediaType.movie:
                providers_data = await tmdb.get_movie_watch_providers(tmdb_id, api_key=tmdb_key)
            else:
                providers_data = await tmdb.get_show_watch_providers(tmdb_id, api_key=tmdb_key)

            country_data = (providers_data.get("results") or {}).get(country, {})
            for p in country_data.get("flatrate", []):
                pid = p.get("provider_id")
                if user_streaming_ids and pid not in user_streaming_ids:
                    continue
                logo = tmdb.poster_url(p.get("logo_path"), size="w92") if p.get("logo_path") else None
                _add({"type": "streaming", "name": p.get("provider_name"), "logo": logo})
        except Exception:
            pass

    return sources


def _srt_to_vtt(srt: str) -> str:
    vtt = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", srt)
    return "WEBVTT\n\n" + vtt.strip()



@router.get("/playback/{type}/{tmdb_id}")
async def get_playback_sources(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    media_id: int | None = Query(None),
):
    """Return available local-server playback sources for a movie or episode."""
    if type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(400, "Only movie/episode streaming supported")

    if media_id:
        media_q = await db.execute(select(Media.id).where(Media.id == media_id))
        media_ids = [r[0] for r in media_q.all()]
    else:
        # Collect ALL Media rows for this tmdb_id — a manually-matched movie may
        # have its CollectionFile on a different row than the one .first() would pick.
        media_q = await db.execute(
            select(Media.id).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        )
        media_ids = [r[0] for r in media_q.all()]
    if not media_ids:
        return []

    files_q = await db.execute(
        select(CollectionFile, MediaServerConnection)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
        .where(
            Collection.media_id.in_(media_ids),
            Collection.user_id == current_user.id,
            CollectionFile.source.in_([CollectionSource.jellyfin, CollectionSource.emby, CollectionSource.plex]),
            CollectionFile.connection_id.isnot(None),
            CollectionFile.source_id.isnot(None),
        )
    )

    from core import jellyfin as jellyfin_core
    from core import plex as plex_core

    sources = []
    for cf, conn in files_q.all():
        if not conn:
            continue
        resolution = cf.resolution
        subtitles: list[dict] = []
        audio_tracks: list[dict] = []

        if cf.source.value in ("jellyfin", "emby") and cf.source_id:
            try:
                item = await jellyfin_core.get_item(conn.url, conn.token, cf.source_id, user_id=conn.server_user_id)
                if item:
                    if resolution is None:
                        q = jellyfin_core.extract_quality(item.get("MediaStreams", []))
                        resolution = q.get("resolution")
                    for stream in item.get("MediaStreams", []):
                        if stream.get("Type") == "Subtitle":
                            codec = (stream.get("Codec") or "").lower()
                            # Skip image-based subtitle formats — they cannot be served as VTT
                            if codec in {"hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvbsub", "dvb_subtitle"}:
                                continue
                            lang = stream.get("Language") or None
                            label = stream.get("DisplayTitle") or stream.get("Title") or lang or "Subtitle"
                            subtitles.append({
                                "index": stream.get("Index"),
                                "language": lang,
                                "label": label,
                                "codec": codec,
                            })
                        elif stream.get("Type") == "Audio":
                            lang = stream.get("Language") or None
                            label = stream.get("DisplayTitle") or stream.get("Title") or lang or "Audio"
                            audio_tracks.append({
                                "index": stream.get("Index"),
                                "language": lang,
                                "label": label,
                                "codec": stream.get("Codec"),
                            })
            except Exception:
                pass

        elif cf.source.value == "plex" and cf.source_id:
            _plex_image_codecs = {"pgssub", "vobsub", "dvd_subtitle", "dvbsub"}
            plex_item_valid = False
            try:
                item = await plex_core.get_item(conn.url, conn.token, cf.source_id)
                if item:
                    plex_item_valid = True
                    media_list = item.get("Media", [])
                    if media_list and media_list[0].get("Part"):
                        for stream in media_list[0]["Part"][0].get("Stream", []):
                            stype = stream.get("streamType")
                            if stype == 3:
                                codec = (stream.get("codec") or "").lower()
                                if codec in _plex_image_codecs:
                                    continue
                                skey = stream.get("key")
                                if not skey:
                                    continue
                                lang = stream.get("languageCode") or stream.get("languageTag") or None
                                label = stream.get("displayTitle") or stream.get("title") or lang or "Subtitle"
                                subtitles.append({
                                    "index": stream.get("id"),
                                    "key": skey,
                                    "language": lang,
                                    "label": label,
                                    "codec": codec,
                                })
                            elif stype == 2:
                                lang = stream.get("languageCode") or stream.get("languageTag") or None
                                label = stream.get("displayTitle") or stream.get("title") or lang or "Audio"
                                audio_tracks.append({
                                    "index": stream.get("id"),
                                    "language": lang,
                                    "label": label,
                                    "codec": stream.get("codec"),
                                })
            except Exception:
                pass
            if not plex_item_valid:
                continue

        sources.append({
            "file_id": cf.id,
            "connection_id": cf.connection_id,
            "source": cf.source.value,
            "name": conn.name or cf.source.value.title(),
            "resolution": resolution,
            "video_codec": cf.video_codec,
            "audio_codec": cf.audio_codec,
            "subtitles": subtitles,
            "audio_tracks": audio_tracks,
        })

    return sources


@router.get("/subtitles/{type}/{tmdb_id}")
async def get_subtitle(
    type: MediaType,
    tmdb_id: int,
    connection_id: int,
    stream_index: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    media_id: int | None = Query(None),
    file_id: int | None = Query(None),
    key: str | None = Query(None),
    session: str | None = Query(None),
):
    """Proxy a subtitle track as WebVTT from a Jellyfin, Emby, or Plex server."""
    if type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(400, "Only movie/episode subtitles supported")

    if media_id:
        media_ids = [media_id]
    else:
        media_id_q = await db.execute(
            select(Media.id).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        )
        media_ids = [r[0] for r in media_id_q.all()]
    if not media_ids:
        raise HTTPException(404, "Not in library")

    sub_cf_filters = [
        Collection.media_id.in_(media_ids),
        Collection.user_id == current_user.id,
        CollectionFile.connection_id == connection_id,
    ]
    if file_id is not None:
        sub_cf_filters.append(CollectionFile.id == file_id)
    cf_q = await db.execute(
        select(CollectionFile, MediaServerConnection)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
        .where(*sub_cf_filters)
    )
    row = cf_q.first()
    if not row:
        raise HTTPException(404, "Source not found")

    cf, conn = row
    if not conn or not cf.source_id:
        raise HTTPException(400, "No valid connection configured")

    cache_headers = {"Cache-Control": "private, max-age=3600"}

    if cf.source.value in ("jellyfin", "emby"):
        sub_url = (
            f"{conn.url.rstrip('/')}/Videos/{cf.source_id}"
            f"/{cf.source_id}/Subtitles/{stream_index}/0/Stream.vtt"
        )
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
            res = await client.get(sub_url, headers={"Authorization": f'MediaBrowser Token="{conn.token}"'})
        if res.status_code >= 400:
            raise HTTPException(502, "Subtitle not available")
        return Response(content=res.content, media_type="text/vtt", headers=cache_headers)

    elif cf.source.value == "plex":
        plex_headers = {"X-Plex-Token": conn.token}
        if key and key != "None":
            # External sidecar subtitle — fetch directly via the key Plex provided.
            sub_url = f"{conn.url.rstrip('/')}{key}"
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                res = await client.get(sub_url, headers=plex_headers)
        else:
            # Embedded subtitle: Plex serves text-based embedded streams (SRT, ASS)
            # at /library/streams/{id}. Try that first; fall back to the item-metadata
            # lookup so we're resilient to stream-ID changes.
            sub_url = f"{conn.url.rstrip('/')}/library/streams/{stream_index}"
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                res = await client.get(sub_url, headers=plex_headers)
            if res.status_code >= 400:
                # Secondary fallback: re-fetch the item and use whatever key Plex has.
                logger.warning(
                    "plex subtitle /library/streams/%d returned %d — trying item metadata fallback",
                    stream_index, res.status_code,
                )
                from core import plex as plex_core
                item = await plex_core.get_item(conn.url, conn.token, cf.source_id)
                fallback_key: str | None = None
                if item:
                    for stream in item.get("Media", [{}])[0].get("Part", [{}])[0].get("Stream", []):
                        if int(stream.get("streamType") or 0) == 3 and str(stream.get("id")) == str(stream_index):
                            fallback_key = stream.get("key")
                            break
                if fallback_key:
                    sub_url = f"{conn.url.rstrip('/')}{fallback_key}"
                    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                        res = await client.get(sub_url, headers=plex_headers)
                else:
                    logger.warning("plex subtitle stream %d: no key available and /library/streams failed", stream_index)
                    raise HTTPException(502, "Subtitle not available from Plex")
        if res.status_code >= 400:
            raise HTTPException(502, "Subtitle not available from Plex")
        content = res.text
        if not content.strip().startswith("WEBVTT"):
            content = _srt_to_vtt(content)
        return Response(content=content.encode("utf-8"), media_type="text/vtt", headers=cache_headers)

    else:
        raise HTTPException(400, f"Subtitles not supported for source: {cf.source.value}")


@router.get("/stream/{type}/{tmdb_id}")
async def stream_media(
    type: MediaType,
    tmdb_id: int,
    connection_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    media_id: int | None = Query(None),
    file_id: int | None = Query(None),
):
    """Proxy a direct video stream from a Plex server (Jellyfin/Emby use the HLS endpoint)."""
    if type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(400, "Only movie/episode streaming supported")

    if media_id:
        media_ids = [media_id]
    else:
        media_id_q = await db.execute(
            select(Media.id).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        )
        media_ids = [r[0] for r in media_id_q.all()]
    if not media_ids:
        raise HTTPException(404, "Not in library")

    cf_filters = [
        Collection.media_id.in_(media_ids),
        Collection.user_id == current_user.id,
        CollectionFile.connection_id == connection_id,
    ]
    if file_id is not None:
        cf_filters.append(CollectionFile.id == file_id)
    cf_q = await db.execute(
        select(CollectionFile, MediaServerConnection)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
        .where(*cf_filters)
    )
    row = cf_q.first()
    if not row:
        raise HTTPException(404, "Source not found")

    cf, conn = row
    if not conn or not cf.source_id:
        raise HTTPException(400, "No valid connection configured")

    upstream_headers: dict[str, str] = {}
    range_header = request.headers.get("Range")
    # Always send a Range header upstream — without it Plex/Jellyfin return 200 OK
    # with the full Content-Length, and Firefox downloads the entire file before
    # starting playback. Forcing 206 Partial Content lets Firefox stream correctly.
    upstream_headers["Range"] = range_header if range_header else "bytes=0-"

    if cf.source.value in ("jellyfin", "emby"):
        upstream_headers["Authorization"] = f'MediaBrowser Token="{conn.token}"'
        stream_url = f"{conn.url.rstrip('/')}/Videos/{cf.source_id}/stream"
        params: dict = {"Static": "true"}
    elif cf.source.value == "plex":
        from core import plex as plex_core
        item = await plex_core.get_item(conn.url, conn.token, cf.source_id)
        if not item:
            raise HTTPException(502, "Could not fetch item from Plex")
        media_list = item.get("Media", [])
        if not media_list or not media_list[0].get("Part"):
            raise HTTPException(502, "No media part found in Plex")
        part_key = media_list[0]["Part"][0]["key"]
        stream_url = f"{conn.url.rstrip('/')}{part_key}"
        upstream_headers["X-Plex-Token"] = conn.token
        params = {}
    else:
        raise HTTPException(400, f"Streaming not supported for source: {cf.source.value}")

    try:
        client = httpx.AsyncClient(timeout=httpx.Timeout(None))
        upstream_req = client.build_request("GET", stream_url, headers=upstream_headers, params=params)
        upstream_res = await client.send(upstream_req, stream=True)
    except Exception as e:
        raise HTTPException(502, f"Could not connect to media server: {e}")

    res_headers: dict[str, str] = {"Accept-Ranges": "bytes"}
    for h in ("Content-Type", "Content-Length", "Content-Range"):
        v = upstream_res.headers.get(h.lower())
        if v:
            if h == "Content-Type" and v.lower() in ("video/x-matroska", "video/mkv"):
                v = "video/webm"
            res_headers[h] = v

    async def cleanup() -> None:
        await upstream_res.aclose()
        await client.aclose()

    return StreamingResponse(
        upstream_res.aiter_bytes(65536),
        status_code=upstream_res.status_code,
        headers=res_headers,
        background=BackgroundTask(cleanup),
    )


def _rewrite_m3u8_urls(content: str, connection_id: int, request_path: str, inherit_qs: str = "") -> str:
    """Rewrite every URL line in an M3U8 manifest to route through our HLS segment proxy.

    inherit_qs: raw query string from the parent manifest URL (e.g. "DeviceId=scrob&PlaySessionId=...&api_key=...").
    Jellyfin variant playlists use bare relative paths like "0.ts" with no query params; Jellyfin
    still needs DeviceId and PlaySessionId on those requests to locate the active transcoding job.
    Inheriting the parent query string restores them.
    """
    base_dir = request_path.rsplit("/", 1)[0] if "/" in request_path else ""
    lines = content.splitlines()
    out = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out.append(line)
            continue
        # Resolve absolute vs relative path
        if stripped.startswith("http://") or stripped.startswith("https://"):
            parsed = urllib.parse.urlparse(stripped)
            path_qs = parsed.path + ("?" + parsed.query if parsed.query else "")
        elif stripped.startswith("/"):
            path_qs = stripped
        else:
            # Relative — resolve against the directory of the current manifest and
            # inherit the parent manifest's session query params (DeviceId, PlaySessionId, api_key).
            path_qs = base_dir + "/" + stripped
            if inherit_qs and "?" not in path_qs:
                path_qs += "?" + inherit_qs
        encoded = urllib.parse.quote(path_qs, safe="")
        out.append(f"/api/proxy/media/hls-segment?connection_id={connection_id}&path={encoded}")
    return "\n".join(out)


async def _get_conn_for_user(connection_id: int, user_id: int, db: AsyncSession) -> MediaServerConnection:
    """Fetch a MediaServerConnection and verify it belongs to the given user."""
    result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.id == connection_id,
            MediaServerConnection.user_id == user_id,
        )
    )
    conn = result.scalars().first()
    if not conn:
        raise HTTPException(404, "Connection not found")
    return conn


@router.get("/hls/{type}/{tmdb_id}")
async def hls_master_manifest(
    type: MediaType,
    tmdb_id: int,
    connection_id: int,
    audio_stream_index: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    media_id: int | None = Query(None),
    file_id: int | None = Query(None),
    video_codecs: str | None = Query(None),
    audio_codecs: str | None = Query(None),
):
    """Fetch and rewrite an HLS master M3U8 from Emby/Jellyfin so all segment URLs
    are proxied through this server. Creates a proper transcoding session on the server."""
    if type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(400, "Only movie/episode HLS supported")

    if media_id:
        media_ids = [media_id]
    else:
        media_id_q = await db.execute(
            select(Media.id).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        )
        media_ids = [r[0] for r in media_id_q.all()]
    if not media_ids:
        raise HTTPException(404, "Not in library")

    hls_cf_filters = [
        Collection.media_id.in_(media_ids),
        Collection.user_id == current_user.id,
        CollectionFile.connection_id == connection_id,
    ]
    if file_id is not None:
        hls_cf_filters.append(CollectionFile.id == file_id)
    cf_q = await db.execute(
        select(CollectionFile, MediaServerConnection)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
        .where(*hls_cf_filters)
    )
    row = cf_q.first()
    if not row:
        raise HTTPException(404, "Source not found")

    cf, conn = row
    if not conn or not cf.source_id:
        raise HTTPException(400, "No valid connection configured")
    if cf.source.value not in ("jellyfin", "emby"):
        raise HTTPException(400, "HLS streaming is only supported for Jellyfin/Emby sources")

    manifest_path = f"/Videos/{cf.source_id}/master.m3u8"
    manifest_url = f"{conn.url.rstrip('/')}{manifest_path}"

    # Generate a PlaySessionId so Emby/Jellyfin can track the transcoding session.
    # Emby requires POST /PlaybackInfo with this ID to initialise the session before
    # the first segment is requested; without it Emby throws "Value cannot be null (key)".
    device_id = f"scrob-{current_user.id}"
    play_session_id = uuid.uuid4().hex
    tag = ""
    media_source_id = cf.source_id
    try:
        info_url = f"{conn.url.rstrip('/')}/Items/{cf.source_id}/PlaybackInfo"
        common_headers = {"Authorization": f'MediaBrowser Token="{conn.token}"', "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=10) as info_client:
            if conn.type == "emby":
                # Emby requires POST to initialise the transcoding session and bind PlaySessionId
                info_body: dict = {
                    "DeviceId": device_id,
                    "PlaySessionId": play_session_id,
                    "MaxStreamingBitrate": 140_000_000,
                }
                if conn.server_user_id:
                    info_body["UserId"] = conn.server_user_id
                info_res = await info_client.post(info_url, json=info_body, headers=common_headers)
            else:
                # Jellyfin accepts GET; POST also works but GET is simpler
                info_params: dict = {}
                if conn.server_user_id:
                    info_params["UserId"] = conn.server_user_id
                info_res = await info_client.get(info_url, params=info_params, headers=common_headers)
        info_data = info_res.json()
        # Server may echo back or generate a session ID — use whichever is set
        play_session_id = info_data.get("PlaySessionId") or play_session_id
        media_sources = info_data.get("MediaSources", [])
        source_meta = next((s for s in media_sources if s.get("Id") == cf.source_id), None)
        if source_meta is None and media_sources:
            source_meta = media_sources[0]
        if source_meta:
            tag = source_meta.get("ETag", "")
            media_source_id = source_meta.get("Id", cf.source_id)
    except Exception:
        pass  # proceed without Tag; non-Emby servers may not require it

    params: dict[str, str] = {
        "VideoCodec": "copy",
        "AudioCodec": audio_codecs or "aac,mp3,ac3,eac3",
        "MediaSourceId": media_source_id,
        "DeviceId": device_id,
        "PlaySessionId": play_session_id,
        "api_key": conn.token,
    }
    if audio_stream_index is not None:
        params["AudioStreamIndex"] = str(audio_stream_index)
    if tag:
        params["Tag"] = tag
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            res = await client.get(
                manifest_url,
                params=params,
                headers={"Authorization": f'MediaBrowser Token="{conn.token}"'},
            )
        if res.status_code != 200:
            logger.warning("jellyfin/emby hls manifest %s: %s", res.status_code, res.text[:300])
            raise HTTPException(502, f"Media server returned {res.status_code} for HLS manifest — body: {res.text[:300]}")
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("jellyfin/emby hls manifest exception: %s | url=%s", e, manifest_url)
        raise HTTPException(502, f"Could not fetch HLS manifest: {e}")

    rewritten = _rewrite_m3u8_urls(res.text, connection_id, manifest_path)
    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/plex-hls/{type}/{tmdb_id}")
async def plex_hls_manifest(
    type: MediaType,
    tmdb_id: int,
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    media_id: int | None = Query(None),
    file_id: int | None = Query(None),
    video_codecs: str | None = Query(None),
    audio_codecs: str | None = Query(None),
    session_id: str | None = Query(None),
):
    """Start a Plex universal transcoding session and return a rewritten HLS manifest."""
    if type not in (MediaType.movie, MediaType.episode):
        raise HTTPException(400, "Only movie/episode HLS supported")

    if media_id:
        media_ids = [media_id]
    else:
        media_id_q = await db.execute(
            select(Media.id).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        )
        media_ids = [r[0] for r in media_id_q.all()]
    if not media_ids:
        raise HTTPException(404, "Not in library")

    plex_hls_filters = [
        Collection.media_id.in_(media_ids),
        Collection.user_id == current_user.id,
        CollectionFile.connection_id == connection_id,
    ]
    if file_id is not None:
        plex_hls_filters.append(CollectionFile.id == file_id)
    cf_q = await db.execute(
        select(CollectionFile, MediaServerConnection)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
        .where(*plex_hls_filters)
    )
    row = cf_q.first()
    if not row:
        raise HTTPException(404, "Source not found")

    cf, conn = row
    if not conn or not cf.source_id:
        raise HTTPException(400, "No valid connection configured")
    if cf.source.value != "plex":
        raise HTTPException(400, "This endpoint is only for Plex sources")

    session_id = session_id or str(uuid.uuid4())
    manifest_path = "/video/:/transcode/universal/start.m3u8"
    manifest_url = f"{conn.url.rstrip('/')}{manifest_path}"

    _video_codecs = video_codecs or "h264,hevc,av1,vp9"
    _audio_codecs = audio_codecs or "aac,mp3,ac3,eac3"
    
    # Plex subtitles transcode strictly requires single codecs
    _video_codec = _video_codecs.split(",")[0]
    _audio_codec = _audio_codecs.split(",")[0]

    plex_headers = {
        "X-Plex-Token": conn.token,
        "X-Plex-Client-Identifier": session_id,
        "X-Plex-Product": "Scrob",
        "X-Plex-Version": "1.0.0",
        "X-Plex-Platform": "Chrome",
        "X-Plex-Platform-Version": "120.0",
        "X-Plex-Device": "Browser",
        "X-Plex-Device-Name": "Scrob",
    }
    params: dict[str, str] = {
        "path": f"/library/metadata/{cf.source_id}",
        "mediaIndex": "0",
        "partIndex": "0",
        "protocol": "hls",
        "fastSeek": "1",
        "directPlay": "0",
        "directStream": "1",
        "videoCodec": _video_codec,
        "audioCodec": _audio_codec,
        "maxVideoBitrate": "40000",
        "videoResolution": "3840x2160",
        "videoQuality": "100",
        "copyts": "1",
        "offset": "0",
        "subtitles": "auto",
        "subtitleIndex": "-1",
        "session": session_id,
        **plex_headers,
    }

    debug_req = httpx.Request("GET", manifest_url, params=params, headers=plex_headers)
    logger.info("plex-hls request: %s", debug_req.url)

    res = None
    last_error: str = "Unknown error"
    decision_url = f"{conn.url.rstrip('/')}/video/:/transcode/universal/decision"
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                # Pre-register transcode decision to ensure Plex accepts the subsequent start.m3u8 request
                # without returning a "lacking decision" 400 Bad Request error.
                dec_res = await client.get(decision_url, params=params, headers=plex_headers)
                if dec_res.status_code != 200:
                    logger.warning("plex-hls decision attempt %d/3 returned %d: %s", attempt + 1, dec_res.status_code, dec_res.text[:200])

                res = await client.get(manifest_url, params=params, headers=plex_headers)
            if res.status_code == 200:
                break
            last_error = f"Plex returned {res.status_code} — body: {res.text[:500]}"
            logger.warning("plex-hls attempt %d/3: %s", attempt + 1, last_error)
            res = None
        except Exception as e:
            last_error = str(e)
            logger.warning("plex-hls attempt %d/3 exception: %s", attempt + 1, last_error)

        if attempt < 2:
            await asyncio.sleep(1)
    if res is None:
        raise HTTPException(502, f"Could not fetch Plex HLS manifest: {last_error}")

    # Use the final URL after any redirects as the base for URL rewriting
    final_path = str(res.url.path)
    rewritten = _rewrite_m3u8_urls(res.text, connection_id, final_path)
    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/hls-segment")
async def hls_segment_proxy(
    connection_id: int,
    path: str,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Proxy HLS sub-manifests and TS segments from Emby/Jellyfin/Plex.
    For M3U8 responses, rewrites embedded URLs before returning."""
    # Use a short-lived session just for the connection lookup, then close it
    # before streaming starts so the DB connection is not held open during the
    # potentially long-lived streaming response.
    async with AsyncSessionLocal() as db:
        conn = await _get_conn_for_user(connection_id, current_user.id, db)
        conn_url = conn.url
        conn_token = conn.token
        conn_type = conn.type

    # path is the decoded absolute path (+ query string) on the media server.
    # Emby/Jellyfin HLS sub-playlists often use relative segment paths with no auth
    # query params. Always inject api_key so the session lookup on the server succeeds.
    segment_url = f"{conn_url.rstrip('/')}{path}"
    if conn_type in ("jellyfin", "emby") and "api_key=" not in path:
        sep = "&" if "?" in path else "?"
        segment_url += f"{sep}api_key={conn_token}"
    session_id = None
    if "/session/" in path:
        parts = path.split("/session/")
        if len(parts) > 1:
            session_id = parts[1].split("/")[0]

    if conn_type == "plex":
        seg_headers = {
            "X-Plex-Token": conn_token,
            "X-Plex-Product": "Scrob",
            "X-Plex-Version": "1.0.0",
            "X-Plex-Platform": "Chrome",
            "X-Plex-Platform-Version": "120.0",
            "X-Plex-Device": "Browser",
            "X-Plex-Device-Name": "Scrob",
        }
        if session_id:
            seg_headers["X-Plex-Client-Identifier"] = session_id
    else:
        seg_headers = {"Authorization": f'MediaBrowser Token="{conn_token}"'}

    try:
        client = httpx.AsyncClient(timeout=httpx.Timeout(None))
        upstream_req = client.build_request("GET", segment_url, headers=seg_headers)
        upstream_res = await client.send(upstream_req, stream=True)
    except Exception as e:
        raise HTTPException(502, f"Could not fetch HLS segment: {e}")

    content_type = upstream_res.headers.get("content-type", "")
    is_manifest = "mpegurl" in content_type or path.split("?")[0].endswith(".m3u8")

    if is_manifest:
        # Read the full body, rewrite URLs, return as text
        body = await upstream_res.aread()
        await upstream_res.aclose()
        await client.aclose()
        # Strip query string for path resolution, but pass it as inherit_qs so that
        # bare relative segment paths (e.g. "0.ts") get DeviceId/PlaySessionId/api_key appended.
        base_path = path.split("?")[0]
        inherit_qs = path.split("?", 1)[1] if "?" in path else ""
        rewritten = _rewrite_m3u8_urls(body.decode("utf-8"), connection_id, base_path, inherit_qs)
        return Response(
            content=rewritten,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    # Binary segment (TS/fMP4) — stream through.
    # Note: We omit "Content-Length" to prevent Starlette/Uvicorn RuntimeError:
    # "Response content longer/shorter than Content-Length" when streaming.
    res_headers: dict[str, str] = {}
    for h in ("Content-Type",):
        v = upstream_res.headers.get(h.lower())
        if v:
            res_headers[h] = v

    async def cleanup() -> None:
        await upstream_res.aclose()
        await client.aclose()

    return StreamingResponse(
        upstream_res.aiter_bytes(65536),
        status_code=upstream_res.status_code,
        headers=res_headers,
        background=BackgroundTask(cleanup),
    )


@router.post("/session/report/{type}/{tmdb_id}")
async def report_session(
    type: MediaType,
    tmdb_id: int,
    body: SessionReportRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    media_id: int | None = Query(None),
):
    """Report playback state to the media server so the session appears in its Now Playing dashboard."""
    if type not in (MediaType.movie, MediaType.episode):
        return {"ok": False}

    if media_id:
        media_ids = [media_id]
    else:
        media_id_q = await db.execute(
            select(Media.id).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        )
        media_ids = [r[0] for r in media_id_q.all()]
    if not media_ids:
        return {"ok": False}

    session_cf_filters = [
        Collection.media_id.in_(media_ids),
        Collection.user_id == current_user.id,
        CollectionFile.connection_id == body.connection_id,
    ]
    if body.file_id is not None:
        session_cf_filters.append(CollectionFile.id == body.file_id)
    cf_q = await db.execute(
        select(CollectionFile, MediaServerConnection)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
        .where(*session_cf_filters)
    )
    row = cf_q.first()
    if not row:
        return {"ok": False}

    cf, conn = row
    if not conn or not cf.source_id:
        return {"ok": False}

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
            if cf.source.value in ("jellyfin", "emby"):
                pos_ticks = body.position_ms * 10_000  # Jellyfin uses 100-nanosecond ticks
                # Authorization with full MediaBrowser scheme is required for
                # Jellyfin/Emby to associate the playback report with a client
                # session and show it in "Now Playing".
                device_id = f"scrob-{current_user.id}"
                headers = {
                    "Authorization": (
                        f'MediaBrowser Token="{conn.token}", Device="Scrob",'
                        f' DeviceId="{device_id}", Version="1.0.0"'
                    ),
                    "Content-Type": "application/json",
                }
                base = conn.url.rstrip("/")
                if body.state == "playing":
                    await client.post(
                        f"{base}/Sessions/Playing",
                        json={
                            "ItemId": cf.source_id,
                            "PositionTicks": pos_ticks,
                            "CanSeek": True,
                            "IsPaused": False,
                            "IsMuted": False,
                            "PlayMethod": "DirectPlay",
                        },
                        headers=headers,
                    )
                elif body.state in ("progress", "paused"):
                    await client.post(
                        f"{base}/Sessions/Playing/Progress",
                        json={
                            "ItemId": cf.source_id,
                            "PositionTicks": pos_ticks,
                            "IsPaused": body.state == "paused",
                            "IsMuted": False,
                        },
                        headers=headers,
                    )
                elif body.state == "stopped":
                    await client.post(
                        f"{base}/Sessions/Playing/Stopped",
                        json={"ItemId": cf.source_id, "PositionTicks": pos_ticks},
                        headers=headers,
                    )
            elif cf.source.value == "plex":
                plex_state = "stopped" if body.state == "stopped" else ("paused" if body.state == "paused" else "playing")
                # Ping the Universal Transcoder session to prevent it expiring while HLS.js
                # buffers ahead and stops requesting segments (typically after ~60 s idle).
                if body.plex_session_id:
                    try:
                        await client.get(
                            f"{conn.url.rstrip('/')}/video/:/transcode/universal/ping",
                            params={"session": body.plex_session_id},
                            headers={"X-Plex-Token": conn.token},
                        )
                    except Exception:
                        pass
                await client.get(
                    f"{conn.url.rstrip('/')}/:/timeline",
                    params={
                        "ratingKey": cf.source_id,
                        "key": f"/library/metadata/{cf.source_id}",
                        "state": plex_state,
                        "time": str(body.position_ms),
                        "duration": str(body.duration_ms),
                        "identifier": "tv.plex.providers.library",
                        "X-Plex-Token": conn.token,
                    },
                    headers={"Accept": "application/json"},
                )
    except Exception:
        pass  # Best-effort; non-critical

    return {"ok": True}


@router.get("/{type}/{tmdb_id}")
async def get_media_details(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """Unified endpoint for Movies and Episodes details."""
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    metadata_lang = await get_user_metadata_language(db, effective_user_id)

    detail_settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == effective_user_id))
    detail_settings = detail_settings_q.scalar_one_or_none()
    dropped_movie_ids = set(detail_settings.dropped_movies or []) if detail_settings else set()
    explore_hidden_movie_ids = set(detail_settings.explore_hidden_movies or []) if detail_settings else set()

    try:
        # 1. Fetch from TMDB
        if type == MediaType.movie:
            data = await tmdb.get_movie(tmdb_id, api_key=tmdb_key, language=metadata_lang)
        elif type == MediaType.episode:
            # Look up the episode in the local DB to find its show context
            ep_result = await db.execute(
                select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.episode)
            )
            local_ep = ep_result.scalars().first()

            if local_ep is None or local_ep.show_id is None:
                raise HTTPException(
                    status_code=404,
                    detail="Episode not found — play it via Plex/Jellyfin first so it can be enriched with show context",
                )

            if local_ep.season_number is None or local_ep.episode_number is None:
                raise HTTPException(
                    status_code=404,
                    detail="Episode is missing season/episode numbers — try refreshing metadata from the show page",
                )

            show_result = await db.execute(select(ShowModel).where(ShowModel.id == local_ep.show_id))
            show = show_result.scalar_one_or_none()
            if show is None:
                raise HTTPException(status_code=404, detail="Show not found for this episode")

            ep_data = await tmdb.get_episode(
                show.tmdb_id, local_ep.season_number, local_ep.episode_number,
                api_key=tmdb_key, language=metadata_lang,
            )
            ep_state: dict = {"tmdb_id": tmdb_id, "type": "episode"}
            await enrich_with_state(db, effective_user_id, [ep_state])
            # Store translation for library browsing
            if metadata_lang:
                await upsert_media_translation(
                    db, local_ep.id, metadata_lang,
                    ep_data.get("name") or local_ep.title,
                    ep_data.get("overview"),
                    None,
                    ep_data.get("still_path"),
                )
                await db.commit()
            watch_time_minutes = (await get_watch_stats(
                db, effective_user_id, tmdb_id=tmdb_id, media_type="episode"
            )).watch_time_minutes
            # Check local info for library tags
            library_info = None
            playable = False
            if local_ep:
                coll_q = (
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(Collection.media_id == local_ep.id, Collection.user_id == effective_user_id)
                    # Rows from sources with no file details (Nuvio, Stremio) carry no
                    # quality at all, so keep them behind real files or the badge blanks out.
                    .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
                )
                coll_res = await db.execute(coll_q)
                coll_files = coll_res.scalars().all()
                playable = any(
                    coll_file.source in _PLAYABLE_COLLECTION_SOURCES
                    and coll_file.connection_id is not None
                    and coll_file.source_id is not None
                    for coll_file in coll_files
                )
                coll_file = coll_files[0] if coll_files else None
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

            return {
                "id": local_ep.id,
                "tmdb_id": tmdb_id,
                "type": "episode",
                "title": ep_data.get("name") or local_ep.title,
                "overview": ep_data.get("overview") or local_ep.overview,
                "poster_path": tmdb.poster_url(ep_data.get("still_path"), size="w780"),
                "backdrop_path": show.backdrop_path,
                "release_date": ep_data.get("air_date"),
                "tmdb_rating": ep_data.get("vote_average"),
                "runtime": ep_data.get("runtime"),
                "season_number": local_ep.season_number,
                "episode_number": local_ep.episode_number,
                "show_title": show.title,
                "show_tmdb_id": show.tmdb_id,
                "show_poster_path": show.poster_path,
                "show_backdrop_path": show.backdrop_path,
                "directors": [
                    {"tmdb_id": c.get("id"), "name": c.get("name")}
                    for c in (ep_data.get("credits") or {}).get("crew", [])
                    if c.get("job") == "Director"
                ],
                "cast": [
                    {
                        "tmdb_id": c.get("id"),
                        "name": c.get("name"),
                        "character": c.get("character"),
                        "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185"),
                    }
                    for c in (ep_data.get("credits") or {}).get("cast", [])[:12]
                ],
                "crew": tmdb.notable_crew(ep_data.get("credits") or {}, profile_size="w185"),
                "genres": (show.tmdb_data or {}).get("genres", []),
                "in_library": ep_state.get("in_library", False),
                "playable": playable,
                "watched": ep_state.get("watched", False),
                "in_lists": ep_state.get("in_lists", []),
                "user_rating": ep_state.get("user_rating"),
                "play_count": ep_state.get("play_count", 0),
                "watch_time_minutes": watch_time_minutes,
                "last_watched_at": ep_state.get("last_watched_at"),
                "library": library_info,
            }
        else:
            raise HTTPException(
                status_code=400, detail="Use /shows/{tmdb_id} for series"
            )

        # 2. Check local info — aggregate across ALL Media rows for this tmdb_id so
        # that a manually-matched movie whose CollectionFile lives on a different row
        # (e.g. Emby stub vs Trakt row) is still surfaced correctly.
        query = select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        result = await db.execute(query)
        all_media = result.scalars().all()
        media = all_media[0] if all_media else None
        all_media_ids = [m.id for m in all_media]

        local_info = {"in_library": False, "playable": False, "library": None, "id": None}
        if all_media:
            local_info["in_library"] = True
            local_info["id"] = media.id
            if data.get("adult", False):
                needs_commit = False
                for m in all_media:
                    if not m.adult:
                        m.adult = True
                        needs_commit = True
                if needs_commit:
                    await db.commit()
            coll_q = (
                select(CollectionFile)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .where(Collection.media_id.in_(all_media_ids), Collection.user_id == effective_user_id)
                # Rows from sources with no file details (Nuvio, Stremio) carry no
                # quality at all, so keep them behind real files or the badge blanks out.
                .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
            )
            coll_res = await db.execute(coll_q)
            coll_files = coll_res.scalars().all()
            local_info["playable"] = any(
                coll_file.source in _PLAYABLE_COLLECTION_SOURCES
                and coll_file.connection_id is not None
                and coll_file.source_id is not None
                for coll_file in coll_files
            )
            coll_file = coll_files[0] if coll_files else None
            if coll_file:
                local_info["library"] = {
                    "resolution": coll_file.resolution,
                    "video_codec": coll_file.video_codec,
                    "audio_codec": coll_file.audio_codec,
                    "audio_channels": coll_file.audio_channels,
                    "audio_languages": coll_file.audio_languages,
                    "subtitle_languages": coll_file.subtitle_languages,
                }

        # Store translation for library browsing
        if metadata_lang and local_info.get("id"):
            await upsert_media_translation(
                db, local_info["id"], metadata_lang,
                data.get("title") or data.get("name"),
                data.get("overview"),
                data.get("tagline"),
                data.get("poster_path"),
            )
            await db.commit()

        # 3. Format Merged Response
        production_companies = [
            {
                "id": c["id"],
                "name": c["name"],
                "logo_path": tmdb.poster_url(c.get("logo_path"), size="w500")
                if c.get("logo_path")
                else None,
                "origin_country": c.get("origin_country"),
            }
            for c in data.get("production_companies", [])
        ]

        state_item: dict = {"tmdb_id": tmdb_id, "type": type.value}
        raw_coll = data.get("belongs_to_collection") if type == MediaType.movie else None

        # DB operations must run sequentially — async session doesn't support concurrent use
        await enrich_with_state(db, effective_user_id, [state_item])
        watch_time_minutes = (await get_watch_stats(
            db, effective_user_id, tmdb_id=tmdb_id, media_type=type.value
        )).watch_time_minutes
        where_to_watch = await get_where_to_watch(db, effective_user_id, tmdb_id, MediaType.movie, media=media, tmdb_key=tmdb_key)
        coll_data = await tmdb.get_collection(raw_coll["id"], api_key=tmdb_key) if raw_coll else None

        collection = None
        if coll_data:
            collection = {
                "id": coll_data.get("id"),
                "name": coll_data.get("name"),
                "poster_path": tmdb.poster_url(coll_data.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    coll_data.get("backdrop_path"), size="original"
                ),
                "parts": [
                    {
                        "tmdb_id": p.get("id"),
                        "title": p.get("title"),
                        "type": MediaType.movie,
                        "poster_path": tmdb.poster_url(p.get("poster_path")),
                        "release_date": p.get("release_date"),
                        "overview": p.get("overview"),
                        "adult": p.get("adult", False),
                    }
                    for p in coll_data.get("parts", [])
                ],
            }

        if collection and collection.get("parts"):
            await enrich_with_state(db, effective_user_id, collection["parts"])

        has_mid_credits_scene, has_post_credits_scene = tmdb.extract_credits_stingers(data)

        return {
            **local_info,
            "tmdb_id": tmdb_id,
            "type": type,
            "dropped": local_info["id"] in dropped_movie_ids if local_info["id"] else False,
            "explore_hidden": type == MediaType.movie and tmdb_id in explore_hidden_movie_ids,
            "watched": state_item.get("watched", False),
            "in_lists": state_item.get("in_lists", []),
            "user_rating": state_item.get("user_rating"),
            "play_count": state_item.get("play_count", 0),
            "watch_time_minutes": watch_time_minutes,
            "last_watched_at": state_item.get("last_watched_at"),
            "in_library": state_item.get("in_library", local_info["in_library"]),
            "collection_pct": state_item.get("collection_pct", 100 if local_info["in_library"] else 0),
            "is_monitored": state_item.get("is_monitored", False),
            "request_enabled": state_item.get("request_enabled", False),
            "request_status": state_item.get("request_status"),
            "title": data.get("title") or data.get("name"),
            "original_title": data.get("original_title") or data.get("original_name"),
            "overview": data.get("overview") or (media.overview if media else None),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(
                data.get("backdrop_path"), size="original"
            ),
            "release_date": data.get("release_date") or data.get("first_air_date"),
            "tmdb_rating": data.get("vote_average"),
            "tagline": data.get("tagline"),
            "runtime": data.get("runtime"),
            "status": data.get("status"),
            "genres": [g["name"] for g in data.get("genres", [])],
            "original_language": data.get("original_language"),
            "age_rating": _extract_movie_certification(data),
            "release_dates": _extract_movie_release_dates(data),
            "imdb_id": data.get("imdb_id"),
            "adult": data.get("adult", False),
            "has_mid_credits_scene": has_mid_credits_scene,
            "has_post_credits_scene": has_post_credits_scene,
            "collection": collection,
            "production_companies": production_companies,
            "directors": [
                {"tmdb_id": c["id"], "name": c["name"]}
                for c in data.get("credits", {}).get("crew", [])
                if c.get("job") == "Director"
            ],
            "cast": [
                {
                    "tmdb_id": c["id"],
                    "name": c["name"],
                    "character": c.get("character", ""),
                    "profile_path": tmdb.poster_url(c.get("profile_path")),
                }
                for c in data.get("credits", {}).get("cast", [])[:12]
            ],
            "crew": tmdb.notable_crew(data.get("credits", {})),
            "where_to_watch": where_to_watch,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"TMDB Media not found: {e}")


@router.get("/{type}/{tmdb_id}/recommendations")
async def get_media_recommendations(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """Fetch movie/series recommendations from TMDB and enrich with state."""
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    try:
        if type == MediaType.movie:
            data = await tmdb.get_movie(tmdb_id, api_key=tmdb_key)
        else:
            data = await tmdb.get_show(tmdb_id, api_key=tmdb_key)
        
        recs_raw = data.get("recommendations", {}).get("results", [])[:12]

        # Dropped items must never come back as a recommendation (#117).
        dropped_movie_ids, dropped_show_ids = await _dropped_tmdb_ids(db, effective_user_id)
        dropped_rec_tmdb_ids = dropped_movie_ids if type == MediaType.movie else dropped_show_ids
        if dropped_rec_tmdb_ids:
            recs_raw = [r for r in recs_raw if r.get("id") not in dropped_rec_tmdb_ids]

        recommendations = [
            {
                "id": None,
                "tmdb_id": r["id"],
                "type": type.value,
                "title": r.get("title") or r.get("name"),
                "original_title": r.get("original_title") or r.get("original_name"),
                "overview": r.get("overview"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("release_date") or r.get("first_air_date"),
                "tmdb_rating": r.get("vote_average"),
                "adult": r.get("adult", False),
            }
            for r in recs_raw
        ]
        await enrich_with_state(db, effective_user_id, recommendations)
        return {"results": recommendations}
    except Exception:
        return {"results": []}


@router.get("/{type}/{tmdb_id}/trailer")
async def get_media_trailer(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """YouTube trailer key for a movie/series in the user's metadata language (#413).

    `key` is null when TMDB has none in that language - the caller falls back to
    a YouTube search rather than an English trailer. `language` is echoed back so
    the fallback search can name it."""
    if current_user is None:
        await require_anon_nav_allowed(db)
    if type not in (MediaType.movie, MediaType.series):
        raise HTTPException(status_code=404, detail="Only movies and series have a trailer")
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    language = await get_user_metadata_language(db, effective_user_id)
    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"key": None, "name": None, "language": language}

    try:
        data = await tmdb.get_videos(
            "movie" if type == MediaType.movie else "tv", tmdb_id, api_key=tmdb_key, language=language,
        )
        trailer = tmdb.pick_trailer(data.get("results", []), language)
    except Exception:
        trailer = None
    return {
        "key": trailer["key"] if trailer else None,
        "name": trailer.get("name") if trailer else None,
        "language": language,
    }


def _normalize_path(path: str | None, size: str = "w500") -> str | None:
    if not path:
        return None
    if path.startswith("http"):
        return path
    return tmdb.poster_url(path, size=size)


@router.get("/pick")
async def pick_for_me(
    type: str = Query("movie"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    import random
    from models.profile import UserProfileData

    if type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="type must be 'movie' or 'series'")

    tmdb_key = await get_user_tmdb_key(db, current_user.id)

    profile_q = await db.execute(select(UserProfileData).where(UserProfileData.user_id == current_user.id))
    profile = profile_q.scalar_one_or_none()

    conns_q = await db.execute(select(MediaServerConnection).where(MediaServerConnection.user_id == current_user.id))
    connections = conns_q.scalars().all()

    streaming_ids = [int(s) for s in (profile.streaming_services or [])] if profile else []
    region = (profile.country if profile and profile.country else None) or "US"
    has_media_server = bool(connections)

    if not streaming_ids and not has_media_server:
        raise HTTPException(status_code=400, detail="no_sources")

    # ── Watched IDs ────────────────────────────────────────────────────────
    if type == "movie":
        wq = await db.execute(
            select(Media.tmdb_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id, Media.media_type == MediaType.movie)
            .distinct()
        )
    else:
        wq = await db.execute(
            select(ShowModel.tmdb_id)
            .join(Media, Media.show_id == ShowModel.id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id)
            .distinct()
        )
    watched_ids: set[int] = {r[0] for r in wq.all()}

    # ── Collection pool (unwatched) ────────────────────────────────────────
    collection_items: list[dict] = []
    if has_media_server:
        if type == "movie":
            cq = await db.execute(
                select(Media.tmdb_id, Media.title, Media.poster_path, Media.backdrop_path,
                       Media.release_date, Media.tmdb_rating, Media.overview)
                .join(Collection, Collection.media_id == Media.id)
                .where(Collection.user_id == current_user.id, Media.media_type == MediaType.movie)
                .where(Media.tmdb_id.notin_(watched_ids))
                .distinct()
            )
            collection_items = [
                {
                    "tmdb_id": r[0], "type": "movie", "title": r[1],
                    "poster_path": _normalize_path(r[2]),
                    "backdrop_path": _normalize_path(r[3], "w1280"),
                    "release_date": r[4], "tmdb_rating": r[5],
                    "overview": r[6], "in_library": True,
                }
                for r in cq.all() if r[0] and r[0] not in watched_ids
            ]
        else:
            cq = await db.execute(
                select(ShowModel.tmdb_id, ShowModel.title, ShowModel.poster_path,
                       ShowModel.backdrop_path, ShowModel.first_air_date,
                       ShowModel.tmdb_rating, ShowModel.overview)
                .join(Media, Media.show_id == ShowModel.id)
                .join(Collection, Collection.media_id == Media.id)
                .where(Collection.user_id == current_user.id)
                .where(ShowModel.tmdb_id.notin_(watched_ids))
                .distinct()
            )
            collection_items = [
                {
                    "tmdb_id": r[0], "type": "series", "title": r[1],
                    "poster_path": _normalize_path(r[2]),
                    "backdrop_path": _normalize_path(r[3], "w1280"),
                    "release_date": r[4], "tmdb_rating": r[5],
                    "overview": r[6], "in_library": True,
                }
                for r in cq.all() if r[0] and r[0] not in watched_ids
            ]

    # ── Streaming pool (progressive fallback) ─────────────────────────────
    streaming_candidates: list[dict] = []
    if streaming_ids and check_tmdb_key(tmdb_key):
        disliked: set[str] = set(profile.disliked_genres or []) if profile else set()
        user_genres = ((profile.movie_genres if type == "movie" else profile.show_genres) or []) if profile else []
        genre_map = MOVIE_GENRE_IDS if type == "movie" else TV_GENRE_IDS
        genre_ids = [genre_map[g] for g in user_genres if g in genre_map]

        tiers = [
            {"genre_ids": genre_ids[:3], "min_rating": 6.0},
            {"genre_ids": [], "min_rating": 6.0},
            {"genre_ids": [], "min_rating": None},
        ]

        for tier in tiers:
            if len(streaming_candidates) + len(collection_items) >= 15:
                break
            coros = []
            for pid in streaming_ids:
                kwargs: dict = dict(watch_provider_id=pid, watch_region=region, api_key=tmdb_key)
                if tier["min_rating"]:
                    kwargs["min_rating"] = tier["min_rating"]
                if tier["genre_ids"]:
                    for gid in tier["genre_ids"]:
                        fn = tmdb.discover_movies if type == "movie" else tmdb.discover_shows
                        coros.append(fn(genre_id=gid, **kwargs))
                else:
                    fn = tmdb.discover_movies if type == "movie" else tmdb.discover_shows
                    coros.append(fn(**kwargs))

            if coros:
                results_list = await asyncio.gather(*coros, return_exceptions=True)
                for res in results_list:
                    if isinstance(res, Exception):
                        continue
                    for r in res.get("results", []):
                        tid = r.get("id")
                        if tid and tid not in watched_ids:
                            streaming_candidates.append(r)

    # ── Combine & deduplicate ──────────────────────────────────────────────
    genre_id_map = {v: k for k, v in (MOVIE_GENRE_IDS if type == "movie" else TV_GENRE_IDS).items()}

    seen: set[int] = set()
    all_candidates: list[dict] = []

    for item in collection_items:
        if item["tmdb_id"] not in seen:
            seen.add(item["tmdb_id"])
            all_candidates.append(item)

    for r in streaming_candidates:
        tid = r.get("id")
        if tid and tid not in seen and tid not in watched_ids:
            seen.add(tid)
            all_candidates.append({
                "tmdb_id": tid,
                "type": type,
                "title": r.get("title") if type == "movie" else r.get("name"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("release_date") if type == "movie" else r.get("first_air_date"),
                "tmdb_rating": r.get("vote_average"),
                "overview": r.get("overview"),
                "in_library": False,
                "genres": [genre_id_map[gid] for gid in r.get("genre_ids", []) if gid in genre_id_map],
                "adult": r.get("adult", False),
            })

    if not all_candidates:
        raise HTTPException(status_code=404, detail="no_results")

    liked_set = set(user_genres)
    if disliked or liked_set:
        weights = []
        for item in all_candidates:
            item_genres: list[str] = item.get("genres") or []
            score = 1.0
            for g in item_genres:
                if g in liked_set:
                    score += 2.0
                elif g in disliked:
                    score -= 1.5
            weights.append(max(0.05, score))
        pick = random.choices(all_candidates, weights=weights, k=1)[0]
    else:
        pick = random.choice(all_candidates)

    # ── Fetch genres from local DB for the picked item ─────────────────────
    if not pick.get("genres"):
        if type == "movie":
            genres_q = await db.execute(
                select(Media.tmdb_data).where(
                    Media.tmdb_id == pick["tmdb_id"], Media.media_type == MediaType.movie
                ).limit(1)
            )
        else:
            genres_q = await db.execute(
                select(ShowModel.tmdb_data).where(ShowModel.tmdb_id == pick["tmdb_id"]).limit(1)
            )
        row = genres_q.scalar_one_or_none()
        if row:
            pick["genres"] = (row or {}).get("genres", [])

    # ── Enrich pick: overview + watch providers ────────────────────────────
    sources: list[dict] = []
    if check_tmdb_key(tmdb_key):
        try:
            if not pick.get("overview") or not pick.get("genres"):
                if type == "movie":
                    details = await tmdb.get_movie(pick["tmdb_id"], api_key=tmdb_key)
                else:
                    details = await tmdb.get_show(pick["tmdb_id"], api_key=tmdb_key)
                if not pick.get("overview"):
                    pick["overview"] = details.get("overview")
                if not pick.get("genres"):
                    pick["genres"] = [g["name"] for g in details.get("genres", [])]

            if type == "movie":
                providers_data = await tmdb.get_movie_watch_providers(pick["tmdb_id"], api_key=tmdb_key)
            else:
                providers_data = await tmdb.get_show_watch_providers(pick["tmdb_id"], api_key=tmdb_key)

            region_providers = providers_data.get("results", {}).get(region, {})
            flatrate = region_providers.get("flatrate", [])
            str_streaming_ids = [str(s) for s in streaming_ids]
            for p in flatrate:
                if str(p.get("provider_id", "")) in str_streaming_ids:
                    sources.append({
                        "type": "streaming",
                        "name": p.get("provider_name"),
                        "logo": f"https://image.tmdb.org/t/p/w45{p['logo_path']}" if p.get("logo_path") else None,
                    })
        except Exception:
            pass

    if pick.get("in_library"):
        if type == "movie":
            cf_conn_q = await db.execute(
                select(MediaServerConnection)
                .join(CollectionFile, CollectionFile.connection_id == MediaServerConnection.id)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .join(Media, Media.id == Collection.media_id)
                .where(
                    Media.tmdb_id == pick["tmdb_id"],
                    Media.media_type == MediaType.movie,
                    Collection.user_id == current_user.id,
                    CollectionFile.connection_id.isnot(None),
                )
                .group_by(MediaServerConnection.id)
            )
        else:
            cf_conn_q = await db.execute(
                select(MediaServerConnection)
                .join(CollectionFile, CollectionFile.connection_id == MediaServerConnection.id)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .join(Media, Media.id == Collection.media_id)
                .join(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    ShowModel.tmdb_id == pick["tmdb_id"],
                    Collection.user_id == current_user.id,
                    CollectionFile.connection_id.isnot(None),
                )
                .group_by(MediaServerConnection.id)
            )
        seen_conn_ids: set[int] = set()
        for c in cf_conn_q.scalars().all():
            if c.id not in seen_conn_ids:
                seen_conn_ids.add(c.id)
                sources.append({"type": c.type, "name": c.name or c.type.title(), "logo": None})

    pick["sources"] = sources
    return pick


from fastapi.responses import FileResponse, RedirectResponse
import jwt
from jwt import PyJWTError
from core.security import ALGORITHM
from core.config import settings

async def verify_image_token(request: Request, db: AsyncSession = Depends(get_db)) -> int | None:
    credentials_exception = HTTPException(
        status_code=401,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    token = None
    auth = request.headers.get("Authorization")
    if auth and auth.startswith("Bearer "):
        token = auth.split(" ")[1]
    else:
        token = request.query_params.get("token")
        if not token:
            cookie_str = request.headers.get("Cookie") or ""
            match = re.search(r"(?:^|;\s*)token=([^;]+)", cookie_str)
            if match:
                token = urllib.parse.unquote(match.group(1))

    if not token:
        # Poster/backdrop images carry no per-user data (just a TMDB path), so
        # once the admin opts into anonymous browsing, letting those pages
        # load images without a session is safe too.
        gs = await _get_global_settings(db)
        if gs and gs.enable_logged_out_navigation:
            return None
        raise credentials_exception

    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        if payload.get("type") == "2fa_pending":
            raise credentials_exception
        user_id: int = int(payload.get("sub"))
        return user_id
    except (PyJWTError, ValueError):
        raise credentials_exception


@router.get("/image/{size}/{path:path}")
async def serve_image(
    size: str,
    path: str,
    db: AsyncSession = Depends(get_db),
    _: int = Depends(verify_image_token),
):
    if not path.startswith("/"):
        path = "/" + path

    from core.image_cache import (
        ALLOWED_SIZES,
        TVDB_SIZE,
        upstream_image_url,
        download_and_cache_image,
        prune_cache_bg,
    )
    upstream = upstream_image_url(size, path)

    # Check settings
    settings_stmt = select(GlobalSettings).where(GlobalSettings.id == 1)
    gs = (await db.execute(settings_stmt)).scalar_one_or_none()

    if not gs or not gs.image_cache_enabled:
        return RedirectResponse(upstream)

    if size != TVDB_SIZE and size not in ALLOWED_SIZES:
        raise HTTPException(status_code=400, detail="Invalid image size")
    if ".." in path:
        raise HTTPException(status_code=400, detail="Invalid image path")

    local_path_str = await download_and_cache_image(db, size, path)
    if not local_path_str:
        return RedirectResponse(upstream)

    # Eviction pruning check in background
    bg_tasks = BackgroundTask(prune_cache_bg, limit_gb=gs.image_cache_limit_gb)

    return FileResponse(
        local_path_str,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
        background=bg_tasks,
    )


_RPDB_PROVIDERS = {"tmdb", "tvdb", "imdb"}
_RPDB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,64}$")


@router.get("/rating-poster/{provider}/{rpdb_id}")
async def serve_rating_poster(
    provider: str,
    rpdb_id: str,
    fallback: str = Query(...),
    db: AsyncSession = Depends(get_db),
    user_id: int | None = Depends(verify_image_token),
):
    """RatingPosterDB rating-overlay poster for a movie/show portrait slot
    (#377). The API key stays server-side - Scrob fetches the RPDB image and
    streams it back, exactly like the TMDB proxy above. Any failure (no key,
    RPDB down, non-image response) falls back to the already-proxied TMDB
    poster the caller passed in `fallback`."""
    # `fallback` is always an internal proxied-poster path built by the
    # frontend's tmdbImageUrl(); never an arbitrary URL.
    if not fallback.startswith("/api/proxy/media/image/") or "\n" in fallback:
        raise HTTPException(status_code=400, detail="Invalid fallback")

    def _to_fallback() -> RedirectResponse:
        return RedirectResponse(
            fallback, status_code=302,
            headers={"Cache-Control": "public, max-age=3600"},
        )

    if provider not in _RPDB_PROVIDERS or not _RPDB_ID_RE.match(rpdb_id):
        return _to_fallback()
    if user_id is None:
        return _to_fallback()

    settings_row = (await db.execute(
        select(UserSettings).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()

    from core.rpdb import normalize_api_key
    try:
        key = normalize_api_key(settings_row.rpdb_api_key) if settings_row else None
    except ValueError:
        key = None
    if not key:
        return _to_fallback()

    url = (
        f"https://api.ratingposterdb.com/{urllib.parse.quote(key, safe='')}"
        f"/{provider}/poster-default/{rpdb_id}.jpg?fallback=true"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            resp = await client.get(url)
    except httpx.HTTPError:
        return _to_fallback()

    content_type = resp.headers.get("content-type", "")
    if resp.status_code != 200 or not content_type.startswith("image/"):
        return _to_fallback()

    return Response(
        content=resp.content,
        media_type=content_type or "image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )

