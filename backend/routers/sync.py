import asyncio
import json
import logging
import re
from typing import Any
from fastapi import APIRouter, Depends, Query, HTTPException, BackgroundTasks
from pydantic import BaseModel, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import text, select, update, delete, func, cast, bindparam, DateTime, literal_column, and_, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.dialects.postgresql import insert, JSONB

from db import get_db, engine
from models.media import Media
from models.show import Show
from models.collection import Collection, CollectionFile
from models.users import User, UserSettings
from models.connections import MediaServerConnection
from models.sync import SyncJob, SyncStatus
from models.events import WatchEvent
from models.ratings import Rating, RatingChanges, RatingKey
from models.playback_progress import PlaybackProgress
from models.library_selections import JellyfinLibrarySelection, EmbyLibrarySelection, PlexLibrarySelection, SiloLibrarySelection
from models.plex_pending_push import PlexPendingPush
from models.season_override import ShowSeasonOverride
from models.episode_order import EpisodeOrderMapping
from datetime import datetime, timedelta, timezone
from dateutil import parser
from models.base import MediaType, CollectionSource
from models.global_settings import GlobalSettings
from core import arvio, jellyfin, emby, plex, nuvio, silo, stremio, tmdb
from core.scrobble_threshold import reached_threshold, scrobble_threshold_for, TAIL_PROGRESS_THRESHOLD
from core.jellyfin import get_jellyfin_tmdb_id
import core.trakt as trakt_client
from core.enrichment import enrich_media, is_unmapped_tvdb_episode, create_media_safely, enrich_media_safely, apply_media_change_safely, enrich_episode_from_tvdb
from core.identity import coerce_id, link_show_ids
from core.episode_order import to_simkl_positions
from core.episode_order import (
    ensure_episode_order_mapping,
    load_tvdb_episode_id_positions,
    reconcile_divergent_episode_media,
)
from core.image_cache import pre_cache_all_collected_bg
from core.translations import get_user_metadata_language
from core.rewatch import record_rewatch_progress, get_active_rewatches_for_shows
from core.push_state import MISS, RATING, WATCHED, PushState, plan_push, season_miss_key, season_rating_key
from core.plex_progress import ProgressPushResult, push_progress_to_plex
from core.watch_dedup import dedup_window_from_settings, get_dedup_window_minutes, find_duplicate_watch_event, is_duplicate_watch_time, load_existing_watch_times
from core.native_watchlist import get_or_create_watchlist, get_watchlist, load_watchlist_keys, watchlist_lock
from core.watchlist_reconcile import compute_new_baseline, compute_pull_only_baseline, media_key, plan_watchlist_reconcile
from models.rewatch import ShowRewatch, RewatchProgress

from dependencies import get_current_user, get_current_user_or_api_key
from core.timeutil import utcnow
logger = logging.getLogger("uvicorn.error")



class SyncCancelled(Exception):
    """Raised internally to unwind a background sync loop once its SyncJob has been cancelled."""


async def _raise_if_cancelled(db: AsyncSession, job_id: int | None) -> None:
    """Re-read a job's status from the DB and raise SyncCancelled if the user cancelled it.

    Background sync loops run in their own DB session, separate from the one the
    cancel endpoint commits to, so cancellation can only be observed by polling —
    call this at natural checkpoints (per page/batch/item) inside long-running loops.
    """
    if job_id is None:
        return
    result = await db.execute(select(SyncJob.status).where(SyncJob.id == job_id))
    status = result.scalar_one_or_none()
    if status == SyncStatus.cancelled:
        raise SyncCancelled()


async def _mark_job_running_unless_cancelled(db: AsyncSession, job_id: int, **values) -> bool:
    """Every _run_*_sync entry point's first write flips its SyncJob from
    pending to running. Since they all share one _sync_semaphore (only one
    sync at a time across the whole instance), a job can sit pending for a
    while queued behind another one - long enough for the user to cancel it
    before it ever starts. Without the WHERE status=pending guard here, that
    first write would unconditionally stamp the row back to running,
    silently reviving a job the user already cancelled while it was queued
    (confirmed live: cancel-while-queued left a job stuck running with a
    stale "Cancelled by user" error_message next to it).

    Returns False - and leaves the row untouched - when the job was already
    cancelled by the time this runs; callers must return immediately rather
    than proceed. `values` are the same extra columns (current_step,
    processed_items, etc.) each call site already reset at job start.
    """
    result = await db.execute(
        update(SyncJob)
        .where(SyncJob.id == job_id, SyncJob.status == SyncStatus.pending)
        .values(status=SyncStatus.running, **values)
        .returning(SyncJob.id)
    )
    await db.commit()
    return result.scalar_one_or_none() is not None


async def _get_effective_tmdb_key(db: AsyncSession, user_settings: UserSettings | None) -> str | None:
    if user_settings and user_settings.tmdb_api_key:
        return user_settings.tmdb_api_key
    gs_result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = gs_result.scalar_one_or_none()
    return gs.tmdb_api_key if gs else None

router = APIRouter()

# Global semaphore — at most one sync running at a time across all users
_sync_semaphore = asyncio.Semaphore(1)
_stremio_push_locks: dict[int, asyncio.Lock] = {}
# One reconcile at a time per Plex connection - the pull job, the scheduled
# push and manual pushes all run independently and share no other lock.
_plex_watchlist_locks: dict[int, asyncio.Lock] = {}


BATCH_SIZE = 500
TMDB_CONCURRENCY = 5  # Max concurrent TMDB requests
# asyncpg hard limit is 32767 parameters per query; stay well under it
_MAX_IN_PARAMS = 30_000

# sync_jobs.error_message is varchar(1000).
_MAX_ERROR_MESSAGE = 1000


def _short_error(exc: BaseException | str) -> str:
    """Fit a failure into sync_jobs.error_message so recording it cannot itself fail.

    An over-long value makes the UPDATE that marks the job failed raise
    StringDataRightTruncationError, which leaves the row in 'running' forever - the job
    shows in the UI as a sync that started and then hung, with no error to explain it.
    asyncpg's parameter-limit error is the one that triggers this in practice: its
    message embeds the entire bind list, so it runs to tens of kilobytes.
    """
    text = str(exc)
    if len(text) <= _MAX_ERROR_MESSAGE:
        return text
    return text[: _MAX_ERROR_MESSAGE - 1] + "\u2026"
_MEDIA_BROWSER_ITEM_SOURCES = (
    CollectionSource.jellyfin,
    CollectionSource.emby,
    CollectionSource.nuvio,
    CollectionSource.stremio,
    CollectionSource.arvio,
    CollectionSource.silo,
)


async def _select_in_chunks(db: AsyncSession, stmt_builder, ids: list):
    """Execute a select statement using chunked IN clauses to avoid the 32767-parameter limit.
    stmt_builder(chunk) should return a SQLAlchemy select() statement for that chunk of IDs.
    Returns a flat list of all rows."""
    results = []
    for i in range(0, len(ids), _MAX_IN_PARAMS):
        chunk = ids[i : i + _MAX_IN_PARAMS]
        res = await db.execute(stmt_builder(chunk))
        results.extend(res.scalars().all())
    return results


async def _latest_watched_at(db: AsyncSession, user_id: int, media_ids: list) -> dict:
    """Latest known completed watch date per media, chunked to avoid the 32767-parameter
    limit. An unknown-dated (None) play never masks an actual known date for the same
    media — only returned when it's the only play on record."""
    watched_at_by_media: dict[int, datetime | None] = {}
    for i in range(0, len(media_ids), _MAX_IN_PARAMS):
        chunk = media_ids[i : i + _MAX_IN_PARAMS]
        result = await db.execute(
            select(WatchEvent.media_id, WatchEvent.watched_at)
            .where(
                WatchEvent.user_id == user_id,
                WatchEvent.media_id.in_(chunk),
                WatchEvent.completed == True,
            )
            .order_by(WatchEvent.watched_at.desc().nulls_last())
        )
        for media_id, watched_at in result.all():
            watched_at_by_media.setdefault(media_id, watched_at)
    return watched_at_by_media


async def _resolve_tmdb_season_ids(
    media_by_id: dict[int, Media],
    rating_keys: set[RatingKey],
    api_key: str | None,
) -> dict[RatingKey, int]:
    """Resolve TMDB season resource IDs for season rating operations."""
    season_keys = {
        key
        for key in rating_keys
        if key[1] is not None
        and (media := media_by_id.get(key[0]))
        and media.media_type == MediaType.series
        and media.tmdb_id
    }
    if not season_keys:
        return {}

    resolved: dict[RatingKey, int] = {}
    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def resolve(key: RatingKey) -> None:
        media = media_by_id[key[0]]
        async with semaphore:
            try:
                season = await tmdb.get_season(
                    media.tmdb_id,
                    key[1],
                    api_key=api_key,
                )
            except Exception as exc:
                logger.warning(
                    "Could not resolve TMDB season ID for show=%s season=%s: %s",
                    media.tmdb_id,
                    key[1],
                    exc,
                )
                return
        season_tmdb_id = season.get("id")
        if season_tmdb_id:
            resolved[key] = int(season_tmdb_id)

    await asyncio.gather(*(resolve(key) for key in season_keys))
    return resolved


async def _get_or_create_series_rating_media(
    db: AsyncSession,
    tmdb_id: int,
    title: str,
    api_key: str | None,
) -> Media:
    result = await db.execute(
        select(Media).where(
            Media.tmdb_id == tmdb_id,
            Media.media_type == MediaType.series,
        )
    )
    media = result.scalars().first()
    if media:
        return media
    media, _created = await create_media_safely(db, tmdb_id, MediaType.series, title=title)
    await enrich_media(media, api_key=api_key)
    return media


def extract_watch_state(item: dict, source: CollectionSource) -> dict:
    state = {"completed": False, "last_played": None, "play_count": 0, "user_rating": None}

    if source in _MEDIA_BROWSER_ITEM_SOURCES:
        user_data = item.get("UserData", {})
        state["completed"] = user_data.get("Played", False)
        state["play_count"] = user_data.get("PlayCount", 1 if state["completed"] else 0)
        lp = user_data.get("LastPlayedDate")
        if lp:
            dt = parser.isoparse(lp)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            state["last_played"] = dt
        r = user_data.get("Rating")
        if r is not None:
            state["user_rating"] = float(r)
    else:  # Plex
        state["play_count"] = int(item.get("viewCount", 0))
        state["completed"] = state["play_count"] > 0
        lp = item.get("lastViewedAt")
        if lp:
            state["last_played"] = datetime.fromtimestamp(lp, tz=timezone.utc).replace(tzinfo=None)
        r = item.get("userRating")
        if r is not None:
            state["user_rating"] = float(r)

    return state


def provider_added_at(item: dict, source: CollectionSource) -> datetime | None:
    """When the media server added this item to its library, as naive UTC.

    Returns None when the source has no such concept or the value is missing
    or unparseable, in which case the caller leaves the column on its server
    default. Sources are matched explicitly rather than through
    _MEDIA_BROWSER_ITEM_SOURCES: Nuvio and Stremio items are synthesized with
    a fixed key set and carry no date, and matching them here would only wait
    for a key rename to start feeding in something wrong."""
    if source is CollectionSource.plex:
        raw = item.get("addedAt")
        if raw is None:
            return None
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    if source in (CollectionSource.jellyfin, CollectionSource.emby, CollectionSource.arvio, CollectionSource.silo):
        raw = item.get("DateCreated")
        if not raw:
            return None
        try:
            dt = parser.isoparse(raw)
        except (TypeError, ValueError):
            return None
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt

    if source is CollectionSource.nuvio:
        # Nuvio's library RPC stamps every item with its own add time (epoch
        # ms); _normalize_nuvio_item forwards it under this key (#244).
        return _nuvio_datetime(item.get("NuvioAddedAt"))

    return None


def collection_added_at_heal_stmt():
    """Lower Collection.added_at towards the provider's date, in SQL.

    LEAST is deliberate. Taking the minimum in Python would go wrong in three
    ways: a multi-episode file expands into several items sharing one
    collection, so last-write-wins could raise the value; a preloaded snapshot
    goes stale after the first batch commit; and a concurrent webhook could
    interleave. Doing it in the database makes the write monotonic and
    idempotent, so a run that dies half way just leaves the rest for the next
    one."""
    table = Collection.__table__
    return (
        update(table)
        .where(table.c.id == bindparam("b_id"))
        .values(added_at=func.least(table.c.added_at, bindparam("b_added", type_=DateTime)))
    )


def is_fresh_rewatch_play(
    already_recorded: bool,
    media_type: MediaType,
    show_id: int | None,
    media_id: int,
    active_rewatches_by_show_id: dict,
    rewatch_progressed_media_ids: set,
    last_played,
) -> bool:
    """A full-library sync must not skip an episode just because it already
    has watch history - that's true of almost every rewatch by definition.
    But it also can't treat every "watched" flag as a fresh play, since
    Plex/Jellyfin/Emby's played flag stays true forever once set - so this
    only counts a play as belonging to the active rewatch if it hasn't been
    counted for that cycle yet AND the server's own last-played date is on
    or after the rewatch's start."""
    if not already_recorded or media_type != MediaType.episode or show_id is None:
        return False
    active_rewatch = active_rewatches_by_show_id.get(show_id)
    return bool(
        active_rewatch
        and media_id not in rewatch_progressed_media_ids
        and last_played
        and last_played >= active_rewatch.started_at
    )


def extract_jellyfin_quality(item: dict) -> dict:
    from core.jellyfin import extract_quality
    quality = extract_quality(item.get("MediaStreams", []))
    quality["file_path"] = item.get("Path")
    return quality


def _apply_default_episode_order_bg(user_id: int, new_media_ids: set[int]) -> None:
    """Put the shows this sync just added on the user's default episode order.
    A no-op unless that default is a non-aired order - see routers/shows.py."""
    from routers.shows import apply_default_episode_order_to_new_shows

    asyncio.create_task(apply_default_episode_order_to_new_shows(user_id, set(new_media_ids)))


async def sync_shows_batch(
    series_tmdb_map: dict,  # source_series_id → tmdb_id
    db: AsyncSession,
    api_key: str = None,
) -> tuple[dict, dict]:
    """
    Fetch and insert all shows in parallel (up to TMDB_CONCURRENCY concurrent requests).
    Returns (show_map: source_id→show.id, show_id_to_tmdb: show.id→series_tmdb_id).
    """
    all_tmdb_ids = list({tid for tid in series_tmdb_map.values() if tid})

    # Bulk load already-known shows (chunked to stay under asyncpg's 32767-param limit)
    existing_shows: dict[int, Show] = {}
    if all_tmdb_ids:
        shows_loaded = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)),
            all_tmdb_ids,
        )
        for s in shows_loaded:
            existing_shows[s.tmdb_id] = s

    missing = [tid for tid in all_tmdb_ids if tid not in existing_shows]

    # Also re-fetch active shows so new seasons added to TMDB appear without a manual refresh.
    ACTIVE_STATUSES = {"Returning Series", "In Production", "Planned"}
    stale = [
        tid for tid in all_tmdb_ids
        if tid in existing_shows and existing_shows[tid].status in ACTIVE_STATUSES
    ]
    to_fetch = list({*missing, *stale})
    print(f"    {len(existing_shows)} shows in DB, fetching {len(missing)} new + {len(stale)} active from TMDB...")

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)
    fetched: dict[int, dict] = {}

    async def fetch_show(tmdb_id: int):
        async with semaphore:
            try:
                fetched[tmdb_id] = await tmdb.get_show(tmdb_id, api_key=api_key)
            except Exception as e:
                print(f"  Failed to fetch show tmdb={tmdb_id}: {e}")

    if to_fetch:
        await asyncio.gather(*[fetch_show(tid) for tid in to_fetch])

    if fetched:
        # Persist TMDB's TVDB cross-reference on the row (step 1 of
        # docs/tvdb-first-class-plan.md). shows.tvdb_id is unique, so only
        # claim ids no other show holds and that exactly one fetched show
        # wants; the rest are left for link_show_ids to sort out later.
        wanted_tvdb: dict[int, int] = {}
        tvdb_claims: dict[int, int] = {}
        for tmdb_id, d in fetched.items():
            ext_tvdb = coerce_id((d.get("external_ids") or {}).get("tvdb_id"))
            if ext_tvdb:
                wanted_tvdb.setdefault(ext_tvdb, tmdb_id)
                tvdb_claims[ext_tvdb] = tvdb_claims.get(ext_tvdb, 0) + 1
        dup_tvdb = {t for t, n in tvdb_claims.items() if n > 1}
        taken_tvdb: dict[int, int | None] = {}
        if wanted_tvdb:
            taken_rows = await _select_in_chunks(
                db,
                lambda chunk: select(Show).where(Show.tvdb_id.in_(chunk)),
                list(wanted_tvdb.keys()),
            )
            taken_tvdb = {s.tvdb_id: s.tmdb_id for s in taken_rows}

        def _claimable_tvdb_id(tmdb_id: int, d: dict) -> int | None:
            ext_tvdb = coerce_id((d.get("external_ids") or {}).get("tvdb_id"))
            if not ext_tvdb or ext_tvdb in dup_tvdb:
                return None
            if ext_tvdb in taken_tvdb and taken_tvdb[ext_tvdb] != tmdb_id:
                return None
            return ext_tvdb

        values = []
        for tmdb_id, d in fetched.items():
            values.append({
                "tmdb_id": tmdb_id,
                "tvdb_id": _claimable_tvdb_id(tmdb_id, d),
                "title": d.get("name"),
                "original_title": d.get("original_name"),
                "overview": d.get("overview"),
                "poster_path": tmdb.poster_url(d.get("poster_path")),
                "backdrop_path": tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
                "tmdb_rating": d.get("vote_average"),
                "status": d.get("status"),
                "tagline": d.get("tagline"),
                "first_air_date": d.get("first_air_date"),
                "last_air_date": d.get("last_air_date"),
                "tmdb_data": {
                    "genres": [g["name"] for g in d.get("genres", [])],
                    "external_ids": d.get("external_ids", {}),
                    "original_language": d.get("original_language"),
                    "seasons": [
                        {
                            "season_number": s["season_number"],
                            "poster_path": tmdb.poster_url(s.get("poster_path")),
                            "episode_count": s["episode_count"],
                            "name": s["name"],
                            "overview": s.get("overview"),
                            "air_date": s.get("air_date"),
                        }
                        for s in d.get("seasons", [])
                    ],
                },
            })

        # Show has 12 value columns; 32767 / 12 = 2730 rows max per statement.
        # Use BATCH_SIZE (500) to stay well under the asyncpg 32767-parameter limit.
        update_cols = [k for k in values[0].keys() if k not in ("tmdb_id", "tvdb_id")]
        for i in range(0, len(values), BATCH_SIZE):
            chunk = values[i : i + BATCH_SIZE]
            stmt = insert(Show).values(chunk)
            set_ = {k: getattr(stmt.excluded, k) for k in update_cols}
            # Fill a missing tvdb_id on an existing row, never clear or
            # replace one already there.
            set_["tvdb_id"] = func.coalesce(Show.__table__.c.tvdb_id, stmt.excluded.tvdb_id)
            stmt = stmt.on_conflict_do_update(
                index_elements=["tmdb_id"],
                set_=set_,
            )
            stmt = stmt.returning(Show)
            res = await db.execute(stmt)
            for s in res.scalars().all():
                existing_shows[s.tmdb_id] = s

    show_map: dict[str, int] = {}
    show_id_to_tmdb: dict[int, int] = {}
    for source_id, tmdb_id in series_tmdb_map.items():
        show = existing_shows.get(tmdb_id)
        if show:
            show_map[str(source_id)] = show.id
            show_id_to_tmdb[show.id] = show.tmdb_id

    return show_map, show_id_to_tmdb


async def batch_enrich_items(
    db: AsyncSession,
    items: list[tuple],  # (Media, series_tmdb_id | None)
    api_key: str = None,
    show_title_map: dict[int, str] | None = None,
    user_id: int | None = None,
    prune_absent: bool = False,
) -> list[dict]:
    """
    Parallel enrichment for newly created media.
    With prune_absent (non-collection syncs, e.g. Nuvio watched/progress): an
    episode TMDB confirms doesn't exist on a TMDB-canonical show in the user's
    TMDB aired order gets no TVDB fallback and its unreferenced stub is deleted
    rather than left as a ghost row (#581).
    Episodes: one TMDB /season/{n} call per unique season (3865 calls vs 45k).
    Movies: parallel /movie/{id} calls.
    Returns a list of warning dicts for seasons/items that couldn't be enriched.
    """
    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)
    if show_title_map is None:
        show_title_map = {}

    movies = [m for (m, _) in items if m.media_type == MediaType.movie]
    episodes = [(m, stid) for (m, stid) in items if m.media_type == MediaType.episode and stid]

    # ── Movies: parallel enrichment ──────────────────────────────────────────
    async def enrich_movie(media: Media):
        async with semaphore:
            await enrich_media(media, api_key=api_key)

    if movies:
        await asyncio.gather(*[enrich_movie(m) for m in movies], return_exceptions=True)

    from core import tvdb as tvdb_client

    # ── Episodes: one TMDB call per unique (series, season) ──────────────────
    season_to_eps: dict[tuple, list[Media]] = {}
    for media, stid in episodes:
        if media.season_number is not None:
            season_to_eps.setdefault((stid, media.season_number), []).append(media)

    season_data: dict[tuple, dict[int, dict]] = {}
    failed_season_keys: set[tuple] = set()

    async def fetch_season(stid: int, sn: int):
        async with semaphore:
            try:
                d = await tmdb.get_season(stid, sn, api_key=api_key)
                season_data[(stid, sn)] = {ep["episode_number"]: ep for ep in d.get("episodes", [])}
            except Exception as e:
                print(f"  Failed to fetch show={stid} season={sn}: {e}")
                season_data[(stid, sn)] = {}
                failed_season_keys.add((stid, sn))

    if season_to_eps:
        print(f"    Fetching {len(season_to_eps)} seasons from TMDB...")
        await asyncio.gather(
            *[fetch_season(stid, sn) for (stid, sn) in season_to_eps],
            return_exceptions=True,
        )

    # Some shows have season/episode numbering that only lines up under TVDB,
    # not TMDB (#162, #186) - resolve TVDB data for any (show, season) with at
    # least one episode TMDB didn't have, for shows that have a TVDB match.
    tvdb_season_data: dict[tuple, dict[int, dict]] = {}
    seasons_missing_episodes = {
        (stid, sn) for (stid, sn), ep_list in season_to_eps.items()
        if any(m.episode_number not in season_data.get((stid, sn), {}) for m in ep_list)
    }
    if user_id and seasons_missing_episodes:
        needing_tvdb_stids = {stid for (stid, sn) in seasons_missing_episodes}
        shows_result = await db.execute(
            select(Show.tmdb_id, Show.tvdb_id).where(
                Show.tmdb_id.in_(needing_tvdb_stids), Show.tvdb_id.isnot(None)
            )
        )
        tvdb_id_by_stid = {row[0]: row[1] for row in shows_result.all()}
        if tvdb_id_by_stid:
            from routers.shows import get_user_tvdb_key

            tvdb_api_key = await get_user_tvdb_key(db, user_id)
            if tvdb_api_key:
                tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, user_id))

                async def fetch_tvdb_season(stid: int, sn: int, tvdb_id: int):
                    async with semaphore:
                        try:
                            raw_eps = await tvdb_client.get_series_episodes(tvdb_id, sn, tvdb_api_key, language=tvdb_lang)
                            tvdb_season_data[(stid, sn)] = {e.get("number"): e for e in raw_eps}
                        except Exception:
                            tvdb_season_data[(stid, sn)] = {}

                await asyncio.gather(
                    *[
                        fetch_tvdb_season(stid, sn, tvdb_id_by_stid[stid])
                        for (stid, sn) in seasons_missing_episodes
                        if stid in tvdb_id_by_stid
                    ],
                    return_exceptions=True,
                )

    def apply_ep_data(media: Media, ep: dict) -> None:
        media.tmdb_id = ep.get("id") or media.tmdb_id
        media.title = ep.get("name") or media.title
        media.overview = ep.get("overview")
        media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
        media.release_date = ep.get("air_date")
        media.tmdb_rating = ep.get("vote_average")
        media.runtime = ep.get("runtime") or media.runtime  # see #169
        media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

    async def apply_tvdb_ep_data(media: Media, raw_ep: dict) -> None:
        await enrich_episode_from_tvdb(media, tvdb_client.format_episode(raw_ep))

    prune_stids: set[int] = set()
    if prune_absent and user_id:
        from core.episode_order import resolve_order_key, is_aired_order
        canon_res = await db.execute(
            select(Show.tmdb_id).where(
                Show.tmdb_id.in_({stid for (stid, _) in season_to_eps}),
                Show.canonical_source != "tvdb",
            )
        )
        for (stid,) in canon_res.all():
            if is_aired_order(await resolve_order_key(db, user_id, stid)):
                prune_stids.add(stid)

    # A TVDB-canonical show's numbers are TVDB positions, so the TMDB episode at
    # the same number says nothing about where TMDB has this one.
    tvdb_canonical_stids: set[int] = set()
    if season_to_eps:
        tvdb_res = await db.execute(
            select(Show.tmdb_id).where(
                Show.tmdb_id.in_({stid for (stid, _) in season_to_eps}),
                Show.canonical_source == "tvdb",
            )
        )
        tvdb_canonical_stids = {stid for (stid,) in tvdb_res.all()}

    ghost_stubs: list[Media] = []
    tvdb_resolved_season_keys: set[tuple] = set()
    for (stid, sn), ep_list in season_to_eps.items():
        ep_map = season_data.get((stid, sn), {})
        tvdb_ep_map = tvdb_season_data.get((stid, sn), {})
        for media in ep_list:
            ep = ep_map.get(media.episode_number)
            if ep:
                await apply_media_change_safely(
                    db, media, lambda media=media, ep=ep: apply_ep_data(media, ep),
                    position_is_authoritative=stid not in tvdb_canonical_stids,
                )
                continue
            if (
                stid in prune_stids
                and (stid, sn) not in failed_season_keys
                and media.tmdb_id is None
            ):
                mapped = await db.scalar(
                    select(EpisodeOrderMapping.id).where(
                        EpisodeOrderMapping.series_tmdb_id == stid,
                        EpisodeOrderMapping.tvdb_season_number == sn,
                        EpisodeOrderMapping.tvdb_episode_number == media.episode_number,
                    ).limit(1)
                )
                if mapped is None:
                    ghost_stubs.append(media)
                    continue
            tvdb_ep = tvdb_ep_map.get(media.episode_number)
            if tvdb_ep:
                await apply_media_change_safely(
                    db, media, lambda media=media, tvdb_ep=tvdb_ep: apply_tvdb_ep_data(media, tvdb_ep)
                )
                tvdb_resolved_season_keys.add((stid, sn))

    if ghost_stubs:
        from core.enrichment import unreferenced_media_ids
        stub_ids = await unreferenced_media_ids(db, [m.id for m in ghost_stubs])
        if stub_ids:
            await db.execute(delete(Media).where(Media.id.in_(stub_ids)))

    # Build per-season warning entries (one entry per still-failed season) -
    # a season fully recovered via TVDB doesn't need to warn the user.
    warnings: list[dict] = []
    for (stid, sn) in sorted(failed_season_keys - tvdb_resolved_season_keys):
        warnings.append({
            "show": show_title_map.get(stid, f"TMDB show #{stid}"),
            "tmdb_id": stid,
            "season": sn,
            "affected_episodes": len(season_to_eps.get((stid, sn), [])),
            "reason": "Season not found on TMDB — the show may be split into separate series on TMDB",
        })

    return warnings


def _nuvio_profile_id(conn: MediaServerConnection) -> int:
    return nuvio.parse_profile_id(conn.server_user_id)


def _nuvio_imdb_id(entity: Media | Show | None) -> str | None:
    if entity is None:
        return None
    data = entity.tmdb_data or {}
    value = data.get("imdb_id") or (data.get("external_ids") or {}).get("imdb_id")
    imdb_id = str(value or "").strip()
    return imdb_id if imdb_id.startswith("tt") and imdb_id[2:].isdigit() else None


async def _ensure_nuvio_imdb_ids(
    media_rows: list[Media],
    shows_by_id: dict[int, Show],
    api_key: str | None,
    shows_by_tmdb: dict[int, Show] | None = None,
) -> None:
    shows_by_tmdb = shows_by_tmdb or {}
    if not api_key:
        return

    targets: dict[tuple[str, int], Media | Show] = {}
    for media in media_rows:
        if media.media_type == MediaType.episode:
            show = shows_by_id.get(media.show_id)
            if show and show.tmdb_id and not _nuvio_imdb_id(show):
                targets[("tv", show.tmdb_id)] = show
        elif media.tmdb_id:
            entity: Media | Show = (
                shows_by_tmdb.get(media.tmdb_id)
                if media.media_type == MediaType.series
                else media
            ) or media
            if _nuvio_imdb_id(entity):
                continue
            target_type = "movie" if media.media_type == MediaType.movie else "tv"
            targets[(target_type, media.tmdb_id)] = entity
    if not targets:
        return

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def fetch_imdb_id(target_type: str, tmdb_id: int, entity: Media | Show) -> None:
        async with semaphore:
            try:
                external_ids = await tmdb.get_external_ids(tmdb_id, target_type, api_key=api_key)
            except Exception as exc:
                logger.warning(
                    "Failed to resolve outbound Nuvio IMDb ID for TMDB %s (%s): %s",
                    tmdb_id,
                    target_type,
                    exc,
                )
                return
        imdb_id = str(external_ids.get("imdb_id") or "").strip()
        if not (imdb_id.startswith("tt") and imdb_id[2:].isdigit()):
            return
        tmdb_data = dict(entity.tmdb_data or {})
        stored_external_ids = dict(tmdb_data.get("external_ids") or {})
        stored_external_ids["imdb_id"] = imdb_id
        tmdb_data["external_ids"] = stored_external_ids
        entity.tmdb_data = tmdb_data

    await asyncio.gather(
        *[
            fetch_imdb_id(target_type, tmdb_id, entity)
            for (target_type, tmdb_id), entity in targets.items()
        ]
    )
    logger.info("Resolved %s outbound Nuvio IMDb identifiers through TMDB", len(targets))
def _nuvio_library_content_id(media: Media, show: Show | None = None) -> str | None:
    return _nuvio_imdb_id(show or media)


def _nuvio_genres(entity: Media | Show) -> list[str]:
    raw_genres = (entity.tmdb_data or {}).get("genres") or []
    genres: list[str] = []
    for genre in raw_genres:
        name = genre.get("name") if isinstance(genre, dict) else genre
        if name:
            genres.append(str(name))
    return genres


def _nuvio_library_item(
    media: Media,
    added_at: datetime,
    show: Show | None = None,
) -> dict | None:
    content_id = _nuvio_library_content_id(media, show)
    if not content_id:
        return None
    entity: Media | Show = show or media
    added = added_at if added_at.tzinfo else added_at.replace(tzinfo=timezone.utc)
    release_date = (
        entity.first_air_date
        if isinstance(entity, Show)
        else entity.release_date
    )
    return {
        "content_id": content_id,
        "content_type": "movie" if media.media_type == MediaType.movie else "series",
        "name": media.title if media.media_type == MediaType.series else entity.title,
        "poster": entity.poster_path,
        "poster_shape": "poster",
        "background": entity.backdrop_path,
        "description": entity.overview,
        "release_info": str(release_date or "")[:4] or None,
        "imdb_rating": entity.tmdb_rating,
        "genres": _nuvio_genres(entity),
        "added_at": int(added.timestamp() * 1000),
    }


async def _build_nuvio_library_items(
    db: AsyncSession,
    user_id: int,
    api_key: str | None = None,
) -> list[dict]:
    result = await db.execute(
        select(Collection.added_at, Media)
        .join(Media, Media.id == Collection.media_id)
        .where(Collection.user_id == user_id)
        .order_by(Collection.added_at, Collection.id)
    )
    rows = result.all()
    show_ids = {
        media.show_id
        for _, media in rows
        if media.media_type == MediaType.episode and media.show_id is not None
    }
    series_tmdb_ids = {
        media.tmdb_id
        for _, media in rows
        if media.media_type == MediaType.series and media.tmdb_id is not None
    }
    shows_by_id: dict[int, Show] = {}
    shows_by_tmdb: dict[int, Show] = {}
    if show_ids:
        shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {show.id: show for show in shows}
    if series_tmdb_ids:
        series_shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)),
            list(series_tmdb_ids),
        )
        shows_by_tmdb = {
            show.tmdb_id: show
            for show in series_shows
            if show.tmdb_id is not None
        }
    await _ensure_nuvio_imdb_ids(
        [media for _, media in rows],
        shows_by_id,
        api_key,
        shows_by_tmdb,
    )

    items_by_content_id: dict[str, dict] = {}
    for added_at, media in rows:
        show = (
            shows_by_id.get(media.show_id)
            if media.media_type == MediaType.episode
            else shows_by_tmdb.get(media.tmdb_id)
        )
        item = _nuvio_library_item(media, added_at, show)
        if item:
            items_by_content_id.setdefault(item["content_id"], item)
    return list(items_by_content_id.values())


async def _push_nuvio_library_delta(
    db: AsyncSession,
    conn: MediaServerConnection,
    current_items: list[dict],
    changed_content_ids: set[str],
) -> bool:
    items_by_id = {item["content_id"]: item for item in current_items}
    additions = [
        items_by_id[content_id]
        for content_id in changed_content_ids
        if content_id in items_by_id
    ]
    removals = changed_content_ids - items_by_id.keys()

    async def _persist_refresh(session: nuvio.NuvioSession) -> None:
        conn.token = session.refresh_token
        await db.commit()

    async with nuvio.connection_lock(conn.id):
        # See core/nuvio.py's connection_lock docstring - conn may have been
        # loaded before another request already rotated this single-use
        # refresh token while this one waited.
        await db.refresh(conn)
        await nuvio.merge_library(
            conn.url,
            conn.token,
            _nuvio_profile_id(conn),
            additions=additions,
            removed_content_ids=set(removals),
            on_refresh=_persist_refresh,
            api_key=conn.app_key,
        )
    return True




def _nuvio_watched_item(
    media: Media,
    watched_at: datetime | None,
    show: Show | None = None,
    *,
    include_unknown_date: bool = False,
) -> dict | None:
    if watched_at is None:
        if not include_unknown_date:
            # Nuvio cannot represent an unknown date. Stremio can still merge
            # the watched state without replacing its last-watched timestamp.
            return None
        watched_epoch_ms = None
    else:
        if watched_at.tzinfo is None:
            watched_at = watched_at.replace(tzinfo=timezone.utc)
        watched_epoch_ms = int(watched_at.timestamp() * 1000)

    if media.media_type == MediaType.movie and (content_id := _nuvio_imdb_id(media)):
        return {
            "content_id": content_id,
            "content_type": "movie",
            "title": media.title,
            "watched_at": watched_epoch_ms,
        }
    if (
        media.media_type == MediaType.episode
        and (content_id := _nuvio_imdb_id(show))
        and media.season_number is not None
        and media.episode_number is not None
    ):
        return {
            "content_id": content_id,
            "content_type": "series",
            "title": media.title,
            "season": media.season_number,
            "episode": media.episode_number,
            "watched_at": watched_epoch_ms,
        }
    if media.media_type == MediaType.series and (content_id := _nuvio_imdb_id(media)):
        return {
            "content_id": content_id,
            "content_type": "series",
            "title": media.title,
            "watched_at": watched_epoch_ms,
        }
    return None


async def _build_nuvio_watched_items(
    db: AsyncSession,
    user_id: int,
    media_ids: set[int] | None = None,
    api_key: str | None = None,
    *,
    include_unknown_dates: bool = False,
) -> list[dict]:
    entries = await _build_nuvio_watched_entries(
        db, user_id, media_ids, api_key, include_unknown_dates=include_unknown_dates
    )
    return [item for _, item in entries]


async def _build_nuvio_watched_entries(
    db: AsyncSession,
    user_id: int,
    media_ids: set[int] | None = None,
    api_key: str | None = None,
    *,
    include_unknown_dates: bool = False,
) -> list[tuple[int, dict]]:
    """(media_id, nuvio watched item) pairs - the id lets a scheduled push
    remember which items it already sent (#421)."""
    event_query = (
        select(WatchEvent.media_id, WatchEvent.watched_at)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed == True)
        .order_by(WatchEvent.watched_at.desc().nulls_last())
    )
    if media_ids is not None:
        if not media_ids:
            return []
        event_query = event_query.where(WatchEvent.media_id.in_(media_ids))
    event_result = await db.execute(event_query)
    latest_watched_at: dict[int, datetime | None] = {}
    for media_id, watched_at in event_result.all():
        latest_watched_at.setdefault(media_id, watched_at)
    if not latest_watched_at:
        return []

    media_rows = await _select_in_chunks(
        db,
        lambda chunk: select(Media).where(Media.id.in_(chunk)),
        list(latest_watched_at),
    )
    show_ids = {media.show_id for media in media_rows if media.show_id is not None}
    shows_by_id: dict[int, Show] = {}
    if show_ids:
        shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {show.id: show for show in shows}

    await _ensure_nuvio_imdb_ids(media_rows, shows_by_id, api_key)
    entries: list[tuple[int, dict]] = []
    for media in media_rows:
        item = _nuvio_watched_item(
            media,
            latest_watched_at[media.id],
            shows_by_id.get(media.show_id),
            include_unknown_date=include_unknown_dates,
        )
        if item:
            entries.append((media.id, item))
    return entries


def _nuvio_progress_item(
    progress: PlaybackProgress,
    media: Media,
    show: Show | None = None,
) -> dict | None:
    try:
        progress_seconds = max(0, int(progress.progress_seconds))
        progress_percent = float(progress.progress_percent)
    except (TypeError, ValueError):
        return None
    if progress_seconds <= 0 or progress_percent <= 0:
        return None

    position_ms = progress_seconds * 1000
    if media.runtime and media.runtime > 0:
        duration_ms = media.runtime * 60_000
    else:
        duration_ms = round(position_ms / max(min(progress_percent, 1.0), 0.01))
    duration_ms = max(position_ms, duration_ms)

    updated_at = progress.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    last_watched = int(updated_at.timestamp() * 1000)

    if media.media_type == MediaType.movie and (content_id := _nuvio_imdb_id(media)):
        return {
            "content_id": content_id,
            "content_type": "movie",
            "video_id": content_id,
            "position": position_ms,
            "duration": duration_ms,
            "last_watched": last_watched,
        }
    if (
        media.media_type == MediaType.episode
        and (content_id := _nuvio_imdb_id(show))
        and media.season_number is not None
        and media.episode_number is not None
    ):
        return {
            "content_id": content_id,
            "content_type": "series",
            "video_id": f"{content_id}:{media.season_number}:{media.episode_number}",
            "season": media.season_number,
            "episode": media.episode_number,
            "position": position_ms,
            "duration": duration_ms,
            "last_watched": last_watched,
        }
    return None


async def _build_nuvio_progress_items(
    db: AsyncSession,
    user_id: int,
    api_key: str | None = None,
) -> list[dict]:
    result = await db.execute(
        select(PlaybackProgress, Media)
        .join(Media, Media.id == PlaybackProgress.media_id)
        .where(PlaybackProgress.user_id == user_id)
        .order_by(Media.id)
    )
    rows = result.all()
    show_ids = {
        media.show_id
        for _, media in rows
        if media.media_type == MediaType.episode and media.show_id is not None
    }
    shows_by_id: dict[int, Show] = {}
    if show_ids:
        shows_result = await db.execute(select(Show).where(Show.id.in_(show_ids)))
        shows_by_id = {show.id: show for show in shows_result.scalars().all()}
    await _ensure_nuvio_imdb_ids([media for _, media in rows], shows_by_id, api_key)

    items: list[dict] = []
    for progress, media in rows:
        item = _nuvio_progress_item(progress, media, shows_by_id.get(media.show_id))
        if item:
            items.append(item)
    return items


async def _fan_out_changes_to_other_connections(
    db: AsyncSession,
    user_id: int,
    exclude_connection_id: int | None,
    new_watched_ids: set[int],
    new_ratings: RatingChanges,
    settings: "UserSettings | None" = None,
    exclude_cloud_source: CollectionSource | None = None,
    removed_ratings: set[RatingKey] | None = None,
    new_collected_ids: set[int] | None = None,
    removed_collected_ids: set[int] | None = None,
) -> None:
    """Push an inbound sync delta to every enabled media server and cloud target.

    ``exclude_connection_id`` prevents media-server echo. ``exclude_cloud_source``
    prevents a cloud pull from writing the same delta back to its source.
    """
    removed_ratings = removed_ratings or set()
    new_collected_ids = new_collected_ids or set()
    removed_collected_ids = removed_collected_ids or set()
    if not new_watched_ids and not new_ratings and not removed_ratings and not new_collected_ids and not removed_collected_ids:
        return

    from routers.webhooks import mark_pushed_watched

    all_changed_ids = (
        set(new_watched_ids)
        | {media_id for media_id, _ in new_ratings}
        | {media_id for media_id, _ in removed_ratings}
        | new_collected_ids
        | removed_collected_ids
    )
    media_items = await _select_in_chunks(
        db,
        lambda chunk: select(Media).where(Media.id.in_(chunk)),
        list(all_changed_ids),
    )
    media_by_id: dict[int, Media] = {media.id: media for media in media_items}

    # Load parent shows for episode media — needed by both Trakt and MDBList fan-out
    # to identify episodes (which have no meaningful standalone tmdb id on either API).
    show_ids = {m.show_id for m in media_items if m.show_id}
    shows_by_id: dict[int, "Show"] = {}
    if show_ids:
        shows_list = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {s.id: s for s in shows_list}

    # ── Media server fan-out ─────────────────────────────────────────────────
    conns_filter = [MediaServerConnection.user_id == user_id]
    if exclude_connection_id is not None:
        conns_filter.append(MediaServerConnection.id != exclude_connection_id)
    other_conns_result = await db.execute(
        select(MediaServerConnection).where(*conns_filter)
    )
    other_conns = other_conns_result.scalars().all()
    push_candidates = [
        conn
        for conn in other_conns
        if getattr(conn, "push_collection", False) or conn.push_watched or conn.push_ratings or conn.push_playback
    ]

    push_tasks = []
    server_rating_changes = {key: 0.0 for key in removed_ratings}
    server_rating_changes.update(new_ratings)

    if push_candidates:
        # Chunk the IN clause to stay under asyncpg's 32767-parameter limit.
        # A large first-time sync can produce tens of thousands of changed IDs.
        # Keyed by connection_id, not source type - a ratingKey/item ID is only
        # valid on the specific server it was read from, and a user can have
        # several connections of the same type (e.g. two Plex servers). Rows
        # with no connection_id (pre-migration data for an ambiguous multi-
        # connection user) are skipped rather than risk pushing to the wrong
        # server; they'll get one after their next sync.
        source_ids_map: dict[tuple[int, int], list[str]] = {}
        all_changed_list = list(all_changed_ids)
        for i in range(0, len(all_changed_list), _MAX_IN_PARAMS):
            chunk = all_changed_list[i : i + _MAX_IN_PARAMS]
            files_result = await db.execute(
                select(CollectionFile.source_id, CollectionFile.connection_id, Collection.media_id)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .where(
                    Collection.user_id == user_id,
                    Collection.media_id.in_(chunk),
                    CollectionFile.source_id.isnot(None),
                    CollectionFile.connection_id.isnot(None),
                )
            )
            for source_id, connection_id, media_id in files_result.all():
                source_ids_map.setdefault((connection_id, media_id), []).append(source_id)

        import httpx as _httpx
        sem = asyncio.Semaphore(20)

        async def _guarded(coro):
            async with sem:
                return await coro

        nuvio_watched_items: list[dict] | None = None
        has_nuvio_collection_target = any(
            conn.type == "nuvio" and conn.push_collection
            for conn in push_candidates
        )
        nuvio_api_key = (
            await _get_effective_tmdb_key(db, settings)
            if any(
                conn.type == "nuvio" and (conn.push_watched or conn.push_collection)
                for conn in push_candidates
            )
            else None
        )
        stremio_api_key = (
            await _get_effective_tmdb_key(db, settings)
            if any(conn.type == "stremio" for conn in push_candidates)
            else None
        )
        collection_changed_ids = new_collected_ids | removed_collected_ids
        collection_shows_by_tmdb: dict[int, Show] = {}
        if has_nuvio_collection_target:
            collection_series_tmdb_ids = {
                media.tmdb_id
                for media_id in collection_changed_ids
                if (media := media_by_id.get(media_id))
                if media.media_type == MediaType.series and media.tmdb_id is not None
            }
            if collection_series_tmdb_ids:
                collection_shows = await _select_in_chunks(
                    db,
                    lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)),
                    list(collection_series_tmdb_ids),
                )
                collection_shows_by_tmdb = {
                    show.tmdb_id: show
                    for show in collection_shows
                    if show.tmdb_id is not None
                }
            await _ensure_nuvio_imdb_ids(
                [
                    media
                    for media_id in collection_changed_ids
                    if (media := media_by_id.get(media_id))
                ],
                shows_by_id,
                nuvio_api_key,
                collection_shows_by_tmdb,
            )
        nuvio_changed_content_ids = {
            content_id
            for media_id in collection_changed_ids
            if (media := media_by_id.get(media_id))
            if (
                content_id := _nuvio_library_content_id(
                    media,
                    (
                        shows_by_id.get(media.show_id)
                        if media.media_type == MediaType.episode
                        else collection_shows_by_tmdb.get(media.tmdb_id)
                    ),
                )
            )
        }
        nuvio_library_items = (
            await _build_nuvio_library_items(db, user_id, api_key=nuvio_api_key)
            if nuvio_changed_content_ids
            and has_nuvio_collection_target
            else []
        )

        async def _push_to_nuvio(conn: MediaServerConnection, items: list[dict]) -> bool:
            async def _persist_refresh(session: nuvio.NuvioSession) -> None:
                conn.token = session.refresh_token
                await db.commit()

            async with nuvio.connection_lock(conn.id):
                # See core/nuvio.py's connection_lock docstring - conn may
                # have been loaded before another request already rotated
                # this single-use refresh token while this one waited.
                await db.refresh(conn)
                await nuvio.push_watched_items(
                    conn.url,
                    conn.token,
                    _nuvio_profile_id(conn),
                    items,
                    on_refresh=_persist_refresh,
                    api_key=conn.app_key,
                )
            return True

        watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids)) if new_watched_ids else {}

        for conn in push_candidates:
            if conn.type == "stremio":
                try:
                    await _push_stremio_connection(
                        db,
                        conn,
                        user_id,
                        api_key=stremio_api_key,
                        changed_media_ids=all_changed_ids,
                    )
                except Exception:
                    logger.exception(
                        "Stremio fan-out failed for connection %s",
                        conn.id,
                    )
                continue
            if conn.type == "nuvio":
                if conn.push_watched:
                    if nuvio_watched_items is None:
                        nuvio_watched_items = await _build_nuvio_watched_items(
                            db,
                            user_id,
                            new_watched_ids,
                            api_key=nuvio_api_key,
                        )
                    if nuvio_watched_items:
                        push_tasks.append(_guarded(_push_to_nuvio(conn, nuvio_watched_items)))
                if conn.push_collection and nuvio_changed_content_ids:
                    push_tasks.append(
                        _guarded(
                            _push_nuvio_library_delta(
                                db,
                                conn,
                                nuvio_library_items,
                                nuvio_changed_content_ids,
                            )
                        )
                    )
                continue
            if conn.push_watched:
                for mid in new_watched_ids:
                    for sid in source_ids_map.get((conn.id, mid), []):
                        if conn.type == "plex":
                            push_tasks.append(_guarded(_push_plex_watched_and_record(conn, sid, user_id, mid)))
                        elif conn.type == "jellyfin":
                            # Registered before the call, not inside it - Jellyfin/Emby's
                            # UserDataSaved webhook can echo this back fast enough that a
                            # post-await registration would already be too late (#247/#251).
                            mark_pushed_watched(user_id, mid)
                            push_tasks.append(_guarded(jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, played_at=watched_at_by_media.get(mid))))
                        elif conn.type == "emby":
                            mark_pushed_watched(user_id, mid)
                            push_tasks.append(_guarded(emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, played_at=watched_at_by_media.get(mid))))
                        elif conn.type == "silo":
                            mark_pushed_watched(user_id, mid)
                            push_tasks.append(_guarded(silo.mark_watched(conn.url, conn.token, conn.server_user_id, sid)))
            if conn.push_ratings:
                for (mid, season_number), rating in server_rating_changes.items():
                    media = media_by_id.get(mid)
                    if season_number is not None:
                        if conn.type == "plex" and media and media.tmdb_id:
                            async def _set_plex_season_rating(
                                target_conn: MediaServerConnection = conn,
                                target_media: Media = media,
                                target_season: int = season_number,
                                target_rating: float = rating,
                            ) -> bool:
                                rating_key = await plex.resolve_season_rating_key(
                                    target_conn.url,
                                    target_conn.token,
                                    target_media.tmdb_id,
                                    target_season,
                                )
                                if not rating_key:
                                    return False
                                return await plex.set_rating(
                                    target_conn.url,
                                    target_conn.token,
                                    rating_key,
                                    target_rating,
                                )

                            push_tasks.append(_guarded(_set_plex_season_rating()))
                        continue
                    for sid in source_ids_map.get((conn.id, mid), []):
                        if conn.type == "plex":
                            push_tasks.append(_guarded(plex.set_rating(conn.url, conn.token, sid, rating)))
                        elif conn.type == "jellyfin":
                            push_tasks.append(_guarded(jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating)))
                        elif conn.type == "emby":
                            push_tasks.append(_guarded(emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating)))
                        elif conn.type == "silo" and media.media_type != MediaType.episode:
                            # Silo has no episode ratings.
                            push_tasks.append(_guarded(silo.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating)))

    season_tmdb_ids: dict[RatingKey, int] = {}
    # ── Trakt fan-out ────────────────────────────────────────────────────────
    push_trakt_watched = settings and exclude_cloud_source != CollectionSource.trakt and settings.trakt_push_watched and settings.trakt_access_token and settings.trakt_client_id
    push_trakt_ratings = settings and exclude_cloud_source != CollectionSource.trakt and settings.trakt_push_ratings and settings.trakt_access_token and settings.trakt_client_id
    push_trakt_collection = settings and exclude_cloud_source != CollectionSource.trakt and settings.trakt_push_collection and settings.trakt_access_token and settings.trakt_client_id

    if (push_trakt_watched or push_trakt_ratings or push_trakt_collection) and all_changed_ids:
        # Validate / refresh the token before the fan-out (own session - this
        # runs amid concurrently-gathered push tasks). Skipping this let the
        # token expire unnoticed and stall Trakt pushes for days (#326). On
        # failure, disable every Trakt sub-push below.
        from routers.trakt import ensure_valid_trakt_token_for_user
        try:
            trakt_access_token = await ensure_valid_trakt_token_for_user(user_id)
        except Exception as exc:  # best-effort fan-out - don't fail the whole sync
            logger.warning("Skipping Trakt fan-out for user %s: %s", user_id, exc)
            trakt_access_token = None
            push_trakt_watched = push_trakt_ratings = push_trakt_collection = False

        trakt_history_movies: list[tuple[int, datetime | None]] = []
        trakt_history_episodes: list[tuple[int, int, int, datetime | None]] = []
        if push_trakt_watched:
            trakt_watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids))
            for mid in new_watched_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                watched_at = trakt_watched_at_by_media.get(mid)
                if media.media_type == MediaType.movie:
                    trakt_history_movies.append((media.tmdb_id, watched_at))
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        trakt_history_episodes.append((show.tmdb_id, media.season_number, media.episode_number, watched_at))

        if trakt_history_movies or trakt_history_episodes:
            push_tasks.append(trakt_client.add_to_history_batch(
                settings.trakt_client_id, trakt_access_token,
                trakt_history_movies, trakt_history_episodes,
            ))

        if push_trakt_collection:
            trakt_collection_add_movies: list[int] = []
            trakt_collection_add_episodes: list[tuple[int, int, int]] = []
            for mid in new_collected_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                if media.media_type == MediaType.movie:
                    trakt_collection_add_movies.append(media.tmdb_id)
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        trakt_collection_add_episodes.append((show.tmdb_id, media.season_number, media.episode_number))

            if trakt_collection_add_movies or trakt_collection_add_episodes:
                push_tasks.append(trakt_client.add_to_collection_batch(
                    settings.trakt_client_id, trakt_access_token,
                    trakt_collection_add_movies, trakt_collection_add_episodes,
                ))

            trakt_collection_remove_movies: list[int] = []
            trakt_collection_remove_episodes: list[tuple[int, int, int]] = []
            for mid in removed_collected_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                if media.media_type == MediaType.movie:
                    trakt_collection_remove_movies.append(media.tmdb_id)
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        trakt_collection_remove_episodes.append((show.tmdb_id, media.season_number, media.episode_number))

            if trakt_collection_remove_movies or trakt_collection_remove_episodes:
                push_tasks.append(trakt_client.remove_from_collection_batch(
                    settings.trakt_client_id, trakt_access_token,
                    trakt_collection_remove_movies, trakt_collection_remove_episodes,
                ))

        trakt_movie_ratings: list[tuple[int, float]] = []
        trakt_show_ratings: list[tuple[int, float]] = []
        trakt_season_ratings: list[tuple[int, float]] = []
        if push_trakt_ratings:
            all_rating_keys = set(new_ratings) | removed_ratings
            season_tmdb_ids = await _resolve_tmdb_season_ids(
                media_by_id,
                all_rating_keys,
                await _get_effective_tmdb_key(db, settings),
            )
            for key, rating in new_ratings.items():
                mid, season_number = key
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                if season_number is not None:
                    if season_tmdb_id := season_tmdb_ids.get(key):
                        trakt_season_ratings.append((season_tmdb_id, rating))
                elif media.media_type == MediaType.movie:
                    trakt_movie_ratings.append((media.tmdb_id, rating))
                elif media.media_type == MediaType.series:
                    trakt_show_ratings.append((media.tmdb_id, rating))

        if trakt_movie_ratings or trakt_show_ratings or trakt_season_ratings:
            push_tasks.append(
                trakt_client.set_ratings_batch(
                    settings.trakt_client_id,
                    trakt_access_token,
                    trakt_movie_ratings,
                    trakt_show_ratings,
                    trakt_season_ratings,
                )
            )

        if push_trakt_ratings:
            removed_trakt_movies: list[int] = []
            removed_trakt_shows: list[int] = []
            removed_trakt_seasons: list[int] = []
            for key in removed_ratings:
                media_id, season_number = key
                media = media_by_id.get(media_id)
                if not media or not media.tmdb_id:
                    continue
                if season_number is not None:
                    if season_tmdb_id := season_tmdb_ids.get(key):
                        removed_trakt_seasons.append(season_tmdb_id)
                elif media.media_type == MediaType.movie:
                    removed_trakt_movies.append(media.tmdb_id)
                elif media.media_type == MediaType.series:
                    removed_trakt_shows.append(media.tmdb_id)
            if removed_trakt_movies or removed_trakt_shows or removed_trakt_seasons:
                push_tasks.append(
                    trakt_client.remove_ratings_batch(
                        settings.trakt_client_id,
                        trakt_access_token,
                        removed_trakt_movies,
                        removed_trakt_shows,
                        removed_trakt_seasons,
                    )
                )

    # ── MDBList fan-out ──────────────────────────────────────────────────────
    push_mdblist_watched = settings and exclude_cloud_source != CollectionSource.mdblist and settings.mdblist_push_watched and settings.mdblist_api_key
    push_mdblist_ratings = settings and exclude_cloud_source != CollectionSource.mdblist and settings.mdblist_push_ratings and settings.mdblist_api_key
    push_mdblist_collection = settings and exclude_cloud_source != CollectionSource.mdblist and settings.mdblist_push_collection and settings.mdblist_api_key

    if (push_mdblist_watched or push_mdblist_ratings or push_mdblist_collection) and all_changed_ids:
        from core import mdblist as mdblist_client
        from routers.mdblist import _empty_payload, _merge_show_entries, _payload_item, _rating_removal_item

        mdblist_media_by_id = media_by_id

        if push_mdblist_watched:
            watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids))

            watched_payload = _empty_payload()
            for media_id in new_watched_ids:
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _payload_item(
                        media,
                        show=shows_by_id.get(media.show_id),
                        watched_at=watched_at_by_media.get(media_id, utcnow()),
                    )
                    if media
                    else None
                )
                if item:
                    watched_payload[item[0]].append(item[1])
            watched_payload["shows"] = _merge_show_entries(watched_payload["shows"])
            push_tasks.append(mdblist_client.push_watched(settings.mdblist_api_key, watched_payload))

        if push_mdblist_collection and new_collected_ids:
            collected_at_result = await db.execute(
                select(Collection.media_id, Collection.added_at).where(
                    Collection.user_id == user_id,
                    Collection.media_id.in_(list(new_collected_ids)),
                )
            )
            collected_at_by_media = {media_id: added_at for media_id, added_at in collected_at_result.all()}

            collection_add_payload = _empty_payload()
            for media_id in new_collected_ids:
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _payload_item(
                        media,
                        show=shows_by_id.get(media.show_id),
                        collected_at=collected_at_by_media.get(media_id, utcnow()),
                    )
                    if media
                    else None
                )
                if item:
                    collection_add_payload[item[0]].append(item[1])
            collection_add_payload["shows"] = _merge_show_entries(collection_add_payload["shows"])
            push_tasks.append(mdblist_client.push_collection(settings.mdblist_api_key, collection_add_payload))

        if push_mdblist_collection and removed_collected_ids:
            collection_remove_payload = _empty_payload()
            for media_id in removed_collected_ids:
                media = mdblist_media_by_id.get(media_id)
                item = _payload_item(media, show=shows_by_id.get(media.show_id)) if media else None
                if item:
                    collection_remove_payload[item[0]].append(item[1])
            collection_remove_payload["shows"] = _merge_show_entries(collection_remove_payload["shows"])
            push_tasks.append(mdblist_client.remove_collection(settings.mdblist_api_key, collection_remove_payload))

        if push_mdblist_ratings and new_ratings:
            rated_media_ids = list({media_id for media_id, _ in new_ratings})
            rated_at_by_key: dict[RatingKey, datetime] = {}
            for i in range(0, len(rated_media_ids), _MAX_IN_PARAMS):
                chunk = rated_media_ids[i : i + _MAX_IN_PARAMS]
                rated_at_result = await db.execute(
                    select(Rating.media_id, Rating.season_number, Rating.rated_at).where(
                        Rating.user_id == user_id,
                        Rating.media_id.in_(chunk),
                        Rating.episode_order.is_(None),
                    )
                )
                rated_at_by_key.update(
                    {
                        (media_id, season_number): rated_at
                        for media_id, season_number, rated_at in rated_at_result.all()
                    }
                )
            ratings_payload = _empty_payload()
            for key, rating in new_ratings.items():
                media_id, season_number = key
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _payload_item(
                        media,
                        show=shows_by_id.get(media.show_id),
                        rating=rating,
                        rated_at=rated_at_by_key.get(key),
                        season_number=season_number,
                    )
                    if media
                    else None
                )
                if item:
                    ratings_payload[item[0]].append(item[1])
            ratings_payload["shows"] = _merge_show_entries(ratings_payload["shows"])
            push_tasks.append(mdblist_client.push_ratings(settings.mdblist_api_key, ratings_payload))

        if push_mdblist_ratings and removed_ratings:
            removed_payload = _empty_payload()
            for media_id, season_number in removed_ratings:
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _rating_removal_item(media, season_number, show=shows_by_id.get(media.show_id))
                    if media
                    else None
                )
                if item:
                    removed_payload[item[0]].append(item[1])
            removed_payload["shows"] = _merge_show_entries(removed_payload["shows"])
            push_tasks.append(
                mdblist_client.remove_ratings(
                    settings.mdblist_api_key,
                    removed_payload,
                )
            )

    # ── Simkl fan-out ────────────────────────────────────────────────────────
    push_simkl_watched = (
        settings
        and exclude_cloud_source != CollectionSource.simkl
        and settings.simkl_push_watched
        and settings.simkl_access_token
        and settings.simkl_client_id
    )
    push_simkl_ratings = (
        settings
        and exclude_cloud_source != CollectionSource.simkl
        and settings.simkl_push_ratings
        and settings.simkl_access_token
        and settings.simkl_client_id
    )
    if push_simkl_watched or push_simkl_ratings:
        from core import simkl as simkl_client

        if push_simkl_watched and new_watched_ids:
            simkl_watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids))
            simkl_episode_pushes: list[tuple[int, int, int, datetime]] = []
            for mid in new_watched_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                # Simkl has no unknown-date representation, and watched_at=None means
                # "stamp as now" on its side - skip rather than fabricate a date.
                watched_at = simkl_watched_at_by_media.get(mid)
                if watched_at is None:
                    continue
                if media.media_type == MediaType.movie:
                    push_tasks.append(
                        simkl_client.add_movie_to_history(
                            settings.simkl_client_id, settings.simkl_access_token, media.tmdb_id, watched_at,
                        )
                    )
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        simkl_episode_pushes.append((show.tmdb_id, media.season_number, media.episode_number, watched_at))
            # Simkl indexes episodes by TVDB's layout, so send the TVDB
            # coordinates Scrob has mapped (#453), looked up in one batch.
            simkl_positions = await to_simkl_positions(
                db, [(show_id, season, episode) for show_id, season, episode, _ in simkl_episode_pushes]
            )
            for (show_id, season, episode), (_, _, _, watched_at) in zip(simkl_positions, simkl_episode_pushes):
                push_tasks.append(
                    simkl_client.add_episode_to_history(
                        settings.simkl_client_id, settings.simkl_access_token,
                        show_id, season, episode, watched_at,
                    )
                )

        # Simkl has no "rated but not watched" state: rating an item that isn't
        # already in one of its lists auto-files it as watched (today's date), and
        # removing that watched status removes the rating right along with it — so
        # there's no way to represent "rated, never watched" on Simkl. Only push
        # ratings for items scrob also considers watched (independent of whether
        # settings.simkl_push_watched is on, since local watch history can predate
        # or be unrelated to this run's watched-push setting).
        media_ids_with_watch_event: set[int] = set()
        shows_with_watched_episode: set[int] = set()
        if push_simkl_ratings and new_ratings:
            rated_movie_ids = {
                media_id
                for (media_id, season_number) in new_ratings
                if season_number is None and (m := media_by_id.get(media_id)) and m.media_type == MediaType.movie
            }
            if rated_movie_ids:
                watch_check_result = await db.execute(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == user_id,
                        WatchEvent.completed == True,  # Simkl would file a started title as watched
                        WatchEvent.media_id.in_(list(rated_movie_ids)),
                    ).distinct()
                )
                media_ids_with_watch_event = {row[0] for row in watch_check_result.all()}

            rated_show_tmdb_ids = {
                m.tmdb_id
                for (media_id, season_number) in new_ratings
                if season_number is None and (m := media_by_id.get(media_id)) and m.media_type == MediaType.series and m.tmdb_id
            }
            if rated_show_tmdb_ids:
                watched_show_result = await db.execute(
                    select(Show.tmdb_id)
                    .join(Media, Media.show_id == Show.id)
                    .join(WatchEvent, WatchEvent.media_id == Media.id)
                    .where(WatchEvent.user_id == user_id, WatchEvent.completed == True,
                           Show.tmdb_id.in_(rated_show_tmdb_ids))
                    .distinct()
                )
                shows_with_watched_episode = {row[0] for row in watched_show_result.all()}

        for key, rating in new_ratings.items():
            media_id, season_number = key
            if season_number is not None:
                continue
            media = media_by_id.get(media_id)
            if not media or not media.tmdb_id:
                continue
            if media.media_type == MediaType.movie:
                if media_id not in media_ids_with_watch_event:
                    continue
                push_tasks.append(
                    simkl_client.set_movie_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                        rating,
                    )
                )
            elif media.media_type == MediaType.series:
                if media.tmdb_id not in shows_with_watched_episode:
                    continue
                push_tasks.append(
                    simkl_client.set_show_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                        rating,
                    )
                )
        for media_id, season_number in removed_ratings:
            if season_number is not None:
                continue
            media = media_by_id.get(media_id)
            if not media or not media.tmdb_id:
                continue
            if media.media_type == MediaType.movie:
                push_tasks.append(
                    simkl_client.remove_movie_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                    )
                )
            elif media.media_type == MediaType.series:
                push_tasks.append(
                    simkl_client.remove_show_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                    )
                )

    # ── WeTrakr fan-out ─────────────────────────────────────────────────────
    push_wetrakr = bool(
        settings
        and exclude_cloud_source != CollectionSource.wetrakr
        and getattr(settings, "wetrakr_access_token", None)
        and (getattr(settings, "wetrakr_push_watched", False) or getattr(settings, "wetrakr_push_ratings", False))
    )
    if push_wetrakr:
        from routers.wetrakr import push_live_changes as wetrakr_push_live
        wetrakr_watched_at = await _latest_watched_at(db, user_id, list(new_watched_ids)) if new_watched_ids else {}
        # A sync-detected watch is a title newly marked watched, never a
        # confirmed rewatch, so allow_rewatch stays false.
        push_tasks.append(wetrakr_push_live(
            user_id,
            new_watched_ids,
            wetrakr_watched_at,
            {mid: rating for (mid, season), rating in new_ratings.items() if season is None},
        ))

    # ── Bingebase fan-out ───────────────────────────────────────────────────
    push_bingebase_watched = (
        settings
        and exclude_cloud_source != CollectionSource.bingebase
        and getattr(settings, "bingebase_push_watched", False)
        and getattr(settings, "bingebase_webhook_url", None)
    )
    if push_bingebase_watched and new_watched_ids:
        from routers.webhooks import _maybe_bingebase_scrobble
        for media_id in new_watched_ids:
            media = media_by_id.get(media_id)
            if media:
                push_tasks.append(_maybe_bingebase_scrobble(settings, media, "stop", 1.0, db=db))

    if push_tasks:
        target_count = len(push_candidates)
        target_count += 1 if (push_trakt_watched or push_trakt_ratings) else 0
        target_count += 1 if (push_mdblist_watched or push_mdblist_ratings) else 0
        target_count += 1 if (push_simkl_watched or push_simkl_ratings) else 0
        target_count += 1 if push_bingebase_watched else 0
        target_count += 1 if push_wetrakr else 0
        print(f"  Fanning out {len(push_tasks)} changes to {target_count} other connection(s)...")
        # Chunked rather than one giant gather() — a large one-time import can
        # produce thousands of individual per-item media-server push tasks (Plex/
        # Jellyfin/Emby have no bulk "mark watched" endpoint), and creating that
        # many pending asyncio tasks at once degrades responsiveness for the whole
        # process, not just this request. The per-item concurrency is still capped
        # by each task's own semaphore (see _guarded above); this only bounds how
        # many tasks are queued into the event loop at once.
        FAN_OUT_CHUNK_SIZE = 200
        failed = 0
        for i in range(0, len(push_tasks), FAN_OUT_CHUNK_SIZE):
            chunk = push_tasks[i:i + FAN_OUT_CHUNK_SIZE]
            results = await asyncio.gather(*chunk, return_exceptions=True)
            failed += sum(1 for r in results if isinstance(r, Exception))
        if failed:
            print(f"  {failed}/{len(push_tasks)} fan-out push tasks failed (non-fatal)")
    if any(conn.type in ("nuvio", "stremio") for conn in push_candidates):
        await db.commit()


# Safety circuit breaker for _remove_stale_collection_files: a full scan that
# comes back empty/truncated (transient API hiccup, a library mid-rescan on
# the media server, a stale library-selection filter) never raises - the
# fetch helpers only raise on actual HTTP errors - so it would otherwise look
# indistinguishable from "the user deleted everything". Refuse to prune when
# most of an existing collection would vanish in one pass; a real deletion of
# that size is vanishingly rare, a bad scan is not.
_STALE_REMOVAL_MIN_EXISTING = 10
_STALE_REMOVAL_MAX_FRACTION = 0.5


async def _remove_stale_collection_files(
    db: AsyncSession,
    user_id: int,
    source: CollectionSource,
    connection_id: int,
    seen_source_ids: set[str],
) -> set[int]:
    """After a full library scan, prunes CollectionFiles for this connection
    whose source_id wasn't seen this run - i.e. it's no longer on the media
    server (see #139: deleting a title in Plex/Jellyfin/Emby never removed it
    from the collection, since sync only ever added/updated). Only safe to
    call when the scan covered the connection's entire selected library, or
    everything not scanned this pass looks "deleted" and gets pruned too."""
    result = await db.execute(
        select(CollectionFile, Collection.media_id)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .where(
            Collection.user_id == user_id,
            CollectionFile.source == source,
            CollectionFile.connection_id == connection_id,
        )
    )
    rows = result.all()
    stale = [(cf, media_id) for cf, media_id in rows if cf.source_id not in seen_source_ids]

    if len(rows) >= _STALE_REMOVAL_MIN_EXISTING and len(stale) / len(rows) > _STALE_REMOVAL_MAX_FRACTION:
        logger.warning(
            "Refusing to prune %d/%d %s collection files for connection %s (user %s) - "
            "this looks like a bad/partial scan rather than real deletions on the server; "
            "skipping stale-collection cleanup for this sync run.",
            len(stale), len(rows), source.value, connection_id, user_id,
        )
        return set()

    removed_media_ids: set[int] = set()
    for collection_file, media_id in stale:
        collection_id = collection_file.collection_id
        await db.delete(collection_file)
        await db.flush()
        remaining = await db.execute(
            select(func.count(CollectionFile.id)).where(
                CollectionFile.collection_id == collection_id
            )
        )
        if remaining.scalar_one() == 0:
            collection = await db.get(Collection, collection_id)
            if collection:
                await db.delete(collection)
                removed_media_ids.add(media_id)
    return removed_media_ids


def _expand_multi_episode_items(items: list, media_type: MediaType, source: CollectionSource) -> list:
    """Jellyfin/Emby can represent multiple episodes muxed into one video file as
    a single library item, exposing the span via IndexNumber..IndexNumberEnd (e.g.
    a cartoon with two episodes per file). sync_items is built around one file ==
    one episode, so expand a combined item into one shallow copy per episode number
    in the range - each copy still points at the same underlying source_id/file, so
    they all end up as separate CollectionFiles on that one Jellyfin item (see #138:
    previously only the first episode of a combined file was ever collected)."""
    if media_type != MediaType.episode or source not in _MEDIA_BROWSER_ITEM_SOURCES:
        return items
    expanded = []
    for item in items:
        start = item.get("IndexNumber")
        end = item.get("IndexNumberEnd")
        if start is not None and end is not None and end > start:
            for ep in range(start, end + 1):
                copy = dict(item)
                copy["IndexNumber"] = ep
                if ep != start:
                    # The item's ProviderIds are the FIRST episode's episode-level
                    # ids. Left on the extra copies they resolve to that same
                    # Media row, so the file is inserted twice for one collection
                    # entry and trips uq_collection_file_source (#525). Drop them
                    # so the extra episodes resolve by show + season + number.
                    copy["ProviderIds"] = {}
                expanded.append(copy)
        else:
            expanded.append(item)
    return expanded


def _sync_row_count(items: list, media_type: MediaType, source: CollectionSource) -> int:
    """Number of rows sync_items will process - and count into the job's
    processed_items - for these items. Can be larger than len(items) when combined
    Jellyfin/Emby files get expanded, so pull jobs must size their total_items
    with this, or a library with combined files finishes above 100%."""
    return len(_expand_multi_episode_items(items, media_type, source))


def _episode_tvdb_id(item: dict, source: CollectionSource) -> int | None:
    """Return an episode-level TVDB id that is safe for canonicalisation.

    Jellyfin/Emby expose this explicitly in ProviderIds. Modern Plex items use
    a direct ``tvdb://<episode id>`` Guid. Legacy Plex/HAMA GUIDs instead embed
    the *series* id followed by a season/episode path, so they must not be fed
    into an episode-id mapping lookup.
    """
    if source in _MEDIA_BROWSER_ITEM_SOURCES:
        if item.get("IndexNumberEnd") is not None:
            return None
        return jellyfin.get_jellyfin_tvdb_id(item.get("ProviderIds") or {})
    if source is CollectionSource.plex:
        for guid in item.get("Guid") or []:
            raw = str(guid.get("id") or "") if isinstance(guid, dict) else ""
            match = re.fullmatch(r"tvdb://(\d+)(?:\?.*)?", raw, flags=re.IGNORECASE)
            if match:
                return int(match.group(1))
    return None


def _canonical_episode_position(
    item: dict,
    source: CollectionSource,
    series_tmdb_id: int | None,
    positions: dict[tuple[int, int], tuple[int, int]],
) -> tuple[int, int] | None:
    """Return an item's canonical TMDB position from its exact TVDB episode id.

    A server's season/episode numbers follow whichever metadata provider it
    uses, so they are never assumed to be TVDB's. Only an exact episode-id
    match against an EpisodeOrderMapping row counts.
    """
    if not series_tmdb_id:
        return None
    tvdb_id = _episode_tvdb_id(item, source)
    return positions.get((series_tmdb_id, tvdb_id)) if tvdb_id else None


def _episode_parent_source_id(item: dict, source: CollectionSource) -> str:
    raw = (
        item.get("grandparentRatingKey")
        if source is CollectionSource.plex
        else item.get("SeriesId")
    )
    return str(raw) if raw is not None else ""


async def _load_episode_tvdb_positions(
    db: AsyncSession,
    items: list,
    source: CollectionSource,
    show_map: dict,
    show_id_to_tmdb: dict,
    user_id: int,
    tmdb_api_key: str | None,
) -> dict[tuple[int, int], tuple[int, int]]:
    """Load exact TVDB-id translations, building missing Plex mappings once.

    Jellyfin/Emby mapping creation is handled by their webhook/order flows.
    Plex bulk sync previously only consumed raw season/episode coordinates and
    therefore created divergent twins before a user opened the order picker.
    Direct Plex TVDB episode GUIDs give enough identity to safely build and
    cache the same mapping without changing the user's display-order setting.
    """
    ids_by_series: dict[int, set[int]] = {}
    for item in items:
        # Plex items carrying their own TMDB episode id already resolve through
        # media_by_tmdb; mapping those too would turn every ordinary first sync
        # into an unnecessary full-show TVDB mapping job.
        if source is CollectionSource.plex and plex.extract_tmdb_id(item.get("Guid") or []):
            continue
        local_show_id = show_map.get(_episode_parent_source_id(item, source))
        series_tmdb_id = show_id_to_tmdb.get(local_show_id)
        tvdb_episode_id = _episode_tvdb_id(item, source)
        if series_tmdb_id and tvdb_episode_id:
            ids_by_series.setdefault(series_tmdb_id, set()).add(tvdb_episode_id)
    if not ids_by_series:
        return {}

    series_ids = sorted(ids_by_series)
    item_tvdb_ids = sorted({eid for ids in ids_by_series.values() for eid in ids})
    positions = await load_tvdb_episode_id_positions(db, series_ids, item_tvdb_ids)
    if source is not CollectionSource.plex or not tmdb_api_key:
        return positions

    missing_series = {
        series_tmdb_id
        for series_tmdb_id, episode_ids in ids_by_series.items()
        if any((series_tmdb_id, episode_id) not in positions for episode_id in episode_ids)
    }
    if not missing_series:
        return positions

    from routers.shows import get_user_tvdb_key

    tvdb_api_key = await get_user_tvdb_key(db, user_id)
    if not tvdb_api_key:
        return positions

    mapped_result = await db.execute(
        select(EpisodeOrderMapping.series_tmdb_id)
        .where(EpisodeOrderMapping.series_tmdb_id.in_(missing_series))
        .distinct()
    )
    already_mapped_series = set(mapped_result.scalars().all())

    for series_tmdb_id in sorted(missing_series):
        try:
            # A partial/stale mapping needs a refresh; with no rows yet the
            # ordinary ensure path builds it. Keep each show isolated so one
            # provider failure cannot discard mappings built for other shows.
            async with db.begin_nested():
                await ensure_episode_order_mapping(
                    db,
                    series_tmdb_id,
                    tmdb_api_key,
                    tvdb_api_key,
                    force=series_tmdb_id in already_mapped_series,
                )
        except Exception:
            logger.exception(
                "Plex sync could not build TVDB episode mapping for show tmdb_id=%s",
                series_tmdb_id,
            )

    return await load_tvdb_episode_id_positions(db, series_ids, item_tvdb_ids)


async def _fold_divergent_episodes(
    db: AsyncSession,
    items: list,
    source: CollectionSource,
    show_map: dict,
    show_id_to_tmdb: dict,
    tvdb_positions: dict[tuple[int, int], tuple[int, int]],
    media_by_episode: dict,
) -> tuple[bool, list[Media]]:
    """#447: settle divergent twins of translated items before the sync loop. Returns
    (changed, moved_rows): changed is True when any row moved or merged, so the caller
    must reload its lookup maps; moved_rows are the rows repositioned onto a canonical
    slot, which still lack their TMDB data and need enriching."""
    # A divergent twin from before this ran (or from the webhook path) holds the
    # watch history. Where the canonical row exists, fold the twin into it; where
    # it was never created, move the twin itself to the canonical position. Either
    # way this sync then neither duplicates the file nor records the watch twice.
    reconcile_show_ids: set[int] = set()
    moved_rows: list[Media] = []
    for it in items:
        if source is CollectionSource.plex:
            parent_id = it.get("grandparentRatingKey")
            season_number = it.get("parentIndex")
            episode_number = it.get("index")
        else:
            parent_id = it.get("SeriesId")
            season_number = it.get("ParentIndexNumber")
            episode_number = it.get("IndexNumber")
        sid = show_map.get(str(parent_id))
        pos = _canonical_episode_position(
            it, source, show_id_to_tmdb.get(sid), tvdb_positions
        )
        raw = (sid, season_number, episode_number)
        divergent = media_by_episode.get(raw) if pos and sid else None
        if divergent is None:
            continue
        canonical = media_by_episode.get((sid, *pos))
        if canonical is divergent:
            continue
        if canonical is not None:
            reconcile_show_ids.add(sid)
            continue
        # Only a row provably this very episode may be moved: the raw slot can
        # just as well hold a genuinely different TMDB episode. Same identity
        # rule as reconcile_divergent_episode_media (tmdb_id only as the legacy
        # stand-in for a TVDB id when tvdb_id was never set).
        item_tvdb_id = _episode_tvdb_id(it, source)
        row_tvdb_id = divergent.tvdb_id if divergent.tvdb_id is not None else divergent.tmdb_id
        if row_tvdb_id != item_tvdb_id:
            continue
        divergent.season_number, divergent.episode_number = pos
        del media_by_episode[raw]
        media_by_episode[(sid, *pos)] = divergent
        moved_rows.append(divergent)
    if moved_rows:
        await db.flush()
    merged_any = bool(moved_rows)
    for sid in reconcile_show_ids:
        show_row = await db.get(Show, sid)
        if show_row:
            try:
                stats_r = await reconcile_divergent_episode_media(db, show_row)
                merged_any = merged_any or bool(stats_r.get("merged"))
            except Exception:
                logger.exception("Pre-sync episode reconciliation failed for show=%s", sid)
    return merged_any, moved_rows


async def sync_items(
    items: list,
    media_type: MediaType,
    source: CollectionSource,
    db: AsyncSession,
    stats: dict,
    user_id: int,
    job_id: int = None,
    show_map: dict = {},
    api_key: str = None,
    show_id_to_tmdb: dict = {},  # show.id → series tmdb_id, for episode enrichment
    sync_collection: bool = True,
    sync_watched: bool = True,
    sync_ratings: bool = True,
    new_watched_ids: set[int] | None = None,  # accumulated across calls; mutated in-place
    new_ratings: RatingChanges | None = None,  # accumulated across calls; mutated in-place
    new_collected_ids: set[int] | None = None,  # accumulated across calls; mutated in-place
    connection_id: int | None = None,
    ratingkey_to_media_id: dict[str, int] | None = None,  # accumulated across calls; mutated in-place
    seen_source_ids: set[str] | None = None,  # accumulated across calls; every source_id encountered this run, used to prune deletions afterward
    push_back: dict[int, str] | None = None,  # accumulated across calls; media_id → source_id of newly collected items Scrob has watched but the server reports unwatched (#420)
    ignore_unmatched: bool = False,  # skip items with no TMDB match silently instead of storing stubs + warnings (#551, #252)
) -> list[dict]:  # returns warnings
    items = _expand_multi_episode_items(items, media_type, source)
    print(f"  Syncing {len(items)} {media_type.value}s from {source.value}...")

    # The caller sizes the job's total_items (see _sync_row_count for combined
    # Jellyfin/Emby files, #497); processed_items accumulates across calls, so
    # this must not overwrite the total with this call's row count.

    # ── Phase 1: Pre-load existing data (replaces all N+1 queries) ────────────

    # All existing CollectionFiles for this user+source: (source_id, episode_number) →
    # (CollectionFile, media_id, Media). Keyed on episode_number too (None for movies,
    # where it's a no-op) so a multi-episode Jellyfin file - several CollectionFiles
    # sharing one source_id - doesn't collide into a single dict entry (see #138).
    files_q = await db.execute(
        select(CollectionFile, Collection.media_id, Media)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .join(Media, Media.id == Collection.media_id)
        .where(Collection.user_id == user_id, CollectionFile.source == source)
    )
    files_rows = files_q.all()
    existing_files: dict[tuple[str, int | None], tuple[CollectionFile, int, Media]] = {
        (f.source_id, m.episode_number): (f, media_id, m) for f, media_id, m in files_rows
    }
    # (media_id, source) → CollectionFile — to detect webhook-vs-sync source_id mismatches
    files_by_media_source: dict[tuple[int, CollectionSource], CollectionFile] = {
        (media_id, f.source): f for f, media_id, _ in files_rows
    }

    # All existing Collections for this user: media_id → Collection.id
    # Used to attach new CollectionFiles to existing Collections (multi-source items)
    colls_q = await db.execute(
        select(Collection.id, Collection.media_id).where(Collection.user_id == user_id)
    )
    existing_coll_by_media_id: dict[int, int] = {
        media_id: coll_id for coll_id, media_id in colls_q.all()
    }

    # All relevant media, keyed for O(1) lookup
    media_by_episode: dict[tuple, Media] = {}   # (show_id, season, ep) → Media
    media_by_tmdb: dict[tuple, Media] = {}       # (tmdb_id, media_type) → Media

    if media_type == MediaType.episode:
        show_ids = list(set(show_map.values()))
        if show_ids:
            episodes = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(chunk)),
                show_ids,
            )
            for m in episodes:
                media_by_episode[(m.show_id, m.season_number, m.episode_number)] = m
        # Also pre-load orphaned episode rows (show_id=None, created by webhook before first sync)
        # so they can be deduplicated by TMDB ID instead of creating a second row.
        ep_tmdb_ids: set[int] = set()
        for item in items:
            tid = (
                get_jellyfin_tmdb_id(item.get("ProviderIds", {}))
                if source in _MEDIA_BROWSER_ITEM_SOURCES
                else plex.extract_tmdb_id(item.get("Guid", []))
            )
            if tid:
                ep_tmdb_ids.add(tid)
        if ep_tmdb_ids:
            orphans = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(
                    Media.media_type == MediaType.episode,
                    Media.tmdb_id.in_(chunk),
                    Media.show_id.is_(None),
                ),
                list(ep_tmdb_ids),
            )
            for m in orphans:
                media_by_tmdb[(m.tmdb_id, m.media_type)] = m
    else:
        tmdb_ids: set[int] = set()
        for item in items:
            tid = (
                get_jellyfin_tmdb_id(item.get("ProviderIds", {}))
                if source in _MEDIA_BROWSER_ITEM_SOURCES
                else plex.extract_tmdb_id(item.get("Guid", []))
            )
            if tid:
                tmdb_ids.add(tid)
        if tmdb_ids:
            medias = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.media_type == media_type, Media.tmdb_id.in_(chunk)),
                list(tmdb_ids),
            )
            for m in medias:
                media_by_tmdb[(m.tmdb_id, m.media_type)] = m

    # #447/#472: media servers may report TVDB numbering for a show whose TVDB
    # and TMDB layouts diverge. Resolve each item through its episode-level TVDB
    # id so the lookups below land on the canonical row instead of creating a
    # divergent twin on every sync. Plex also builds a missing mapping here;
    # previously that happened only after selecting TVDB order on the show page.
    tvdb_positions: dict[tuple[int, int], tuple[int, int]] = {}
    moved_rows: list[Media] = []
    if media_type == MediaType.episode and show_ids:
        tvdb_positions = await _load_episode_tvdb_positions(
            db, items, source, show_map, show_id_to_tmdb, user_id, api_key
        )

    if tvdb_positions:
        merged_any, moved_rows = await _fold_divergent_episodes(
            db, items, source, show_map, show_id_to_tmdb, tvdb_positions, media_by_episode
        )
        if merged_any:
            await db.commit()
            media_by_episode.clear()
            for m in await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(chunk)),
                show_ids,
            ):
                media_by_episode[(m.show_id, m.season_number, m.episode_number)] = m
            # The CollectionFiles were keyed on the rows' old positions.
            files_q = await db.execute(
                select(CollectionFile, Collection.media_id, Media)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .join(Media, Media.id == Collection.media_id)
                .where(Collection.user_id == user_id, CollectionFile.source == source)
            )
            files_rows = files_q.all()
            existing_files = {(f.source_id, m.episode_number): (f, media_id, m) for f, media_id, m in files_rows}
            files_by_media_source = {(media_id, f.source): f for f, media_id, _ in files_rows}
            colls_q = await db.execute(
                select(Collection.id, Collection.media_id).where(Collection.user_id == user_id)
            )
            existing_coll_by_media_id = {media_id: coll_id for coll_id, media_id in colls_q.all()}

    # Reverse lookup: media.id → Media object (for healing unenriched items in skipped branch)
    media_by_id: dict[int, Media] = {m.id: m for _, _, m in files_rows}
    for m in list(media_by_episode.values()) + list(media_by_tmdb.values()):
        media_by_id[m.id] = m

    # Existing watch event media_ids (only need the int, not the ORM object).
    # existing_completed is the narrower set that actually finished (#253) -
    # Jellyfin/Emby can report PlayCount > 0 with Played still False (started
    # but not yet past their own played-threshold), which already_recorded
    # alone would treat as "nothing to do" forever, even once the server
    # later reports the real completion.
    we_res = await db.execute(select(WatchEvent.media_id, WatchEvent.completed).where(WatchEvent.user_id == user_id))
    we_rows = we_res.all()
    existing_watched: set[int] = {row[0] for row in we_rows}
    existing_completed: set[int] = {row[0] for row in we_rows if row[1]}

    # Rewatch-aware watched dedup: a show mid-rewatch must not skip an episode
    # just because raw history already has it (it always will - that's the
    # point of a rewatch) - it needs to check that rewatch's own progress
    # instead. A play only counts as fresh if the server's own last-played
    # date is after the rewatch started, since Plex/Jellyfin/Emby's "watched"
    # flag stays true forever once set, so every sync would otherwise look
    # like a fresh play for every episode.
    active_rewatches_by_show_id: dict[int, ShowRewatch] = {}
    rewatch_progressed_media_ids: set[int] = set()
    if media_type == MediaType.episode and show_ids:
        active_rewatches_by_show_id = await get_active_rewatches_for_shows(db, user_id, show_ids)
        if active_rewatches_by_show_id:
            progress_q = await db.execute(
                select(RewatchProgress.media_id).where(
                    RewatchProgress.rewatch_id.in_([r.id for r in active_rewatches_by_show_id.values()])
                )
            )
            rewatch_progressed_media_ids = {row[0] for row in progress_q.all()}

    # Existing ratings: media_id → Rating
    rat_res = await db.execute(
        select(Rating).where(
            Rating.user_id == user_id,
            Rating.season_number.is_(None),
            Rating.episode_order.is_(None),
        )
    )
    existing_ratings: dict[int, Rating] = {r.media_id: r for r in rat_res.scalars()}

    # ── Phase 2: Main sync loop (no N+1 queries, savepoints for error isolation) ──
    new_media_for_enrichment: list[tuple] = []  # (Media, series_tmdb_id | None)
    # Rows moved onto their canonical slot above: fill in the TMDB data (and tmdb_id)
    # they never had, exactly like a newly created episode.
    new_media_for_enrichment.extend((m, show_id_to_tmdb.get(m.show_id)) for m in moved_rows)
    skipped_warnings: list[dict] = []

    # collection_id → earliest add-date seen this run, applied in batches so a
    # large library costs one statement per batch rather than one per item.
    collection_heals: dict[int, datetime] = {}

    async def flush_collection_heals() -> None:
        if not collection_heals:
            return
        await db.execute(
            collection_added_at_heal_stmt(),
            [{"b_id": cid, "b_added": dt} for cid, dt in collection_heals.items()],
        )
        collection_heals.clear()

    for i, item in enumerate(items):
        new_media: Media | None = None
        try:
            async with db.begin_nested():
                if source in _MEDIA_BROWSER_ITEM_SOURCES:
                    source_id = str(item.get("Id"))
                    quality = item["Quality"] if source is CollectionSource.silo else extract_jellyfin_quality(item)
                    tmdb_id = get_jellyfin_tmdb_id(item.get("ProviderIds", {}))
                    parent_id = item.get("SeriesId")
                    name = item.get("Name")
                    season_num = item.get("ParentIndexNumber")
                    episode_num = item.get("IndexNumber")
                    if tvdb_positions:
                        canonical_pos = _canonical_episode_position(
                            item, source,
                            show_id_to_tmdb.get(show_map.get(str(parent_id))),
                            tvdb_positions,
                        )
                        if canonical_pos:
                            season_num, episode_num = canonical_pos
                else:  # Plex
                    source_id = str(item.get("ratingKey"))
                    quality = plex.extract_quality(item.get("Media", []))
                    tmdb_id = plex.extract_tmdb_id(item.get("Guid", []))
                    parent_id = item.get("grandparentRatingKey")
                    name = item.get("title")
                    season_num = item.get("parentIndex")
                    episode_num = item.get("index")
                    if tvdb_positions:
                        canonical_pos = _canonical_episode_position(
                            item, source,
                            show_id_to_tmdb.get(show_map.get(str(parent_id))),
                            tvdb_positions,
                        )
                        if canonical_pos:
                            season_num, episode_num = canonical_pos

                added_at = provider_added_at(item, source)

                if seen_source_ids is not None:
                    seen_source_ids.add(source_id)

                file_entry = existing_files.get((source_id, episode_num))
                media_id_for_watch: int | None = None
                heal_collection_id: int | None = None
                new_file_media_id: int | None = None
                show_id: int | None = None  # (re)assigned below for episodes; stays None for movies

                # Detect re-match: same Plex ratingKey but TMDB ID changed.
                # Evict the stale CollectionFile so the item is re-processed below.
                if file_entry and tmdb_id and sync_collection:
                    _, _existing_media_id, _existing_media = file_entry
                    if _existing_media.tmdb_id is not None and _existing_media.tmdb_id != tmdb_id:
                        stale_file = file_entry[0]
                        stale_collection_id = stale_file.collection_id
                        await db.delete(stale_file)
                        await db.flush()
                        remaining_q = await db.execute(
                            select(func.count(CollectionFile.id)).where(
                                CollectionFile.collection_id == stale_collection_id
                            )
                        )
                        if remaining_q.scalar() == 0:
                            stale_coll = await db.get(Collection, stale_collection_id)
                            if stale_coll:
                                await db.delete(stale_coll)
                                existing_coll_by_media_id.pop(_existing_media_id, None)
                        existing_files.pop((source_id, episode_num), None)
                        files_by_media_source.pop((_existing_media_id, source), None)
                        file_entry = None

                if file_entry:
                    existing_file, existing_media_id, existing_media_obj = file_entry
                    if sync_collection:
                        # Update quality metadata in-place on the CollectionFile.
                        # Never overwrite language lists with empty — bulk endpoints (e.g. Plex
                        # /library/sections/all) often omit Part.Stream data, so an empty result
                        # means "not available here", not "no languages".
                        existing_file.resolution = quality.get("resolution")
                        existing_file.video_codec = quality.get("video_codec")
                        existing_file.audio_codec = quality.get("audio_codec")
                        existing_file.audio_channels = quality.get("audio_channels")
                        if quality.get("audio_languages"):
                            existing_file.audio_languages = quality["audio_languages"]
                        if quality.get("subtitle_languages"):
                            existing_file.subtitle_languages = quality["subtitle_languages"]
                        existing_file.file_path = quality.get("file_path")
                        if connection_id is not None:
                            existing_file.connection_id = connection_id
                        if added_at is not None:
                            existing_file.added_at = added_at
                        heal_collection_id = existing_file.collection_id
                    stats["skipped"] += 1
                    media_id_for_watch = existing_media_id

                    # Heal missing TMDB ID for movies
                    if media_type == MediaType.movie and existing_media_obj.tmdb_id is None and tmdb_id is not None:
                        existing_media_obj = await apply_media_change_safely(
                            db, existing_media_obj, lambda m=existing_media_obj: setattr(m, "tmdb_id", tmdb_id)
                        )
                        if not any(m is existing_media_obj for m, _ in new_media_for_enrichment):
                            new_media_for_enrichment.append((existing_media_obj, None))

                    # Heal unenriched episodes: webhook may have created a Media row
                    # without show_id/poster_path before the first sync ran.
                    if media_type == MediaType.episode:
                        show_id = show_map.get(str(parent_id)) if parent_id else None
                        if show_id:
                            if existing_media_obj and (
                                existing_media_obj.show_id is None
                                or (existing_media_obj.poster_path is None and not existing_media_obj.tmdb_data)
                            ):
                                ep_series_tmdb_id = show_id_to_tmdb.get(show_id)
                                if ep_series_tmdb_id:
                                    existing_media_obj.show_id = show_id
                                    # Also fill in season/episode numbers if the webhook
                                    # created the row without them — required for enrichment.
                                    if existing_media_obj.season_number is None and season_num is not None:
                                        existing_media_obj.season_number = season_num
                                    if existing_media_obj.episode_number is None and episode_num is not None:
                                        existing_media_obj.episode_number = episode_num
                                    if not any(m is existing_media_obj for m, _ in new_media_for_enrichment):
                                        new_media_for_enrichment.append((existing_media_obj, ep_series_tmdb_id))
                        else:
                            # Heal missing show_title tag on existing stub episodes (synced before
                            # stub-tagging was introduced). Backfill so match-unmatched-show can find them.
                            if (
                                existing_media_obj.tmdb_id is None
                                and existing_media_obj.show_id is None
                                and not (existing_media_obj.tmdb_data or {}).get("show_title")
                            ):
                                _series_name = (
                                    item.get("SeriesName") if source in _MEDIA_BROWSER_ITEM_SOURCES
                                    else item.get("grandparentTitle")
                                )
                                if _series_name:
                                    existing_media_obj.tmdb_data = {
                                        **(existing_media_obj.tmdb_data or {}),
                                        "show_title": _series_name,
                                    }
                else:
                    show_id = show_map.get(str(parent_id)) if media_type == MediaType.episode else None

                    # For Jellyfin/Emby episodes whose metadata scraping failed: the item title
                    # is often the raw filename (e.g. "Show.Name.S02E01"). Try to salvage the
                    # season/episode numbers from the filename so the item can be stored and
                    # later enriched (or generate a Remap-capable enrichment warning) instead of
                    # being silently skipped as unmatched.
                    if (media_type == MediaType.episode and show_id and not tmdb_id
                            and (season_num is None or episode_num is None)):
                        _m = re.search(r'[Ss](\d+)[Ee](\d+)', name or '')
                        if _m:
                            if season_num is None:
                                season_num = int(_m.group(1))
                            if episode_num is None:
                                episode_num = int(_m.group(2))

                    # Look up existing media from pre-loaded dicts (O(1), no DB query)
                    if media_type == MediaType.episode and show_id:
                        media = media_by_episode.get((show_id, season_num, episode_num))
                        if not media and tmdb_id:
                            # Fallback: catch orphaned rows created by webhook without show_id
                            media = media_by_tmdb.get((tmdb_id, media_type))
                            if media:
                                # Backfill missing show_id so future lookups work correctly
                                media.show_id = show_id
                                media_by_episode[(show_id, season_num, episode_num)] = media
                    elif tmdb_id:
                        media = media_by_tmdb.get((tmdb_id, media_type))
                    else:
                        media = None

                    if media and (media.id, source) in files_by_media_source:
                        # Media has a CollectionFile for this source but a different source_id
                        # (e.g., webhook ratingKey differs from sync ratingKey for the same item).
                        # Update the existing CollectionFile in-place instead of inserting a duplicate.
                        if sync_collection:
                            existing_alt_file = files_by_media_source[(media.id, source)]
                            existing_alt_file.source_id = source_id
                            existing_alt_file.resolution = quality.get("resolution")
                            existing_alt_file.video_codec = quality.get("video_codec")
                            existing_alt_file.audio_codec = quality.get("audio_codec")
                            existing_alt_file.audio_channels = quality.get("audio_channels")
                            if quality.get("audio_languages"):
                                existing_alt_file.audio_languages = quality["audio_languages"]
                            if quality.get("subtitle_languages"):
                                existing_alt_file.subtitle_languages = quality["subtitle_languages"]
                            existing_alt_file.file_path = quality.get("file_path")
                            if connection_id is not None:
                                existing_alt_file.connection_id = connection_id
                            if added_at is not None:
                                existing_alt_file.added_at = added_at
                            # Keep in-memory maps consistent
                            old_source_id = existing_alt_file.source_id
                            existing_files.pop((old_source_id, episode_num), None)
                            existing_files[(source_id, episode_num)] = (existing_alt_file, media.id, tmdb_id)
                            files_by_media_source[(media.id, source)] = existing_alt_file
                            heal_collection_id = existing_alt_file.collection_id
                        stats["skipped"] += 1
                        media_id_for_watch = media.id
                    else:
                        if not media:
                            can_store_stub = False
                            series_name: str | None = None
                            plex_guids: list[str] = []
                            if not tmdb_id:
                                # TV episodes belonging to a known show can still be tracked and
                                # enriched later even without an individual episode TMDB ID (e.g.
                                # Jellyfin hasn't finished fetching episode metadata yet).
                                # Everything else (movies, episodes without show context) is skipped.
                                series_name = (
                                    item.get("SeriesName") if source in _MEDIA_BROWSER_ITEM_SOURCES
                                    else item.get("grandparentTitle")
                                ) if media_type == MediaType.episode else None

                                # Episodes with no TMDB show match but with a known series name,
                                # season, and episode number are stored as stubs so the user can
                                # later match them to TVDB from the Settings warnings panel.
                                # Movies with no TMDB match are stored as stubs so the user can
                                # later match them from the Settings warnings panel.
                                can_store_stub = (
                                    media_type == MediaType.episode
                                    and series_name
                                    and season_num is not None
                                    and episode_num is not None
                                ) or (
                                    media_type == MediaType.movie
                                    and bool(name)
                                )

                                if not show_id and ignore_unmatched:
                                    # The connection asked to leave unmatched
                                    # items out entirely: no stub, no warning.
                                    stats["skipped"] += 1
                                    raise Exception("Skip this item (unmatched)")  # same marker: not counted as an error

                                if not (show_id or can_store_stub):
                                    skipped_warnings.append({
                                        "title": name,
                                        "media_type": media_type.value,
                                        "source_id": source_id,
                                        **({"series_name": series_name} if series_name else {}),
                                        "reason": "Unmatched on source — no TMDB ID available",
                                    })
                                    stats["skipped"] += 1
                                    raise Exception("Skip this item (unmatched)") # Triggers rollback of the nested transaction

                                # Stub episode/movie: add a warning (for the settings panel) and let the
                                # Media row be created below so the user can match it later.
                                if can_store_stub and not show_id:
                                    plex_guids = [
                                        g["id"] for g in (item.get("Guid") or [])
                                        if isinstance(g, dict) and g.get("id")
                                    ]
                                    skipped_warnings.append({
                                        "title": name,
                                        "media_type": media_type.value,
                                        "source_id": source_id,
                                        **({"series_name": series_name} if series_name else {}),
                                        **({"plex_guids": plex_guids} if plex_guids else {}),
                                        "reason": "Unmatched on source — no TMDB ID available",
                                    })

                            media, _created = await create_media_safely(
                                db,
                                tmdb_id,
                                media_type,
                                title=name,
                                show_id=show_id,
                                season_number=season_num,
                                episode_number=episode_num,
                            )
                            new_media = media  # Cache updated after savepoint commits below

                            # Tag stub episodes so the match-unmatched-show endpoint can find them
                            if can_store_stub and not show_id and media.tmdb_data is None and media_type == MediaType.episode:
                                media.tmdb_data = {
                                    "show_title": series_name,
                                    **({"plex_guids": plex_guids} if plex_guids else {}),
                                }

                            ep_series_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            if tmdb_id or ep_series_tmdb_id:
                                new_media_for_enrichment.append((media, ep_series_tmdb_id))

                        if sync_collection:
                            coll_id = existing_coll_by_media_id.get(media.id)
                            if coll_id is None:
                                # Upsert guards against races between concurrent
                                # webhooks / savepoint rollbacks that desynchronise the
                                # in-memory dict from the DB. On conflict the row already
                                # exists, so keep whichever add-date is earlier rather
                                # than leaving it on the row's insert time.
                                coll_values = {"user_id": user_id, "media_id": media.id}
                                if added_at is not None:
                                    coll_values["added_at"] = added_at
                                coll_stmt = insert(Collection).values(**coll_values)
                                if added_at is not None:
                                    coll_stmt = coll_stmt.on_conflict_do_update(
                                        constraint="uq_collection_user_media",
                                        set_={"added_at": func.least(Collection.added_at, coll_stmt.excluded.added_at)},
                                    )
                                else:
                                    coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
                                await db.execute(coll_stmt)
                                await db.flush()
                                coll_result = await db.execute(
                                    select(Collection.id).where(
                                        Collection.user_id == user_id,
                                        Collection.media_id == media.id,
                                    )
                                )
                                coll_id = coll_result.scalar_one()
                                existing_coll_by_media_id[media.id] = coll_id
                                stat_key = "movies" if media_type == MediaType.movie else "series" if media_type == MediaType.series else "episodes"
                                stats[stat_key] = stats.get(stat_key, 0) + 1
                                if new_collected_ids is not None:
                                    new_collected_ids.add(media.id)
                            # else: collection already exists from another source — just add the file
                            db.add(CollectionFile(
                                collection_id=coll_id,
                                connection_id=connection_id,
                                source=source,
                                source_id=source_id,
                                added_at=added_at,
                                file_path=quality.get("file_path"),
                                resolution=quality.get("resolution"),
                                video_codec=quality.get("video_codec"),
                                audio_codec=quality.get("audio_codec"),
                                audio_channels=quality.get("audio_channels"),
                                audio_languages=quality.get("audio_languages"),
                                subtitle_languages=quality.get("subtitle_languages"),
                            ))
                            heal_collection_id = coll_id
                            new_file_media_id = media.id
                        media_id_for_watch = media.id

                if ratingkey_to_media_id is not None and media_id_for_watch is not None:
                    ratingkey_to_media_id[source_id] = media_id_for_watch

                if media_id_for_watch is not None:
                    watch_state = extract_watch_state(item, source)
                    if sync_watched and (watch_state["completed"] or watch_state["play_count"] > 0):
                        already_recorded = media_id_for_watch in existing_watched
                        rewatch_eligible = is_fresh_rewatch_play(
                            already_recorded,
                            media_type,
                            show_id,
                            media_id_for_watch,
                            active_rewatches_by_show_id,
                            rewatch_progressed_media_ids,
                            watch_state["last_played"],
                        )
                        # An existing record that never actually completed (#253 -
                        # e.g. Jellyfin/Emby reporting PlayCount > 0 while Played is
                        # still False, a partial watch under their own played
                        # threshold) must not block recording the real completion
                        # once the server later reports it - only a record that's
                        # ALREADY completed counts as nothing new to do here.
                        needs_completion = watch_state["completed"] and media_id_for_watch not in existing_completed
                        if not already_recorded or rewatch_eligible or needs_completion:
                            # Falling back to "now" here (#238) misrepresents every title
                            # the source has no last-played date for as watched at sync
                            # time, flooding the activity feed with false "just watched"
                            # entries. None (unknown date) is an established, already
                            # -supported state for this column - see Simkl's import path.
                            watch_event = WatchEvent(
                                user_id=user_id,
                                source=getattr(source, "value", source),
                                media_id=media_id_for_watch,
                                watched_at=watch_state["last_played"],
                                completed=watch_state["completed"],
                                play_count=max(1, watch_state["play_count"]),
                                progress_percent=1.0 if watch_state["completed"] else 0.0,
                            )
                            db.add(watch_event)
                            if watch_state["completed"]:
                                await db.flush()
                                await record_rewatch_progress(db, user_id, media_id_for_watch, watch_event.id)
                                existing_completed.add(media_id_for_watch)
                            existing_watched.add(media_id_for_watch)
                            if rewatch_eligible:
                                rewatch_progressed_media_ids.add(media_id_for_watch)
                            # Only finished plays fan out - mark_watched is
                            # all-or-nothing, so pushing a merely started item
                            # (#253) marks it fully watched on the other side.
                            if new_watched_ids is not None and watch_state["completed"]:
                                new_watched_ids.add(media_id_for_watch)

                    # A file that just appeared on this server for something Scrob
                    # already has a finished watch of (marked watched before it was
                    # collected) - the server has no idea, so hand it back to the
                    # caller to push there (#420).
                    if (
                        push_back is not None
                        and new_file_media_id == media_id_for_watch
                        and not watch_state["completed"]
                        and media_id_for_watch in existing_completed
                    ):
                        push_back[media_id_for_watch] = source_id

                    if sync_ratings and watch_state["user_rating"] is not None:
                        existing_r = existing_ratings.get(media_id_for_watch)
                        if existing_r:
                            if (
                                source is not CollectionSource.silo
                                or silo.to_silo_rating(existing_r.rating) != watch_state["user_rating"]
                            ):
                                existing_r.rating = watch_state["user_rating"]
                        else:
                            new_r = Rating(user_id=user_id, media_id=media_id_for_watch, rating=watch_state["user_rating"])
                            db.add(new_r)
                            existing_ratings[media_id_for_watch] = new_r
                        if new_ratings is not None:
                            new_ratings[(media_id_for_watch, None)] = watch_state["user_rating"]

            # Savepoint committed, so queue the collection's add-date only now:
            # an item that rolled back must not leave a heal behind for work
            # that was undone.
            if heal_collection_id is not None and added_at is not None:
                queued = collection_heals.get(heal_collection_id)
                if queued is None or added_at < queued:
                    collection_heals[heal_collection_id] = added_at

            # Savepoint committed - update pre-loaded caches so duplicates within the
            # same sync batch reuse the newly created media instead of creating another.
            if new_media:
                if media_type == MediaType.episode and new_media.show_id:
                    media_by_episode[(new_media.show_id, new_media.season_number, new_media.episode_number)] = new_media
                elif new_media.tmdb_id:
                    media_by_tmdb[(new_media.tmdb_id, new_media.media_type)] = new_media

        except Exception as e:
            if str(e) != "Skip this item (unmatched)":
                # Savepoint already rolled back — remove the enrichment entry we may have queued
                if new_media and new_media_for_enrichment and new_media_for_enrichment[-1][0] is new_media:
                    new_media_for_enrichment.pop()
                stats["errors"] += 1
                print(f"    Error syncing item {i}: {e}")
            # else: unmatched item, silently skipped (warning already added above)

        # Fix #494: batch bookkeeping must run for every item (even skipped ones),
        # otherwise a skip at a batch boundary loses the entire batch from processed_items.
        if (i + 1) % BATCH_SIZE == 0:
            await flush_collection_heals()
            await db.commit()
            if job_id:
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(processed_items=SyncJob.processed_items + BATCH_SIZE, updated_at=func.now())
                )
                await db.commit()
                await _raise_if_cancelled(db, job_id)
            print(f"    Processed {i+1}/{len(items)} items...")

    await flush_collection_heals()
    await db.commit()
    processed_remainder = len(items) % BATCH_SIZE
    if job_id and processed_remainder > 0:
        await db.execute(
            update(SyncJob)
            .where(SyncJob.id == job_id)
            .values(processed_items=SyncJob.processed_items + processed_remainder, updated_at=func.now())
        )
        await db.commit()
        await _raise_if_cancelled(db, job_id)

    # ── Phase 3: Batch enrich newly created media ─────────────────────────────
    warnings: list[dict] = []
    if new_media_for_enrichment:
        unique_seasons = len({(stid, m.season_number) for m, stid in new_media_for_enrichment if m.media_type == MediaType.episode and stid})
        print(f"  Enriching {len(new_media_for_enrichment)} new items ({unique_seasons} unique seasons)...")

        # Build series_tmdb_id → source title map so warnings can name the show
        series_title_map: dict[int, str] = {}
        if media_type == MediaType.episode:
            for item in items:
                if source in _MEDIA_BROWSER_ITEM_SOURCES:
                    parent_id = str(item.get("SeriesId", ""))
                    title = item.get("SeriesName")
                else:
                    parent_id = str(item.get("grandparentRatingKey", ""))
                    title = item.get("grandparentTitle")
                if parent_id and title:
                    show_id = show_map.get(parent_id)
                    if show_id:
                        series_tmdb_id = show_id_to_tmdb.get(show_id)
                        if series_tmdb_id:
                            series_title_map[series_tmdb_id] = title

        warnings = await batch_enrich_items(
            db, new_media_for_enrichment, api_key=api_key, show_title_map=series_title_map, user_id=user_id,
            prune_absent=(not sync_collection and source == CollectionSource.nuvio),
        )
        await db.commit()

    all_warnings = skipped_warnings + warnings
    print(f"  Finished syncing {media_type.value}s. Stats: {stats}")
    return all_warnings


async def run_jellyfin_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_semaphore:
        await _run_jellyfin_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_jellyfin_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    print(f"Starting Jellyfin sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await _mark_job_running_unless_cancelled(db, job_id, processed_items=0, total_items=0):
                print(f"Jellyfin sync job {job_id} was cancelled before it started - skipping")
                return

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            # Load the specific connection (or oldest jellyfin connection for this user)
            conn_q = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "jellyfin",
            )
            if connection_id:
                conn_q = conn_q.where(MediaServerConnection.id == connection_id)
            else:
                conn_q = conn_q.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_q)
            conn = conn_result.scalar_one_or_none()

            if not conn or not tmdb_api_key:
                err = "Missing Jellyfin connection or TMDB API key"
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            j_url, j_token, j_user = conn.url, conn.token, conn.server_user_id

            print(f"  Fetching libraries from {j_url}")
            libraries = await jellyfin.get_libraries(j_url, j_token, j_user)

            sel_result = await db.execute(
                select(JellyfinLibrarySelection).where(JellyfinLibrarySelection.connection_id == conn.id)
            )
            selected_ids = {row.library_id for row in sel_result.scalars().all()}
            if selected_ids:
                libraries = [lib for lib in libraries if lib.get("Id") in selected_ids]

            print(f"  Found {len(libraries)} libraries to sync")
            stats = {"movies": 0, "episodes": 0, "skipped": 0, "errors": 0}
            all_warnings: list[dict] = []
            total_discovered = 0
            _new_watched: set[int] = set()
            _new_ratings: RatingChanges = {}
            _new_collected: set[int] = set()
            _push_back: dict[int, str] = {}
            _seen_collection_source_ids: set[str] = set()

            for lib in libraries:
                lib_type = (lib.get("CollectionType") or "").lower()
                lib_id = lib.get("Id")
                lib_name = lib.get("Name")
                print(f"  Processing library: {lib_name} ({lib_type})")

                if lib_type == "movies":
                    items = await jellyfin.get_movies(lib_id, j_url, j_token, j_user)

                    if movie_limit:
                        items = items[:movie_limit]

                    movies_without_tmdb = [
                        m for m in items
                        if not get_jellyfin_tmdb_id(m.get("ProviderIds", {}))
                        and (m.get("ProviderIds", {}).get("Imdb") or m.get("Name"))
                    ]
                    if movies_without_tmdb:
                        print(f"    Resolving {len(movies_without_tmdb)} movies via IMDb/title fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_movie_tmdb_id(m: dict) -> None:
                            async with semaphore:
                                pids = m.get("ProviderIds", {})
                                imdb_id = pids.get("Imdb") or pids.get("imdb")
                                try:
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("movie_results"):
                                            tid = res["movie_results"][0]["id"]
                                            m.setdefault("ProviderIds", {})["Tmdb"] = str(tid)
                                            return
                                    title = m.get("Name")
                                    year = m.get("ProductionYear")
                                    if title:
                                        res = await tmdb.search_movies(title, year=year, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            best = res["results"][0]
                                            for r in res["results"]:
                                                if r.get("title", "").lower() == title.lower():
                                                    best = r
                                                    break
                                            tid = best["id"]
                                            m.setdefault("ProviderIds", {})["Tmdb"] = str(tid)
                                except Exception as e:
                                    print(f"    Could not resolve movie '{m.get('Name')}': {e}")

                        await asyncio.gather(*[resolve_movie_tmdb_id(m) for m in movies_without_tmdb])

                    total_discovered += len(items)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling movies"))
                    await db.commit()

                    w = await sync_items(items, MediaType.movie, CollectionSource.jellyfin, db, stats, user_id, job_id, api_key=tmdb_api_key,
                        sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        seen_source_ids=_seen_collection_source_ids)
                    all_warnings.extend(w)

                elif lib_type in ("tvshows", "tv"):
                    shows = await jellyfin.get_shows(lib_id, j_url, j_token, j_user)
                    if show_limit:
                        shows = shows[:show_limit]

                    series_tmdb_map = {
                        s.get("Id"): get_jellyfin_tmdb_id(s.get("ProviderIds", {}))
                        for s in shows if get_jellyfin_tmdb_id(s.get("ProviderIds", {}))
                    }

                    total_discovered += len(series_tmdb_map)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling shows"))
                    await db.commit()

                    print(f"    Mapping {len(series_tmdb_map)} shows to TMDB...")
                    show_map, show_id_to_tmdb = await sync_shows_batch(series_tmdb_map, db, api_key=tmdb_api_key)
                    unmatched_shows = [s for s in shows if str(s.get("Id")) not in show_map]
                    for s in ([] if conn.ignore_unmatched else unmatched_shows):
                        all_warnings.append({
                            "title": s.get("Name"),
                            "media_type": "series",
                            "source_id": str(s.get("Id")),
                            "reason": "Unmatched on source — no TMDB ID available for the series",
                        })

                    items = await jellyfin.get_episodes(lib_id, j_url, j_token, j_user)
                    filtered_episodes = [e for e in items if str(e.get("SeriesId")) in show_map]
                    unmatched_series_ids = {str(s.get("Id")) for s in shows if str(s.get("Id")) not in show_map}
                    unmatched_series_episodes = [e for e in items if str(e.get("SeriesId")) in unmatched_series_ids]

                    total_discovered = (
                        total_discovered - len(series_tmdb_map)
                        + _sync_row_count(filtered_episodes, MediaType.episode, CollectionSource.jellyfin)
                        + _sync_row_count(unmatched_series_episodes, MediaType.episode, CollectionSource.jellyfin)
                    )
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling episodes"))
                    await db.commit()

                    w = await sync_items(
                        filtered_episodes, MediaType.episode, CollectionSource.jellyfin,
                        db, stats, user_id, job_id, show_map,
                        api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                        sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        seen_source_ids=_seen_collection_source_ids,
                    )
                    all_warnings.extend(w)

                    if unmatched_series_episodes:
                        w = await sync_items(
                            unmatched_series_episodes, MediaType.episode, CollectionSource.jellyfin,
                            db, stats, user_id, job_id, {},
                            api_key=tmdb_api_key, show_id_to_tmdb={},
                            sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                            new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                            seen_source_ids=_seen_collection_source_ids,
                        )
                        all_warnings.extend(w)

            if conn.sync_collection and not movie_limit and not show_limit:
                removed_media_ids = await _remove_stale_collection_files(
                    db, user_id, CollectionSource.jellyfin, conn.id, _seen_collection_source_ids,
                )
                if removed_media_ids:
                    stats["removed"] = len(removed_media_ids)
                    await db.commit()
                    print(f"Jellyfin sync job {job_id}: removed {len(removed_media_ids)} item(s) no longer in Jellyfin.")

            pushed_back = await _push_watched_back_to_source(db, user_id, conn, _push_back)
            if pushed_back:
                print(f"Jellyfin sync job {job_id}: pushed watched state for {pushed_back} newly collected item(s).")

            await _prune_obsolete_progress(db, user_id)

            print(f"Jellyfin sync job {job_id} completed. Stats: {stats}")
            # A pull only populates scrob's own data — it never automatically pushes to
            # other connections; users push explicitly per-service (the "Push" buttons).
            all_warnings = await _stamp_matched_show_warnings(db, user_id, all_warnings)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats=stats, warnings=all_warnings or None, updated_at=func.now()))
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            _apply_default_episode_order_bg(user_id, _new_collected)
        except SyncCancelled:
            print(f"Jellyfin sync job {job_id} cancelled")
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now()))
            await db.commit()
        except Exception as e:
            print(f"Jellyfin sync job {job_id} failed: {e}")
            import traceback
            traceback.print_exc()
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


async def run_emby_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_semaphore:
        await _run_emby_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_emby_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    print(f"Starting Emby sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await _mark_job_running_unless_cancelled(db, job_id, processed_items=0, total_items=0):
                print(f"Emby sync job {job_id} was cancelled before it started - skipping")
                return

            if connection_id is not None:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.id == connection_id,
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "emby",
                    )
                )
            else:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "emby",
                    ).order_by(MediaServerConnection.id.asc()).limit(1)
                )
            conn = conn_result.scalar_one_or_none()

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            if not conn or not conn.url or not conn.token or not conn.server_user_id:
                err = "Missing Emby connection (URL, Token, or User ID)"
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            e_url = conn.url
            e_token = conn.token
            e_user = conn.server_user_id

            print(f"  Fetching libraries from {e_url}")
            libraries = await emby.get_libraries(e_url, e_token, e_user)

            sel_result = await db.execute(
                select(EmbyLibrarySelection).where(EmbyLibrarySelection.connection_id == conn.id)
            )
            selected_ids = {row.library_id for row in sel_result.scalars().all()}
            if selected_ids:
                libraries = [lib for lib in libraries if lib.get("Id") in selected_ids]

            print(f"  Found {len(libraries)} libraries to sync")
            stats = {"movies": 0, "episodes": 0, "skipped": 0, "errors": 0}
            all_warnings: list[dict] = []
            total_discovered = 0
            _new_watched: set[int] = set()
            _new_ratings: RatingChanges = {}
            _new_collected: set[int] = set()
            _push_back: dict[int, str] = {}
            _seen_collection_source_ids: set[str] = set()

            for lib in libraries:
                lib_type = (lib.get("CollectionType") or "").lower()
                lib_id = lib.get("Id")
                lib_name = lib.get("Name")
                print(f"  Processing library: {lib_name} ({lib_type})")

                if lib_type == "movies":
                    items = await emby.get_movies(lib_id, e_url, e_token, e_user)

                    if movie_limit:
                        items = items[:movie_limit]

                    movies_without_tmdb = [
                        m for m in items
                        if not get_jellyfin_tmdb_id(m.get("ProviderIds", {}))
                        and (m.get("ProviderIds", {}).get("Imdb") or m.get("Name"))
                    ]
                    if movies_without_tmdb:
                        print(f"    Resolving {len(movies_without_tmdb)} movies via IMDb/title fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_emby_movie_tmdb_id(m: dict) -> None:
                            async with semaphore:
                                pids = m.get("ProviderIds", {})
                                imdb_id = pids.get("Imdb") or pids.get("imdb")
                                try:
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("movie_results"):
                                            tid = res["movie_results"][0]["id"]
                                            m.setdefault("ProviderIds", {})["Tmdb"] = str(tid)
                                            return
                                    title = m.get("Name")
                                    year = m.get("ProductionYear")
                                    if title:
                                        res = await tmdb.search_movies(title, year=year, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            best = res["results"][0]
                                            for r in res["results"]:
                                                if r.get("title", "").lower() == title.lower():
                                                    best = r
                                                    break
                                            tid = best["id"]
                                            m.setdefault("ProviderIds", {})["Tmdb"] = str(tid)
                                except Exception as e:
                                    print(f"    Could not resolve movie '{m.get('Name')}': {e}")

                        await asyncio.gather(*[resolve_emby_movie_tmdb_id(m) for m in movies_without_tmdb])

                    total_discovered += len(items)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling movies"))
                    await db.commit()

                    w = await sync_items(items, MediaType.movie, CollectionSource.emby, db, stats, user_id, job_id, api_key=tmdb_api_key,
                        sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        seen_source_ids=_seen_collection_source_ids)
                    all_warnings.extend(w)

                elif lib_type in ("tvshows", "tv"):
                    shows = await emby.get_shows(lib_id, e_url, e_token, e_user)
                    if show_limit:
                        shows = shows[:show_limit]

                    series_tmdb_map = {
                        s.get("Id"): get_jellyfin_tmdb_id(s.get("ProviderIds", {}))
                        for s in shows if get_jellyfin_tmdb_id(s.get("ProviderIds", {}))
                    }

                    total_discovered += len(series_tmdb_map)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling shows"))
                    await db.commit()

                    print(f"    Mapping {len(series_tmdb_map)} shows to TMDB...")
                    show_map, show_id_to_tmdb = await sync_shows_batch(
                        series_tmdb_map, db, api_key=tmdb_api_key
                    )
                    unmatched_shows = [s for s in shows if str(s.get("Id")) not in show_map]
                    for s in ([] if conn.ignore_unmatched else unmatched_shows):
                        all_warnings.append({
                            "title": s.get("Name"),
                            "media_type": "series",
                            "source_id": str(s.get("Id")),
                            "reason": "Unmatched on source — no TMDB ID available for the series",
                        })

                    items = await emby.get_episodes(lib_id, e_url, e_token, e_user)
                    filtered_episodes = [e for e in items if str(e.get("SeriesId")) in show_map]
                    unmatched_series_ids = {str(s.get("Id")) for s in shows if str(s.get("Id")) not in show_map}
                    unmatched_series_episodes = [e for e in items if str(e.get("SeriesId")) in unmatched_series_ids]

                    total_discovered = (
                        total_discovered - len(series_tmdb_map)
                        + _sync_row_count(filtered_episodes, MediaType.episode, CollectionSource.emby)
                        + _sync_row_count(unmatched_series_episodes, MediaType.episode, CollectionSource.emby)
                    )
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling episodes"))
                    await db.commit()

                    w = await sync_items(
                        filtered_episodes, MediaType.episode, CollectionSource.emby,
                        db, stats, user_id, job_id, show_map,
                        api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                        sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        seen_source_ids=_seen_collection_source_ids,
                    )
                    all_warnings.extend(w)

                    if unmatched_series_episodes:
                        w = await sync_items(
                            unmatched_series_episodes, MediaType.episode, CollectionSource.emby,
                            db, stats, user_id, job_id, {},
                            api_key=tmdb_api_key, show_id_to_tmdb={},
                            sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                            new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                            seen_source_ids=_seen_collection_source_ids,
                        )
                        all_warnings.extend(w)

            if conn.sync_collection and not movie_limit and not show_limit:
                removed_media_ids = await _remove_stale_collection_files(
                    db, user_id, CollectionSource.emby, conn.id, _seen_collection_source_ids,
                )
                if removed_media_ids:
                    stats["removed"] = len(removed_media_ids)
                    await db.commit()
                    print(f"Emby sync job {job_id}: removed {len(removed_media_ids)} item(s) no longer in Emby.")

            pushed_back = await _push_watched_back_to_source(db, user_id, conn, _push_back)
            if pushed_back:
                print(f"Emby sync job {job_id}: pushed watched state for {pushed_back} newly collected item(s).")

            await _prune_obsolete_progress(db, user_id)

            print(f"Emby sync job {job_id} completed. Stats: {stats}")
            # A pull only populates scrob's own data — it never automatically pushes to
            # other connections; users push explicitly per-service (the "Push" buttons).
            all_warnings = await _stamp_matched_show_warnings(db, user_id, all_warnings)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats=stats, warnings=all_warnings or None, updated_at=func.now()))
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            _apply_default_episode_order_bg(user_id, _new_collected)
        except SyncCancelled:
            print(f"Emby sync job {job_id} cancelled")
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now()))
            await db.commit()
        except Exception as e:
            print(f"Emby sync job {job_id} failed: {e}")
            import traceback
            traceback.print_exc()
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


async def _resolve_silo_tmdb_ids(items: list[dict], media_type: MediaType, api_key: str | None) -> None:
    sem = asyncio.Semaphore(TMDB_CONCURRENCY)
    is_movie = media_type == MediaType.movie
    results_key = "movie_results" if is_movie else "tv_results"

    async def _resolve(item: dict) -> None:
        provider_ids = item["ProviderIds"]
        async with sem:
            try:
                for name, external_source in (("Imdb", "imdb_id"), ("Tvdb", "tvdb_id")):
                    if not provider_ids.get(name):
                        continue
                    found = await tmdb.find_by_external_id(provider_ids[name], external_source, api_key=api_key)
                    if found.get(results_key):
                        provider_ids["Tmdb"] = str(found[results_key][0]["id"])
                        return
                title = item.get("Name")
                if is_movie and title:
                    found = await tmdb.search_movies(title, year=item.get("ProductionYear"), api_key=api_key)
                    results = found.get("results") or []
                    if results:
                        exact = next((r for r in results if r.get("title", "").lower() == title.lower()), results[0])
                        provider_ids["Tmdb"] = str(exact["id"])
            except Exception as exc:
                logger.warning("Could not resolve Silo item '%s': %s", item.get("Name"), exc)

    await asyncio.gather(*[_resolve(i) for i in items if not get_jellyfin_tmdb_id(i["ProviderIds"])])


async def _silo_watched_source_ids(db: AsyncSession, user_id: int, connection_id: int) -> set[str]:
    result = await db.execute(
        select(CollectionFile.source_id)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .join(WatchEvent, WatchEvent.media_id == Collection.media_id)
        .where(
            Collection.user_id == user_id,
            CollectionFile.connection_id == connection_id,
            WatchEvent.user_id == user_id,
            WatchEvent.completed.is_(True),
        )
        .distinct()
    )
    return {source_id for source_id in result.scalars().all() if source_id}


async def _import_silo_plays(
    db: AsyncSession,
    user_id: int,
    plays: dict[str, list[datetime]],
    media_by_source_id: dict[str, int],
    window_minutes: int,
) -> int:
    known_times = await load_existing_watch_times(db, user_id)
    added = 0
    for source_id, media_id in media_by_source_id.items():
        for watched_at in sorted(plays.get(source_id, [])):
            if is_duplicate_watch_time(known_times, media_id, watched_at, window_minutes):
                continue
            db.add(WatchEvent(
                user_id=user_id,
                source=CollectionSource.silo.value,
                media_id=media_id,
                watched_at=watched_at,
                completed=True,
                play_count=1,
                progress_percent=1.0,
            ))
            known_times.setdefault(media_id, []).append(watched_at)
            added += 1
    await db.commit()
    return added


async def _import_silo_progress(
    db: AsyncSession, user_id: int, positions: list[dict], media_by_source_id: dict[str, int]
) -> None:
    rows: dict[int, tuple[float, int, datetime]] = {}
    for position in positions:
        media_id = media_by_source_id.get(position.get("media_item_id"))
        duration = position.get("duration_seconds") or 0
        updated_at = silo.parse_time(position.get("updated_at"))
        if media_id is None or duration <= 0 or updated_at is None:
            continue
        seconds = max(0.0, position.get("position_seconds") or 0)
        if media_id not in rows or updated_at > rows[media_id][2]:
            rows[media_id] = (min(1.0, seconds / duration), int(seconds), updated_at)
    if not rows:
        return

    existing = {
        progress.media_id: progress
        for progress in await _select_in_chunks(
            db,
            lambda chunk: select(PlaybackProgress).where(
                PlaybackProgress.user_id == user_id,
                PlaybackProgress.media_id.in_(chunk),
            ),
            list(rows),
        )
    }
    for media_id, (percent, seconds, updated_at) in rows.items():
        progress = existing.get(media_id)
        if progress and progress.updated_at >= updated_at:
            continue
        if percent < 0.05:
            if progress:
                await db.delete(progress)
            continue
        if not progress:
            progress = PlaybackProgress(user_id=user_id, media_id=media_id)
            db.add(progress)
        progress.progress_percent = percent
        progress.progress_seconds = seconds
        progress.updated_at = updated_at
    await db.commit()


async def run_silo_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_semaphore:
        await _run_silo_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_silo_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        stats = {"movies": 0, "episodes": 0, "skipped": 0, "errors": 0}

        async def _update_job(**values) -> None:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(**values))
            await db.commit()

        try:
            if not await _mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Reading Silo library"
            ):
                return

            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "silo",
            )
            if connection_id is not None:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            conn = (await db.execute(conn_query.order_by(MediaServerConnection.id.asc()).limit(1))).scalar_one_or_none()
            settings = (
                await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            ).scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            if not conn or not conn.url or not conn.token or not conn.server_user_id:
                await _update_job(status=SyncStatus.failed, error_message="Missing Silo connection (URL, API key, or profile)")
                return

            access = (conn.url, conn.token, conn.server_user_id)
            libraries = await silo.get_libraries(*access)
            selection = await db.execute(
                select(SiloLibrarySelection.library_id).where(SiloLibrarySelection.connection_id == conn.id)
            )
            selected_ids = set(selection.scalars().all())
            if selected_ids:
                libraries = [lib for lib in libraries if lib["Id"] in selected_ids]

            watch = await silo.get_watch_data(*access, history=conn.sync_watched, ratings=conn.sync_ratings)
            known_watched = await _silo_watched_source_ids(db, user_id, conn.id)

            warnings: list[dict] = []
            total = 0
            played_ids: set[str] = set()
            new_collected: set[int] = set()
            push_back: dict[int, str] = {}
            seen_source_ids: set[str] = set()
            media_by_source_id: dict[str, int] = {}

            async def _import(items: list[dict], media_type: MediaType, show_map: dict, show_id_to_tmdb: dict) -> None:
                if not items:
                    return
                played_ids.update(i["Id"] for i in items if i["UserData"]["Played"])
                warnings.extend(await sync_items(
                    items, media_type, CollectionSource.silo, db, stats, user_id, job_id, show_map,
                    api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                    sync_collection=conn.sync_collection, sync_watched=conn.sync_watched,
                    sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                    new_collected_ids=new_collected, connection_id=conn.id, push_back=push_back,
                    seen_source_ids=seen_source_ids, ratingkey_to_media_id=media_by_source_id,
                ))

            for library in libraries:
                if library["CollectionType"] in ("movies", "mixed"):
                    movies = await silo.get_movies(library["Id"], *access, watch, known_watched)
                    if movie_limit:
                        movies = movies[:movie_limit]
                    await _resolve_silo_tmdb_ids(movies, MediaType.movie, tmdb_api_key)
                    total += len(movies)
                    await _update_job(total_items=total, current_step="Pulling movies")
                    await _import(movies, MediaType.movie, {}, {})

                if library["CollectionType"] in ("tvshows", "mixed"):
                    shows = await silo.get_shows(library["Id"], *access)
                    if show_limit:
                        shows = shows[:show_limit]
                    await _update_job(current_step="Pulling shows")
                    await _resolve_silo_tmdb_ids(shows, MediaType.series, tmdb_api_key)
                    series_tmdb_map = {
                        s["Id"]: tmdb_id for s in shows if (tmdb_id := get_jellyfin_tmdb_id(s["ProviderIds"]))
                    }
                    show_map, show_id_to_tmdb = await sync_shows_batch(series_tmdb_map, db, api_key=tmdb_api_key)
                    unmatched = {s["Id"]: s for s in shows if s["Id"] not in show_map}
                    if not conn.ignore_unmatched:
                        warnings.extend({
                            "title": s["Name"],
                            "media_type": "series",
                            "source_id": s["Id"],
                            "reason": "Unmatched on source — no TMDB ID available for the series",
                        } for s in unmatched.values())

                    episodes = await silo.get_episodes(library["Id"], *access, watch, known_watched)
                    matched_episodes = [e for e in episodes if e["SeriesId"] in show_map]
                    unmatched_episodes = [e for e in episodes if e["SeriesId"] in unmatched]
                    total += len(matched_episodes) + len(unmatched_episodes)
                    await _update_job(total_items=total, current_step="Pulling episodes")
                    await _import(matched_episodes, MediaType.episode, show_map, show_id_to_tmdb)
                    await _import(unmatched_episodes, MediaType.episode, {}, {})

            if conn.sync_collection and not movie_limit and not show_limit:
                removed = await _remove_stale_collection_files(
                    db, user_id, CollectionSource.silo, conn.id, seen_source_ids,
                )
                if removed:
                    stats["removed"] = len(removed)
                    await db.commit()

            if conn.sync_watched:
                played = {sid: mid for sid, mid in media_by_source_id.items() if sid in played_ids}
                stats["plays"] = await _import_silo_plays(
                    db, user_id, watch.plays, played, dedup_window_from_settings(settings)
                )

            if conn.sync_playback:
                await _update_job(current_step="Pulling playback progress")
                positions = await silo.get_resume_positions(*access)
                await _import_silo_progress(db, user_id, positions, media_by_source_id)

            await _push_watched_back_to_source(db, user_id, conn, push_back)
            await _prune_obsolete_progress(db, user_id)

            warnings = await _stamp_matched_show_warnings(db, user_id, warnings)
            await _update_job(
                status=SyncStatus.completed, stats=stats, warnings=warnings or None, updated_at=func.now()
            )
            asyncio.create_task(pre_cache_all_collected_bg())
            _apply_default_episode_order_bg(user_id, new_collected)
        except SyncCancelled:
            await db.rollback()
            await _update_job(status=SyncStatus.cancelled, stats=stats, updated_at=func.now())
        except Exception as exc:
            logger.exception("Silo sync job %s failed", job_id)
            await db.rollback()
            await _update_job(status=SyncStatus.failed, error_message=_short_error(exc))


_BACKFILL_CHUNK = 50  # HTTP calls per chunk; commit + progress update after each

async def _backfill_plex_languages(user_id: int, connection_id: int, p_url: str, p_token: str, job_id: int | None = None) -> int:
    """Fetch full item detail from Plex for CollectionFiles that have no language data yet.

    Runs in its own DB session so the main sync connection is released before this
    long-running phase starts. Processes in chunks to avoid holding a transaction open
    across thousands of outbound HTTP calls.
    """
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        result = await db.execute(
            select(CollectionFile)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .where(
                Collection.user_id == user_id,
                CollectionFile.source == CollectionSource.plex,
                CollectionFile.connection_id == connection_id,
                CollectionFile.source_id.isnot(None),
                (CollectionFile.audio_languages == None) | (CollectionFile.audio_languages.cast(JSONB) == cast([], JSONB)),
            )
        )
        files = result.scalars().all()
        if not files:
            return 0

        total = len(files)
        print(f"  Backfilling language data for {total} Plex file(s)...")

        if job_id is not None:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=0, total_items=total, current_step="Backfilling file details"))
            await db.commit()

        sem = asyncio.Semaphore(10)

        async def _fetch_quality(cf: CollectionFile) -> tuple[int, dict]:
            async with sem:
                item = await plex.get_item(p_url, p_token, cf.source_id)
                if not item:
                    return cf.id, {}
                return cf.id, plex.extract_quality(item.get("Media", []))

        done = 0
        for chunk_start in range(0, total, _BACKFILL_CHUNK):
            chunk = files[chunk_start:chunk_start + _BACKFILL_CHUNK]
            cf_map = {cf.id: cf for cf in chunk}

            results = await asyncio.gather(*[_fetch_quality(cf) for cf in chunk], return_exceptions=True)

            for res in results:
                if isinstance(res, Exception):
                    continue
                cf_id, quality = res
                cf = cf_map.get(cf_id)
                if cf and quality:
                    if quality.get("audio_languages"):
                        cf.audio_languages = quality["audio_languages"]
                    if quality.get("subtitle_languages"):
                        cf.subtitle_languages = quality["subtitle_languages"]

            done += len(chunk)
            await db.commit()

            if job_id is not None:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                await db.commit()

        return total


# How long a PlexPendingPush row is kept around waiting for its echo before
# it's treated as stale. This only bounds how long a pending row survives to
# be matched against - the actual match still requires the echo's viewedAt to
# land within PLEX_CONFIRMED_RECONCILE_WINDOW of pushed_at, so widening this
# doesn't widen what counts as a match, it only affects how long we keep
# waiting (e.g. across a slow first pull) before giving up and letting a
# stale row be silently superseded by a genuinely new play (see GitHub #320).
PLEX_PENDING_PUSH_MAX_AGE = timedelta(hours=1)


async def _record_plex_pending_push(user_id: int, media_id: int) -> None:
    """Record that we just pushed a "watched" mark to Plex for (user_id,
    media_id), so a later history pull can recognize Plex's echo of it even
    when the original watch happened long before the push (see GitHub #320
    and PlexPendingPush's docstring). Upserts - one row per (user, media).

    Uses its own short-lived session rather than a caller-supplied one: every
    call site fires this from inside a concurrently-gathered push task, and
    AsyncSession isn't safe for concurrent use from multiple coroutines on
    the same session instance.
    """
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        stmt = insert(PlexPendingPush).values(
            user_id=user_id,
            media_id=media_id,
            pushed_at=utcnow(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["user_id", "media_id"],
            set_={"pushed_at": stmt.excluded.pushed_at},
        )
        await db.execute(stmt)
        await db.commit()


async def _push_plex_watched_and_record(conn: MediaServerConnection, sid: str, user_id: int, media_id: int) -> bool:
    """plex.mark_watched, then record a PlexPendingPush on success - see
    _record_plex_pending_push and GitHub #320."""
    ok = await plex.mark_watched(conn.url, conn.token, sid)
    if ok:
        await _record_plex_pending_push(user_id, media_id)
    return ok


async def _push_watched_back_to_source(
    db: AsyncSession,
    user_id: int,
    conn: MediaServerConnection,
    push_back: dict[int, str],
) -> int:
    """Push Scrob's existing watched state to ``conn`` for items that just
    appeared in its library (#420): something marked watched in Scrob before it
    was collected would otherwise stay unwatched on the server until a full push.

    Gated on the connection's own push_watched flag, and unlike the rest of a
    pull this is the one thing it pushes back - to the very server it just
    read, and only for items that server had no watch state for. Jellyfin/Emby
    get the original watch date; Plex's /:/scrobble has no timestamp parameter,
    so it stamps its own receipt time (see PlexPendingPush). Returns how many
    pushes succeeded.
    """
    if not push_back or not conn.push_watched or conn.type not in ("plex", "jellyfin", "emby", "silo"):
        return 0

    from routers.webhooks import mark_pushed_watched

    # One push per server item - a multi-episode file maps several media rows to one source_id.
    by_source_id: dict[str, int] = {}
    for media_id, source_id in push_back.items():
        by_source_id.setdefault(source_id, media_id)

    watched_at_by_media = (
        await _latest_watched_at(db, user_id, list(by_source_id.values()))
        if conn.type != "plex"
        else {}
    )
    sem = asyncio.Semaphore(20)

    async def _push_one(source_id: str, media_id: int) -> bool:
        async with sem:
            try:
                if conn.type == "plex":
                    return await _push_plex_watched_and_record(conn, source_id, user_id, media_id)
                # Registered before the call so the server's UserDataSaved echo
                # can't beat it (#247/#251).
                mark_pushed_watched(user_id, media_id)
                if conn.type == "silo":
                    return await silo.mark_watched(conn.url, conn.token, conn.server_user_id, source_id)
                push = jellyfin.mark_watched if conn.type == "jellyfin" else emby.mark_watched
                return await push(
                    conn.url, conn.token, conn.server_user_id, source_id,
                    played_at=watched_at_by_media.get(media_id),
                )
            except Exception:
                return False

    results = await asyncio.gather(*[_push_one(sid, mid) for sid, mid in by_source_id.items()])
    return sum(1 for ok in results if ok)


# How long a webhook-created (provisional) WatchEvent's watched_at — this
# server's receipt time for the completion webhook — can plausibly lag behind
# Plex's own recorded viewedAt for that same play, before this stops treating
# them as the same play. Bounded by webhook delivery/processing latency only,
# not by content runtime — unlike a runtime-based guess, this reflects the
# actual mechanism of the drift (see GitHub #135).
PLEX_WEBHOOK_RECONCILE_WINDOW = timedelta(minutes=10)

# Same idea, but for a *confirmed* (non-provisional) WatchEvent - e.g. one
# created directly by "mark as watched" in Scrob's own UI, not a webhook
# receipt estimate. Marking something watched pushes to every push-enabled
# connection synchronously, in the same request (see history.py's
# _push_watch_state) - so a Plex play that shows up within a couple minutes
# of an existing confirmed watch for the same media is almost certainly that
# same push echoing back, not an independent second viewing. Kept much
# tighter than the provisional window: unlike a webhook's receipt-time
# estimate (which is expected to drift), a confirmed event's own timestamp is
# already meaningful and shouldn't be treated as approximate over a wide
# window (see GitHub #320).
PLEX_CONFIRMED_RECONCILE_WINDOW = timedelta(minutes=2)
_PLEX_HISTORY_CHUNK = 200  # WatchEvents per commit, for a large first-time backfill


async def _backfill_plex_watch_history(
    user_id: int,
    connection_id: int,
    p_url: str,
    p_token: str,
    server_username: str | None,
    ratingkey_to_media: dict[str, int],
    job_id: int | None = None,
    window_minutes: int = 0,
) -> tuple[int, int]:
    """Import every distinct Plex play as its own WatchEvent, not just the most
    recent one — Plex's library-scan endpoints (get_movies/get_shows/get_episodes)
    only expose aggregate viewCount/lastViewedAt, which is why the regular
    sync_items() pass can only ever record a single WatchEvent per item
    (see GitHub #126). This uses Plex's actual per-play history endpoint instead,
    mirroring Trakt's /sync/history import.

    Every WatchEvent this function itself previously wrote has a watched_at
    computed identically from Plex's own viewedAt, so re-runs dedup those by an
    exact (media_id, watched_at) match — no tolerance needed, it's deterministic.
    The one non-deterministic case is a WatchEvent the real-time Plex webhook
    already wrote for this same play (see webhooks.py:_write_watch_event):
    its watched_at is this server's receipt time, not Plex's, so it can differ
    from the authoritative viewedAt here by a webhook-latency-sized gap. Those
    rows are marked provisional=True specifically so this function can find and
    correct the one that matches, instead of either exact-matching (missing it)
    or fuzzy-matching every existing play regardless of source (over-merging
    unrelated history — see GitHub #135's original fix attempt).

    Runs in its own DB session, same rationale as _backfill_plex_languages.
    ratingkey_to_media is built by the sync_items() calls that just ran (via
    their ratingkey_to_media_id out-param), not queried from CollectionFile —
    CollectionFile rows only ever exist when sync_collection is enabled, but
    watched-history sync is an independent setting, so relying on CollectionFile
    here would leave every play unmatched on a watched-only connection.

    Returns (new_events, reconciled, unmatched) for the caller to log.
    """
    from collections import defaultdict

    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        conn = await db.get(MediaServerConnection, connection_id)
        if not conn:
            return 0, 0, 0

        account_id = await plex.get_account_id(p_url, p_token, server_username) if server_username else None

        # Always a full pull, not bounded by a saved cursor - an incremental
        # cursor that advances on every run (even one that ends up matching
        # nothing, e.g. before server_username was configured correctly) can
        # permanently skip real history that was never actually imported.
        # Every previously-imported play still dedupes by exact (media_id,
        # watched_at) below, so re-scanning the full history each time is
        # safe, just not the cheapest possible option.
        history = await plex.get_history(p_url, p_token, since=None)
        history = [h for h in history if h.get("type") in ("movie", "episode")]
        if account_id is not None:
            history = [h for h in history if h.get("accountID") == account_id]
        elif len({h.get("accountID") for h in history if h.get("accountID") is not None}) > 1:
            print(
                f"  Plex history for connection {connection_id} spans multiple accounts and "
                f"no server_username is configured — plays from other users on this server "
                f"may be attributed to this connection. Configure a Plex username to scope this."
            )

        if not history:
            return 0, 0, 0

        if job_id is not None:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=0, total_items=len(history), current_step="Backfilling watch history"))
            await db.commit()

        we_res = await db.execute(
            select(WatchEvent.id, WatchEvent.media_id, WatchEvent.watched_at, WatchEvent.provisional, WatchEvent.original_watched_at)
            .where(WatchEvent.user_id == user_id)
        )
        confirmed_watched_by_media: dict[int, set[datetime]] = defaultdict(set)
        # media_id -> list of (event_id, watched_at) still awaiting reconciliation
        provisional_by_media: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
        # media_id -> times plays had before the user moved them to another
        # date (#406). Plex still reports such a play at its own viewedAt.
        original_by_media: dict[int, list[datetime]] = defaultdict(list)
        for event_id, media_id, watched_at, provisional, original_watched_at in we_res:
            if original_watched_at is not None:
                original_by_media[media_id].append(original_watched_at)
            if watched_at is None:
                continue
            if provisional:
                provisional_by_media[media_id].append((event_id, watched_at))
            else:
                confirmed_watched_by_media[media_id].add(watched_at)

        # window_minutes is the user's raw configured override (0 if unset) -
        # deliberately NOT the floored effective value the general dedup
        # setting uses elsewhere (core.watch_dedup.DEFAULT_DEDUP_WINDOW_MINUTES
        # = 5), which would otherwise widen PLEX_CONFIRMED_RECONCILE_WINDOW's
        # tuned 2-minute echo check by default and reintroduce #320 (a genuine
        # distinct play a few minutes after a confirmed one wrongly suppressed
        # as an echo). An explicit override only ever widens these two
        # reconcile windows beyond their tuned defaults, never narrows them.
        user_window = timedelta(minutes=window_minutes)
        provisional_window = max(PLEX_WEBHOOK_RECONCILE_WINDOW, user_window)
        confirmed_window = max(PLEX_CONFIRMED_RECONCILE_WINDOW, user_window)

        def _closest_provisional(media_id: int, watched_at: datetime) -> tuple[int, datetime] | None:
            candidates = provisional_by_media.get(media_id) or []
            in_range = [
                c for c in candidates
                if abs((watched_at - c[1]).total_seconds()) <= provisional_window.total_seconds()
            ]
            if not in_range:
                return None
            return min(in_range, key=lambda c: abs((watched_at - c[1]).total_seconds()))

        def _is_moved_play(media_id: int, watched_at: datetime) -> bool:
            # The original may itself be a webhook's estimate (a play moved
            # while still provisional), so it gets the webhook window.
            return any(
                abs((watched_at - original).total_seconds()) <= provisional_window.total_seconds()
                for original in original_by_media.get(media_id, ())
            )

        def _has_nearby_confirmed(media_id: int, watched_at: datetime) -> bool:
            candidates = confirmed_watched_by_media.get(media_id) or set()
            return any(
                abs((watched_at - c).total_seconds()) <= confirmed_window.total_seconds()
                for c in candidates
            )

        pp_res = await db.execute(
            select(PlexPendingPush.id, PlexPendingPush.media_id, PlexPendingPush.pushed_at)
            .where(
                PlexPendingPush.user_id == user_id,
                PlexPendingPush.pushed_at >= utcnow() - PLEX_PENDING_PUSH_MAX_AGE,
            )
        )
        # media_id -> list of (pending_push_id, pushed_at) still awaiting their echo
        pending_push_by_media: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
        for pp_id, media_id, pushed_at in pp_res:
            pending_push_by_media[media_id].append((pp_id, pushed_at))

        # Opportunistically clear out this user's pending-push rows that missed
        # their echo's reconcile window for good - nothing left to match them
        # against, and a rewatch of the same media later shouldn't be able to
        # accidentally match a push from long ago.
        await db.execute(
            delete(PlexPendingPush).where(
                PlexPendingPush.user_id == user_id,
                PlexPendingPush.pushed_at < utcnow() - PLEX_PENDING_PUSH_MAX_AGE,
            )
        )

        def _closest_pending_push(media_id: int, watched_at: datetime) -> tuple[int, datetime] | None:
            candidates = pending_push_by_media.get(media_id) or []
            in_range = [
                c for c in candidates
                if abs((watched_at - c[1]).total_seconds()) <= PLEX_CONFIRMED_RECONCILE_WINDOW.total_seconds()
            ]
            if not in_range:
                return None
            return min(in_range, key=lambda c: abs((watched_at - c[1]).total_seconds()))

        new_events = 0
        reconciled = 0
        unmatched = 0
        for i, entry in enumerate(history):
            media_id = ratingkey_to_media.get(str(entry.get("ratingKey")))
            if media_id is None:
                unmatched += 1
                continue
            viewed_at = entry.get("viewedAt")
            if not viewed_at:
                unmatched += 1
                continue
            watched_at = datetime.fromtimestamp(viewed_at, tz=timezone.utc).replace(tzinfo=None)

            if watched_at in confirmed_watched_by_media.get(media_id, ()):
                pass  # already recorded by a previous run of this same backfill
            elif _is_moved_play(media_id, watched_at):
                pass  # recorded, then moved to another date by the user
            elif (match := _closest_provisional(media_id, watched_at)) is not None:
                # Confirm the webhook's estimate with Plex's authoritative time,
                # rather than inserting a second row for the same play.
                match_id, match_watched_at = match
                await db.execute(
                    update(WatchEvent).where(WatchEvent.id == match_id).values(watched_at=watched_at, provisional=False)
                )
                provisional_by_media[media_id].remove(match)
                confirmed_watched_by_media[media_id].add(watched_at)
                reconciled += 1
            elif _has_nearby_confirmed(media_id, watched_at):
                # Echo of Scrob's own synchronous push (#320) - the existing
                # confirmed event's own watched_at is left as-is (it's the
                # user's own action time, more meaningful than Plex's
                # push-receipt time), just don't insert a second row for it.
                reconciled += 1
            elif (pp_match := _closest_pending_push(media_id, watched_at)) is not None:
                # Echo of a push whose original watch was recorded long
                # before it was pushed (#320) - too large a gap from the
                # existing confirmed event's own watched_at for
                # _has_nearby_confirmed above to catch, but close to when
                # this connection actually told Plex to mark it watched.
                # That existing event already covers this play; consume the
                # pending marker instead of inserting a second row.
                pp_id, _ = pp_match
                await db.execute(delete(PlexPendingPush).where(PlexPendingPush.id == pp_id))
                pending_push_by_media[media_id].remove(pp_match)
                reconciled += 1
            else:
                watch_event = WatchEvent(
                    user_id=user_id,
                    source="plex",
                    media_id=media_id,
                    watched_at=watched_at,
                    completed=True,
                    play_count=1,
                )
                db.add(watch_event)
                await db.flush()
                await record_rewatch_progress(db, user_id, media_id, watch_event.id)
                confirmed_watched_by_media[media_id].add(watched_at)
                new_events += 1

            if (i + 1) % _PLEX_HISTORY_CHUNK == 0:
                await db.commit()
                if job_id is not None:
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=i + 1, total_items=len(history)))
                    await db.commit()

        await db.commit()
        return new_events, reconciled, unmatched


def plex_sync_needs_library_scan(conn) -> bool:
    """Whether _run_plex_sync's per-library scan (movies/shows/episodes)
    should run at all. That scan only ever produces collection/watched/
    ratings data, so a connection with all three of those off - e.g. a
    watchlist-only pull - must skip it rather than re-fetching and
    iterating the user's entire Plex library just to throw the results
    away. The watchlist pull itself is a separate step that doesn't depend
    on this scan having run."""
    return bool(conn.sync_collection or conn.sync_watched or conn.sync_ratings)


async def run_plex_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_semaphore:
        await _run_plex_sync(user_id, job_id, movie_limit, show_limit, connection_id)


def _plex_watchlist_lock(connection_id: int) -> asyncio.Lock:
    return _plex_watchlist_locks.setdefault(connection_id, asyncio.Lock())


def _plex_watchlist_remote_map(remote_items: list[dict]) -> dict[str, dict]:
    """Typed key -> raw watchlist item for every remote entry with a TMDB
    guid. Entries without one can't match anything local, so they stay out
    of the reconcile entirely."""
    remote_by_key: dict[str, dict] = {}
    for item in remote_items:
        kind = item.get("type")
        if kind not in ("movie", "show"):
            continue
        tmdb_id: int | None = None
        for guid in item.get("Guid") or []:
            gid = guid.get("id", "")
            if gid.startswith("tmdb://"):
                try:
                    tmdb_id = int(gid[7:])
                except ValueError:
                    pass
        if tmdb_id is None:
            continue
        remote_by_key.setdefault(media_key(kind, tmdb_id), item)
    return remote_by_key


async def _load_local_watchlist_state(db: AsyncSession, user_id: int):
    """The native watchlist row (or None) plus typed key -> (media_id, title)
    for its TMDB-mapped movies and shows."""
    watchlist = await get_watchlist(db, user_id)
    local_by_key = await load_watchlist_keys(db, watchlist.id) if watchlist else {}
    return watchlist, local_by_key


async def _apply_local_watchlist_changes(
    db: AsyncSession,
    user_id: int,
    watchlist,
    local_by_key: dict[str, tuple[int, str]],
    plan,
    remote_by_key: dict[str, dict],
    tmdb_api_key: str | None,
) -> set[str]:
    """Apply the plan's local side. Returns the keys actually present
    afterwards: an import that failed stays out, so the baseline never
    records state that doesn't exist."""
    from models.lists import ListItem

    applied = set(local_by_key)

    if plan.add_local and not tmdb_api_key:
        print("  Warning: skipping Plex watchlist imports - no TMDB API key configured")
    elif plan.add_local:
        if not watchlist:
            watchlist = await get_or_create_watchlist(db, user_id)
        for key in sorted(plan.add_local):
            item = remote_by_key.get(key, {})
            kind, _, raw_id = key.partition(":")
            tmdb_id_item = int(raw_id)
            try:
                # A savepoint per item - db is the same session the caller
                # keeps using for language backfill and watch-history backfill
                # afterward, so one item's DB-level failure (e.g. an ON
                # CONFLICT mismatch) must not abort the whole shared
                # transaction and take those later steps down with it.
                async with db.begin_nested():
                    if kind == "movie":
                        media_result = await db.execute(
                            select(Media)
                            .where(Media.tmdb_id == tmdb_id_item, Media.media_type == MediaType.movie)
                            .order_by(Media.id)
                        )
                        media = media_result.scalars().first()
                        if not media:
                            d = await tmdb.get_movie(tmdb_id_item, api_key=tmdb_api_key)
                            media, _created = await create_media_safely(
                                db, tmdb_id_item, MediaType.movie,
                                title=d.get("title") or item.get("title", ""),
                                poster_path=tmdb.poster_url(d.get("poster_path")),
                                backdrop_path=tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
                                release_date=d.get("release_date"),
                                tmdb_rating=d.get("vote_average"),
                                overview=d.get("overview"),
                                adult=d.get("adult", False),
                            )
                    else:
                        media_result = await db.execute(
                            select(Media)
                            .where(Media.tmdb_id == tmdb_id_item, Media.media_type == MediaType.series)
                            .order_by(Media.id)
                        )
                        media = media_result.scalars().first()
                        if not media:
                            d = await tmdb.get_show(tmdb_id_item, api_key=tmdb_api_key)
                            media, _created = await create_media_safely(
                                db, tmdb_id_item, MediaType.series,
                                title=d.get("name") or item.get("title", ""),
                                poster_path=tmdb.poster_url(d.get("poster_path")),
                                backdrop_path=tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
                                release_date=d.get("first_air_date"),
                                tmdb_rating=d.get("vote_average"),
                                overview=d.get("overview"),
                                adult=d.get("adult", False),
                            )

                    # Idempotent against a concurrent add from the lists UI, which
                    # doesn't hold this connection's reconcile lock. uq_list_item was
                    # replaced by the uq_list_item_season expression index (#142) -
                    # ON CONFLICT ON CONSTRAINT needs a real constraint, not a bare
                    # index, so the conflict target is given as the matching
                    # expression list instead (verified against the actual index).
                    # The -1 must be a literal, not a bound parameter: once this
                    # statement's plan is executed 5+ times on the same connection,
                    # Postgres switches from a per-execution custom plan to a cached
                    # generic plan, which can no longer prove a coalesce(col, $N)
                    # bind param is the same expression as the index's
                    # coalesce(col, -1) - the arbiter match then silently fails with
                    # "no unique or exclusion constraint matching the ON CONFLICT
                    # specification" for every item after the 5th in a given run.
                    await db.execute(
                        insert(ListItem)
                        .values(list_id=watchlist.id, media_id=media.id)
                        .on_conflict_do_nothing(
                            index_elements=[ListItem.list_id, ListItem.media_id, func.coalesce(ListItem.season_number, literal_column("-1"))]
                        )
                    )
                applied.add(key)
            except Exception as exc:
                print(f"  Warning: failed to import Plex watchlist item {key}: {exc}")

    if plan.remove_local and watchlist:
        remove_ids = [local_by_key[key][0] for key in plan.remove_local if key in local_by_key]
        if remove_ids:
            await db.execute(
                ListItem.__table__.delete().where(
                    ListItem.list_id == watchlist.id,
                    ListItem.media_id.in_(remove_ids),
                    ListItem.season_number.is_(None),
                )
            )
        applied -= set(plan.remove_local)

    return applied


async def _apply_remote_watchlist_changes(
    conn,
    plan,
    local_by_key: dict[str, tuple[int, str]],
    remote_by_key: dict[str, dict],
) -> tuple[set[str], set[str]]:
    """Push the plan's remote side to Plex. Failed keys are reported back so
    the baseline keeps them pending and the next reconcile retries them."""
    failed_add: set[str] = set()
    failed_remove: set[str] = set()

    for key in sorted(plan.push_add):
        kind, _, raw_id = key.partition(":")
        _, title = local_by_key.get(key, (None, None))
        plex_type = "movie" if kind == "movie" else "show"
        try:
            rating_key = await plex.resolve_tmdb_ratingkey(conn.plex_account_token, int(raw_id), plex_type, title)
            if not rating_key:
                logger.warning(
                    "Could not resolve Plex ratingKey for %s (connection %s); will retry on the next reconcile",
                    key, conn.id,
                )
                failed_add.add(key)
                continue
            if not await plex.add_to_watchlist(conn.plex_account_token, rating_key):
                failed_add.add(key)
        except Exception as exc:
            logger.warning("Plex watchlist add failed for %s (connection %s): %s", key, conn.id, exc)
            failed_add.add(key)

    for key in sorted(plan.push_remove):
        # push_remove keys are on the remote by definition, so the fetched
        # item usually carries its own ratingKey; resolving is the fallback.
        item = remote_by_key.get(key) or {}
        rating_key = item.get("ratingKey")
        try:
            if not rating_key:
                kind, _, raw_id = key.partition(":")
                plex_type = "movie" if kind == "movie" else "show"
                rating_key = await plex.resolve_tmdb_ratingkey(conn.plex_account_token, int(raw_id), plex_type, item.get("title"))
            if not rating_key or not await plex.remove_from_watchlist(conn.plex_account_token, rating_key):
                failed_remove.add(key)
        except Exception as exc:
            logger.warning("Plex watchlist remove failed for %s (connection %s): %s", key, conn.id, exc)
            failed_remove.add(key)

    return failed_add, failed_remove


async def _reconcile_plex_watchlist(user_id: int, connection_id: int, tmdb_api_key: str | None) -> None:
    """Reconcile the Plex account watchlist with the native Scrob watchlist in
    both directions, against this connection's last-synced baseline (see
    core/watchlist_reconcile.py for the semantics).

    The pull job and the full push job both call this, and it honors both
    direction flags itself, so it doesn't matter which job runs first.
    Never raises: failures log a warning and leave the baseline alone so
    the next run retries.

    Runs in its own DB session, same rationale as _backfill_plex_languages -
    when called from the main collection/watched sync pass, sharing that
    session (which has by then executed tens of thousands of statements)
    was observed to make some of this function's own inserts spuriously
    fail their ON CONFLICT match against a real, verified-correct index,
    for reasons that couldn't be reproduced in isolation. A connection this
    function's own is unaffected."""
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        conn = await db.get(MediaServerConnection, connection_id)
        if not conn:
            return

        pull_enabled = bool(conn.plex_sync_watchlist)
        push_enabled = bool(conn.plex_push_watchlist)
        if not (pull_enabled or push_enabled):
            return

        async with _plex_watchlist_lock(conn.id), watchlist_lock(user_id):
            try:
                # A concurrent job may have reconciled while we waited on the
                # lock, and conn was loaded well before it. Re-read the baseline.
                baseline_result = await db.execute(
                    select(MediaServerConnection.plex_watchlist_synced_keys).where(
                        MediaServerConnection.id == conn.id
                    )
                )
                baseline = baseline_result.scalar_one_or_none()

                print(f"  Fetching Plex watchlist...")
                remote_items = await plex.get_watchlist(conn.plex_account_token)
                print(f"  {len(remote_items)} items in Plex watchlist")
                remote_by_key = _plex_watchlist_remote_map(remote_items)

                watchlist, local_by_key = await _load_local_watchlist_state(db, user_id)
                if watchlist is None and baseline is not None:
                    # The native watchlist is missing (it can't be deleted in the UI,
                    # but "clear all lists" removes it). Without this reset,
                    # every baseline key would read as a local deletion and wipe
                    # the user's real Plex watchlist. Start over instead.
                    baseline = None

                plan = plan_watchlist_reconcile(
                    local_by_key.keys(),
                    remote_by_key.keys(),
                    baseline,
                    pull_enabled=pull_enabled,
                    push_enabled=push_enabled,
                )
                if plan.suppressed:
                    logger.warning(
                        "Plex watchlist reconcile suppressed for connection %s: %s. Not acting on a fetch "
                        "that may be truncated. If the removals are real, remove the items from the list "
                        "in Scrob, or toggle watchlist sync off and on to rebuild from a fresh baseline.",
                        conn.id, plan.suppressed_reason,
                    )
                    return

                applied_local = await _apply_local_watchlist_changes(
                    db, user_id, watchlist, local_by_key, plan, remote_by_key, tmdb_api_key
                )
                failed_add, failed_remove = await _apply_remote_watchlist_changes(
                    conn, plan, local_by_key, remote_by_key
                )

                if push_enabled:
                    new_baseline = compute_new_baseline(
                        applied_local, failed_push_add=failed_add, failed_push_remove=failed_remove
                    )
                else:
                    failed_local = set(plan.add_local) - applied_local
                    new_baseline = compute_pull_only_baseline(remote_by_key.keys(), failed_add_local=failed_local)
                await db.execute(
                    update(MediaServerConnection)
                    .where(MediaServerConnection.id == conn.id)
                    .values(plex_watchlist_synced_keys=new_baseline)
                )
                await db.commit()
                print(
                    f"  Plex watchlist reconcile complete: "
                    f"+{len(plan.add_local)}/-{len(plan.remove_local)} local, "
                    f"+{len(plan.push_add) - len(failed_add)}/-{len(plan.push_remove) - len(failed_remove)} on Plex"
                )
            except Exception as exc:
                print(f"  Warning: Plex watchlist reconcile failed: {exc}")
                await db.rollback()


async def _plex_token_is_scoped_users(db: AsyncSession, conn: MediaServerConnection) -> bool:
    """Whether conn.token belongs to the Plex user named in conn.server_username,
    so the token's own watched flags can be trusted for that user (#531).
    Any doubt (plex.tv unreachable, unknown account) answers False, which keeps
    the account-scoped play-history path as the only watched source."""
    from routers.auth import _get_plex_client_identifier

    try:
        client_id = await _get_plex_client_identifier(db)
        account = await plex.get_account(client_id, conn.token)
    except Exception as exc:
        logger.warning("Could not identify the owner of Plex connection %s's token: %s", conn.id, exc)
        return False
    return plex.account_matches_username(account, conn.server_username)


async def _run_plex_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    print(f"Starting Plex sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await _mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Pulling library",
            ):
                print(f"Plex sync job {job_id} was cancelled before it started - skipping")
                return

            if connection_id is not None:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.id == connection_id,
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "plex",
                    )
                )
            else:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "plex",
                    ).order_by(MediaServerConnection.id.asc()).limit(1)
                )
            conn = conn_result.scalar_one_or_none()

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            if not conn or not conn.url or not conn.token:
                err = "Missing Plex connection (URL or Token)"
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            p_url = conn.url
            p_token = conn.token

            # Plex's bulk library-listing endpoints (get_movies/get_shows/get_episodes)
            # only ever return viewCount/lastViewedAt/userRating for whichever account
            # the token itself belongs to - there's no per-Home-user view of that data,
            # unlike Jellyfin/Emby's admin-key-plus-user-id model. A connection scoped
            # to a specific Home user via server_username can share the same token as
            # another connection (e.g. the server owner's own), so trusting this bulk
            # watched-status data here would silently attribute the token owner's own
            # plays to whichever Scrob account this connection belongs to.
            # _backfill_plex_watch_history below is the one watched-status path that's
            # actually account-scoped (via Plex's real per-play history + account_id
            # filtering), so it stays the sole source of truth whenever server_username
            # is set - this only affects the redundant bulk pass, not sync_watched
            # itself, which still gates the (correct) backfill call further down.
            #
            # That only matters when the token belongs to someone else, though.
            # When it is the scoped user's own token, the bulk data is theirs, and
            # it is the only place a title marked watched by hand in Plex shows up:
            # marking played creates no entry in the play history (#531).
            plex_watched_state_is_reliable = conn.sync_watched and (
                not conn.server_username
                or await _plex_token_is_scoped_users(db, conn)
            )

            print(f"  Fetching Plex libraries...")
            libraries = await plex.get_libraries(p_url, p_token)

            sel_result = await db.execute(
                select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
            )
            selected_keys = {row.library_key for row in sel_result.scalars().all()}
            if selected_keys:
                libraries = [lib for lib in libraries if lib.get("key") in selected_keys]

            did_library_scan = plex_sync_needs_library_scan(conn)
            if not did_library_scan:
                print("  Skipping library scan - collection/watched/ratings sync are all disabled for this connection")
                libraries = []

            print(f"  Found {len(libraries)} libraries to sync")
            stats = {"movies": 0, "episodes": 0, "ratings": 0, "skipped": 0, "errors": 0}
            all_warnings: list[dict] = []
            total_discovered = 0
            _new_watched: set[int] = set()
            _new_ratings: RatingChanges = {}
            _new_collected: set[int] = set()
            _push_back: dict[int, str] = {}
            _seen_collection_source_ids: set[str] = set()
            # ratingKey -> media_id, accumulated across every movie/show library this
            # run so _backfill_plex_watch_history can resolve play history afterward —
            # built here (not via CollectionFile) since it must exist even when
            # sync_collection is off, as watched-history sync doesn't depend on it.
            _plex_ratingkey_to_media: dict[str, int] = {}
            ratings_result = await db.execute(
                select(Rating).where(
                    Rating.user_id == user_id,
                    Rating.episode_order.is_(None),
                )
            )
            existing_ratings = {
                (rating.media_id, rating.season_number): rating
                for rating in ratings_result.scalars().all()
            }

            for lib in libraries:
                lib_type = lib.get("type")
                lib_key = lib.get("key")
                lib_title = lib.get("title")
                print(f"  Processing library: {lib_title} ({lib_type})")

                if lib_type == "movie":
                    items = await plex.get_movies(p_url, p_token, lib_key)
                    if movie_limit:
                        items = items[:movie_limit]

                    movies_without_tmdb = [
                        m for m in items
                        if not plex.extract_tmdb_id(m.get("Guid", []))
                        and (plex.extract_imdb_id(m.get("Guid", [])) or m.get("title"))
                    ]
                    if movies_without_tmdb:
                        print(f"    Resolving {len(movies_without_tmdb)} movies via IMDb/title fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_movie_tmdb_id(m: dict) -> None:
                            async with semaphore:
                                guids = m.get("Guid", [])
                                imdb_id = plex.extract_imdb_id(guids)
                                try:
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("movie_results"):
                                            tid = res["movie_results"][0]["id"]
                                            m.setdefault("Guid", []).append({"id": f"tmdb://{tid}"})
                                            return
                                    title = m.get("title")
                                    year = m.get("year")
                                    if title:
                                        res = await tmdb.search_movies(title, year=year, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            best = res["results"][0]
                                            for r in res["results"]:
                                                if r.get("title", "").lower() == title.lower():
                                                    best = r
                                                    break
                                            tid = best["id"]
                                            m.setdefault("Guid", []).append({"id": f"tmdb://{tid}"})
                                except Exception as e:
                                    print(f"    Could not resolve movie '{m.get('title')}': {e}")

                        await asyncio.gather(*[resolve_movie_tmdb_id(m) for m in movies_without_tmdb])

                    total_discovered += len(items)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling movies"))
                    await db.commit()

                    w = await sync_items(items, MediaType.movie, CollectionSource.plex, db, stats, user_id, job_id, api_key=tmdb_api_key,
                        sync_collection=conn.sync_collection, sync_watched=plex_watched_state_is_reliable, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        ratingkey_to_media_id=_plex_ratingkey_to_media, seen_source_ids=_seen_collection_source_ids)
                    all_warnings.extend(w)

                elif lib_type == "show":
                    shows = await plex.get_shows(p_url, p_token, lib_key)
                    if show_limit:
                        shows = shows[:show_limit]

                    series_tmdb_map = {
                        s.get("ratingKey"): plex.extract_tmdb_id(plex.get_guids(s))
                        for s in shows if plex.extract_tmdb_id(plex.get_guids(s))
                    }

                    shows_without_tmdb = [
                        s for s in shows
                        if s.get("ratingKey") not in series_tmdb_map
                        and (plex.extract_tvdb_id(plex.get_guids(s)) or plex.extract_imdb_id(plex.get_guids(s)))
                    ]

                    if shows_without_tmdb:
                        print(f"    Resolving {len(shows_without_tmdb)} shows via TVDB/IMDb fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_show_tmdb_id(s: dict) -> None:
                            async with semaphore:
                                guids = plex.get_guids(s)
                                tvdb_id = plex.extract_tvdb_id(guids)
                                imdb_id = plex.extract_imdb_id(guids)
                                try:
                                    if tvdb_id:
                                        res = await tmdb.find_by_external_id(tvdb_id, "tvdb_id", api_key=tmdb_api_key)
                                        if res.get("tv_results"):
                                            series_tmdb_map[s["ratingKey"]] = res["tv_results"][0]["id"]
                                            return
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("tv_results"):
                                            series_tmdb_map[s["ratingKey"]] = res["tv_results"][0]["id"]
                                            return
                                    title = s.get("title") or s.get("titleSort")
                                    if title:
                                        res = await tmdb.search_shows(title, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            series_tmdb_map[s["ratingKey"]] = res["results"][0]["id"]
                                except Exception as e:
                                    print(f"    Could not resolve show '{s.get('title')}': {e}")

                        await asyncio.gather(*[resolve_show_tmdb_id(s) for s in shows_without_tmdb])

                    total_discovered += len(series_tmdb_map)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling shows"))
                    await db.commit()

                    print(f"    Mapping {len(series_tmdb_map)} shows to TMDB...")
                    show_map, show_id_to_tmdb = await sync_shows_batch(
                        series_tmdb_map, db, api_key=tmdb_api_key
                    )
                    print(f"    Mapped {len(show_map)}/{len(series_tmdb_map)} shows.")

                    if conn.sync_ratings:
                        seasons = await plex.get_seasons(p_url, p_token, lib_key)
                        show_titles = {
                            str(show.get("ratingKey")): str(show.get("title") or "")
                            for show in shows
                        }
                        rated_seasons = [
                            season
                            for season in seasons
                            if season.get("userRating") is not None
                        ]
                        total_discovered += len(rated_seasons)
                        for season in rated_seasons:
                            parent_key = str(season.get("parentRatingKey") or "")
                            show_id = show_map.get(parent_key)
                            show_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            season_number = season.get("index")
                            if show_tmdb_id is None or season_number is None:
                                stats["skipped"] += 1
                                continue
                            try:
                                async with db.begin_nested():
                                    media = await _get_or_create_series_rating_media(
                                        db,
                                        show_tmdb_id,
                                        show_titles.get(parent_key, ""),
                                        tmdb_api_key,
                                    )
                                    key = (media.id, int(season_number))
                                    rating_value = float(season["userRating"])
                                    current = existing_ratings.get(key)
                                    if current and current.rating == rating_value:
                                        stats["skipped"] += 1
                                        continue
                                    if current:
                                        current.rating = rating_value
                                        current.rated_at = utcnow()
                                    else:
                                        current = Rating(
                                            user_id=user_id,
                                            media_id=media.id,
                                            season_number=int(season_number),
                                            rating=rating_value,
                                        )
                                        db.add(current)
                                        existing_ratings[key] = current
                                    _new_ratings[key] = rating_value
                                    stats["ratings"] += 1
                            except Exception as exc:
                                logger.warning(
                                    "Error importing Plex season rating show=%s season=%s: %s",
                                    show_tmdb_id,
                                    season_number,
                                    exc,
                                )
                                stats["errors"] += 1

                        # Whole-show ratings (Plex lets you rate a series itself, not
                        # just its seasons/episodes) - same shape as a season rating
                        # but with season_number=None, matching how the app's own
                        # "rate this show" action on the show's main page stores it.
                        rated_shows = [show for show in shows if show.get("userRating") is not None]
                        total_discovered += len(rated_shows)
                        for show in rated_shows:
                            show_key = str(show.get("ratingKey") or "")
                            show_id = show_map.get(show_key)
                            show_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            if show_tmdb_id is None:
                                stats["skipped"] += 1
                                continue
                            try:
                                async with db.begin_nested():
                                    media = await _get_or_create_series_rating_media(
                                        db,
                                        show_tmdb_id,
                                        show_titles.get(show_key, ""),
                                        tmdb_api_key,
                                    )
                                    key = (media.id, None)
                                    rating_value = float(show["userRating"])
                                    current = existing_ratings.get(key)
                                    if current and current.rating == rating_value:
                                        stats["skipped"] += 1
                                        continue
                                    if current:
                                        current.rating = rating_value
                                        current.rated_at = utcnow()
                                    else:
                                        current = Rating(
                                            user_id=user_id,
                                            media_id=media.id,
                                            season_number=None,
                                            rating=rating_value,
                                        )
                                        db.add(current)
                                        existing_ratings[key] = current
                                    _new_ratings[key] = rating_value
                                    stats["ratings"] += 1
                            except Exception as exc:
                                logger.warning(
                                    "Error importing Plex show rating show=%s: %s",
                                    show_tmdb_id,
                                    exc,
                                )
                                stats["errors"] += 1

                    unmatched_shows = [s for s in shows if str(s.get("ratingKey")) not in show_map]
                    for s in ([] if conn.ignore_unmatched else unmatched_shows):
                        all_warnings.append({
                            "title": s.get("title"),
                            "media_type": "series",
                            "source_id": str(s.get("ratingKey")),
                            "plex_guids": [g.get("id", "") for g in plex.get_guids(s) if isinstance(g, dict)],
                            "reason": "Unmatched on source — no TMDB ID available for the series",
                        })

                    print(f"    Fetching episodes for {lib_title}...")
                    items = await plex.get_episodes(p_url, p_token, lib_key)
                    filtered_episodes = [i for i in items if str(i.get("grandparentRatingKey")) in show_map]
                    unmatched_ratingkeys = {str(s.get("ratingKey")) for s in shows if str(s.get("ratingKey")) not in show_map}
                    unmatched_series_episodes = [i for i in items if str(i.get("grandparentRatingKey")) in unmatched_ratingkeys]

                    total_discovered = total_discovered - len(series_tmdb_map) + len(filtered_episodes) + len(unmatched_series_episodes)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered, current_step="Pulling episodes"))
                    await db.commit()

                    w = await sync_items(
                        filtered_episodes, MediaType.episode, CollectionSource.plex,
                        db, stats, user_id, job_id, show_map,
                        api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                        sync_collection=conn.sync_collection, sync_watched=plex_watched_state_is_reliable, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                        ratingkey_to_media_id=_plex_ratingkey_to_media, seen_source_ids=_seen_collection_source_ids,
                    )
                    all_warnings.extend(w)

                    if unmatched_series_episodes:
                        w = await sync_items(
                            unmatched_series_episodes, MediaType.episode, CollectionSource.plex,
                            db, stats, user_id, job_id, {},
                            api_key=tmdb_api_key, show_id_to_tmdb={},
                            sync_collection=conn.sync_collection, sync_watched=plex_watched_state_is_reliable, sync_ratings=conn.sync_ratings, ignore_unmatched=conn.ignore_unmatched,
                            new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id, push_back=_push_back,
                            ratingkey_to_media_id=_plex_ratingkey_to_media, seen_source_ids=_seen_collection_source_ids,
                        )
                        all_warnings.extend(w)

            # ── Plex watchlist ↔ Scrob list ──────────────────────────────────
            if conn.plex_sync_watchlist:
                await _reconcile_plex_watchlist(user_id, conn.id, tmdb_api_key)

            backfilled = await _backfill_plex_languages(user_id, conn.id, p_url, p_token, job_id)
            if backfilled:
                print(f"Plex sync job {job_id}: backfilled language data for {backfilled} file(s).")

            if conn.sync_watched:
                new_events, reconciled, unmatched = await _backfill_plex_watch_history(
                    user_id, conn.id, p_url, p_token, conn.server_username, _plex_ratingkey_to_media, job_id,
                    window_minutes=(settings.duplicate_watch_window_minutes or 0) if settings else 0,
                )
                if new_events or reconciled or unmatched:
                    print(
                        f"Plex sync job {job_id}: backfilled {new_events} historical play(s), "
                        f"reconciled {reconciled} webhook estimate(s) ({unmatched} unmatched)."
                    )

            # After the history backfill above, so it never sees this push's echo
            # in the same run - the pending-push record it leaves handles the next.
            pushed_back = await _push_watched_back_to_source(db, user_id, conn, _push_back)
            if pushed_back:
                print(f"Plex sync job {job_id}: pushed watched state for {pushed_back} newly collected item(s).")

            if conn.sync_collection and did_library_scan and not movie_limit and not show_limit:
                removed_media_ids = await _remove_stale_collection_files(
                    db, user_id, CollectionSource.plex, conn.id, _seen_collection_source_ids,
                )
                if removed_media_ids:
                    stats["removed"] = len(removed_media_ids)
                    await db.commit()
                    print(f"Plex sync job {job_id}: removed {len(removed_media_ids)} item(s) no longer in Plex.")

            await _prune_obsolete_progress(db, user_id)

            print(f"Plex sync job {job_id} completed. Stats: {stats}")
            # A pull only populates scrob's own data — it never automatically pushes to
            # other connections; users push explicitly per-service (the "Push" buttons).
            # The watchlist reconcile above is the one exception: it honors this
            # connection's own plex_push_watchlist flag in both jobs, so pull/push
            # scheduling order can't resurrect items removed on the other side.
            all_warnings = await _stamp_matched_show_warnings(db, user_id, all_warnings)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats=stats, warnings=all_warnings or None, updated_at=func.now()))
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            _apply_default_episode_order_bg(user_id, _new_collected)
        except SyncCancelled:
            print(f"Plex sync job {job_id} cancelled")
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now()))
            await db.commit()
        except Exception as e:
            print(f"Plex sync job {job_id} failed: {e}")
            import traceback
            traceback.print_exc()
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


def _parse_nuvio_tmdb_id(content_id: object) -> int | None:
    value = str(content_id or "")
    if not value.startswith("tmdb:"):
        return None
    try:
        return int(value[5:])
    except ValueError:
        return None


async def _resolve_nuvio_tmdb_ids(
    records: list[dict],
    db: AsyncSession,
    user_id: int,
    api_key: str,
    source: CollectionSource = CollectionSource.nuvio,
) -> dict[str, int]:
    content_types: dict[str, str] = {}
    resolved: dict[str, int] = {}
    for record in records:
        content_id = str(record.get("content_id") or "").strip()
        if not content_id:
            continue
        if tmdb_id := _parse_nuvio_tmdb_id(content_id):
            resolved[content_id] = tmdb_id
        elif re.fullmatch(r"tt\d+", content_id, flags=re.IGNORECASE):
            content_types.setdefault(content_id, str(record.get("content_type") or "").lower())

    unresolved = set(content_types) - set(resolved)
    if unresolved:
        existing_result = await db.execute(
            select(CollectionFile.source_id, Media.tmdb_id)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .join(Media, Media.id == Collection.media_id)
            .where(
                Collection.user_id == user_id,
                CollectionFile.source == source,
                Media.tmdb_id.isnot(None),
            )
        )
        for source_id, tmdb_id in existing_result.all():
            parts = str(source_id).split(":")
            if len(parts) >= 2 and parts[1] in unresolved:
                resolved[parts[1]] = int(tmdb_id)
        unresolved -= set(resolved)

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def resolve_imdb_id(content_id: str) -> None:
        async with semaphore:
            try:
                result = await tmdb.find_by_external_id(content_id, "imdb_id", api_key=api_key)
                result_key = "movie_results" if content_types[content_id] == "movie" else "tv_results"
                matches = result.get(result_key) or []
                if matches and matches[0].get("id") is not None:
                    resolved[content_id] = int(matches[0]["id"])
            except Exception as exc:
                logger.warning(
                    "Failed to resolve Nuvio IMDb ID %s through TMDB: %s",
                    content_id,
                    exc,
                )

    if unresolved:
        await asyncio.gather(*(resolve_imdb_id(content_id) for content_id in sorted(unresolved)))
        logger.info(
            "Resolved %s/%s new Nuvio IMDb IDs through TMDB",
            len(unresolved & set(resolved)),
            len(unresolved),
        )
    return resolved


def _nuvio_datetime(epoch_ms: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(epoch_ms) / 1000, tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _normalize_nuvio_item(
    record: dict,
    profile_id: int,
    watched: bool = False,
    tmdb_id: int | None = None,
) -> tuple[MediaType, dict] | None:
    tmdb_id = tmdb_id or _parse_nuvio_tmdb_id(record.get("content_id"))
    if tmdb_id is None:
        return None

    content_type = str(record.get("content_type") or "").lower()
    season = record.get("season")
    episode = record.get("episode")
    is_episode = content_type == "series" and season is not None and episode is not None
    if content_type == "movie":
        media_type = MediaType.movie
    elif is_episode:
        media_type = MediaType.episode
    elif content_type == "series":
        media_type = MediaType.series
    else:
        return None

    content_id = str(record["content_id"])
    source_id = f"{profile_id}:{content_id}"
    if is_episode:
        source_id = f"{source_id}:s{season}e{episode}"
    last_played = _nuvio_datetime(record.get("watched_at") or record.get("last_watched"))
    title = record.get("title") or record.get("name") or content_id
    # Only a library record is a "collected" event; watched/progress records
    # carry no add date of their own.
    added_at = None if watched else record.get("added_at")

    item = {
        "Id": source_id,
        "NuvioAddedAt": added_at,
        "Name": title,
        "ProviderIds": {} if is_episode else {"Tmdb": str(tmdb_id)},
        "MediaStreams": [],
        "Path": None,
        "SeriesId": content_id if is_episode else None,
        "SeriesName": title if is_episode else None,
        "ParentIndexNumber": int(season) if season is not None else None,
        "IndexNumber": int(episode) if episode is not None else None,
        "UserData": {
            "Played": watched,
            "PlayCount": 1 if watched else 0,
            "LastPlayedDate": last_played.isoformat() if last_played else None,
        },
    }
    return media_type, item


async def _apply_nuvio_watch_history(
    db: AsyncSession,
    user_id: int,
    rows: list[dict],
    show_map: dict[str, int],
    tmdb_ids: dict[str, int],
    *,
    source: str = "nuvio",
    include_unknown_dates: bool = False,
    dedupe_by_media_id_only: bool = False,
) -> set[int]:
    # Only movies are "standalone" watch targets. A show-level row (no
    # season/episode) is a rollup of its episodes and is skipped below, so it
    # never needs a Media lookup here. See #358.
    standalone_tmdb_ids = {
        tmdb_id
        for row in rows
        if str(row.get("content_type") or "").lower() == "movie"
        if (tmdb_id := tmdb_ids.get(str(row.get("content_id") or ""))) is not None
    }
    standalone_by_key: dict[tuple[MediaType, int], Media] = {}
    if standalone_tmdb_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(
                Media.media_type == MediaType.movie,
                Media.tmdb_id.in_(chunk),
            ),
            list(standalone_tmdb_ids),
        )
        standalone_by_key = {
            (media.media_type, media.tmdb_id): media
            for media in rows_found
            if media.tmdb_id is not None
        }

    show_ids = set(show_map.values())
    episodes_by_key: dict[tuple[int, int, int], Media] = {}
    if show_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(
                Media.media_type == MediaType.episode,
                Media.show_id.in_(chunk),
            ),
            list(show_ids),
        )
        episodes_by_key = {
            (media.show_id, media.season_number, media.episode_number): media
            for media in rows_found
            if media.show_id is not None
            and media.season_number is not None
            and media.episode_number is not None
        }

    candidates: list[tuple[Media, datetime | None]] = []
    for row in rows:
        content_id = str(row.get("content_id") or "")
        tmdb_id = tmdb_ids.get(content_id)
        watched_at = _nuvio_datetime(row.get("watched_at"))
        if tmdb_id is None or (watched_at is None and not include_unknown_dates):
            continue
        content_type = str(row.get("content_type") or "").lower()
        season = row.get("season")
        episode = row.get("episode")
        if content_type == "movie":
            media = standalone_by_key.get((MediaType.movie, tmdb_id))
        elif season is None or episode is None:
            # A show-level "watched" row (no season/episode) is a rollup of its
            # episodes, not a watchable item - recording it would create a
            # bogus series-level watch event alongside the real episode ones.
            # See #358.
            continue
        else:
            show_id = show_map.get(content_id)
            media = (
                episodes_by_key.get((show_id, int(season), int(episode)))
                if show_id is not None
                else None
            )
        if media is not None:
            candidates.append((media, watched_at))

    if not candidates:
        return set()
    media_ids = {media.id for media, _ in candidates}
    existing_by_media: dict[int, list[datetime | None]] = {}
    media_id_list = list(media_ids)
    for i in range(0, len(media_id_list), _MAX_IN_PARAMS):
        existing_result = await db.execute(
            select(WatchEvent.media_id, WatchEvent.watched_at, WatchEvent.original_watched_at).where(
                WatchEvent.user_id == user_id,
                WatchEvent.media_id.in_(media_id_list[i : i + _MAX_IN_PARAMS]),
            )
        )
        for existing_media_id, existing_watched_at, original_watched_at in existing_result.all():
            existing_by_media.setdefault(existing_media_id, []).append(existing_watched_at)
            # A play moved to another date still exists at its old time on the source.
            if original_watched_at is not None:
                existing_by_media[existing_media_id].append(original_watched_at)

    window_minutes = await get_dedup_window_minutes(db, user_id)
    added_media_ids: set[int] = set()
    new_events: list[WatchEvent] = []
    for media, watched_at in candidates:
        times = existing_by_media.get(media.id, [])
        if dedupe_by_media_id_only:
            if times:
                continue
        elif watched_at is None:
            if any(t is None for t in times):
                continue
        elif is_duplicate_watch_time({media.id: [t for t in times if t is not None]}, media.id, watched_at, window_minutes):
            continue
        event = WatchEvent(
            user_id=user_id,
            source=source,
            media_id=media.id,
            watched_at=watched_at,
            completed=True,
            play_count=1,
            progress_percent=1.0,
        )
        db.add(event)
        new_events.append(event)
        # Keep in sync - a duplicate row later in the same batch must still be
        # caught, or it'd create a second WatchEvent for it in one sync run.
        existing_by_media.setdefault(media.id, []).append(watched_at)
        added_media_ids.add(media.id)
    await db.commit()
    for event in new_events:
        await record_rewatch_progress(db, user_id, event.media_id, event.id)
    if new_events:
        await db.commit()
    return added_media_ids


async def _apply_nuvio_progress(
    db: AsyncSession,
    user_id: int,
    rows: list[dict],
    show_map: dict[str, int],
    tmdb_ids: dict[str, int],
) -> None:
    movie_tmdb_ids = {
        tmdb_id
        for row in rows
        if str(row.get("content_type") or "").lower() == "movie"
        if (tmdb_id := tmdb_ids.get(str(row.get("content_id") or ""))) is not None
    }
    movies_by_tmdb: dict[int, Media] = {}
    if movie_tmdb_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(Media.media_type == MediaType.movie, Media.tmdb_id.in_(chunk)),
            list(movie_tmdb_ids),
        )
        movies_by_tmdb = {media.tmdb_id: media for media in rows_found if media.tmdb_id is not None}

    show_ids = set(show_map.values())
    episodes_by_key: dict[tuple[int, int, int], Media] = {}
    if show_ids:
        rows_found = await _select_in_chunks(
            db,
            lambda chunk: select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(chunk)),
            list(show_ids),
        )
        episodes_by_key = {
            (media.show_id, media.season_number, media.episode_number): media
            for media in rows_found
            if media.show_id is not None and media.season_number is not None and media.episode_number is not None
        }

    media_rows: list[tuple[dict, Media]] = []
    for row in rows:
        content_id = str(row.get("content_id") or "")
        tmdb_id = tmdb_ids.get(content_id)
        if tmdb_id is None:
            continue
        if str(row.get("content_type") or "").lower() == "movie":
            media = movies_by_tmdb.get(tmdb_id)
        else:
            season = row.get("season")
            episode = row.get("episode")
            show_id = show_map.get(content_id)
            media = (
                episodes_by_key.get((show_id, int(season), int(episode)))
                if show_id is not None and season is not None and episode is not None
                else None
            )
        if media is not None:
            media_rows.append((row, media))

    if not media_rows:
        return

    media_ids = {media.id for _, media in media_rows}
    existing_rows = await _select_in_chunks(
        db,
        lambda chunk: select(PlaybackProgress).where(
            PlaybackProgress.user_id == user_id,
            PlaybackProgress.media_id.in_(chunk),
        ),
        list(media_ids),
    )
    existing = {progress.media_id: progress for progress in existing_rows}

    for row, media in media_rows:
        try:
            position_ms = max(0, int(row.get("position") or 0))
            duration_ms = max(0, int(row.get("duration") or 0))
        except (TypeError, ValueError):
            continue
        if duration_ms <= 0:
            continue
        progress_percent = min(1.0, position_ms / duration_ms)
        progress = existing.get(media.id)
        if progress_percent >= 0.05:
            updated_at = _nuvio_datetime(row.get("last_watched")) or utcnow()
            if progress:
                progress.progress_percent = progress_percent
                progress.progress_seconds = position_ms // 1000
                progress.updated_at = updated_at
            else:
                progress = PlaybackProgress(
                    user_id=user_id,
                    media_id=media.id,
                    progress_percent=progress_percent,
                    progress_seconds=position_ms // 1000,
                    updated_at=updated_at,
                )
                db.add(progress)
                existing[media.id] = progress
        elif progress:
            await db.delete(progress)
            existing.pop(media.id, None)
    await db.commit()


# A resume position stamped within this grace window after a completed watch is
# only pruned if its position is near the end of the media (_TAIL_PROGRESS_THRESHOLD),
# heuristically treated as a client reporting its final position / tail out of order
# as playback finishes.
#
# Limitation: this heuristic cannot distinguish a client tail report from a genuine
# rewatch where the user immediately restarted and seeked past the threshold within
# the grace window; such seeked rewatches will be pruned. Genuine newer rewatches
# with progress below this threshold within the window, or any rewatch dated after
# the grace window, are preserved.
_OBSOLETE_PROGRESS_GRACE = timedelta(minutes=5)
_TAIL_PROGRESS_THRESHOLD = TAIL_PROGRESS_THRESHOLD
_GUARDED_DELETE_BATCH = 400


async def _prune_obsolete_progress(db: AsyncSession, user_id: int) -> int:
    """Drop resume positions that a later completed watch has superseded (#584).

    Nuvio/Stremio imports record an episode's intermediate position while it is
    playing and its completed watch later, so Continue Watching kept showing
    the finished episode at its old percentage. A position is obsolete when the
    newest completed watch of the same item is not older than it, or when it
    falls within a grace window after completion and has progress at or above
    _TAIL_PROGRESS_THRESHOLD (heuristically assumed to be a client reporting its
    final position as playback ends).

    Limitation: this heuristic cannot distinguish a delayed playback tail report
    from a genuine rewatch where the user seeked past _TAIL_PROGRESS_THRESHOLD within
    _OBSOLETE_PROGRESS_GRACE of completion. Genuine newer rewatches with partial
    positions below the threshold within the grace window, or any position updated
    after the grace window, are kept."""
    progress_rows = (
        await db.execute(
            select(
                PlaybackProgress.id,
                PlaybackProgress.media_id,
                PlaybackProgress.updated_at,
                PlaybackProgress.progress_percent,
                PlaybackProgress.progress_seconds,
            ).where(
                PlaybackProgress.user_id == user_id
            )
        )
    ).all()
    if not progress_rows:
        return 0
    media_ids = list({media_id for _, media_id, _, _, _ in progress_rows})
    latest_watch: dict[int, datetime] = {}
    for i in range(0, len(media_ids), _MAX_IN_PARAMS):
        result = await db.execute(
            select(WatchEvent.media_id, func.max(WatchEvent.watched_at))
            .where(
                WatchEvent.user_id == user_id,
                WatchEvent.completed.is_(True),
                WatchEvent.watched_at.isnot(None),
                WatchEvent.media_id.in_(media_ids[i : i + _MAX_IN_PARAMS]),
            )
            .group_by(WatchEvent.media_id)
        )
        latest_watch.update({media_id: watched_at for media_id, watched_at in result.all()})
    obsolete_entries = [
        (progress_id, updated_at, progress_percent, progress_seconds)
        for progress_id, media_id, updated_at, progress_percent, progress_seconds in progress_rows
        if updated_at is not None
        and media_id in latest_watch
        and (
            updated_at <= latest_watch[media_id]
            or (
                updated_at <= latest_watch[media_id] + _OBSOLETE_PROGRESS_GRACE
                and (progress_percent or 0.0) >= _TAIL_PROGRESS_THRESHOLD
            )
        )
    ]
    if not obsolete_entries:
        return 0

    deleted_count = 0
    # Guarded deletion: prevent data loss if a concurrent transaction updated the row
    # (e.g. to a newer genuine rewatch position, or a source sync like Nuvio/ARVIO writing
    # updated progress with a retained or source-provided timestamp) between our read and delete.
    # By guarding on all observed mutable fields:
    # (PlaybackProgress.id == pid, PlaybackProgress.updated_at == obs_ts,
    #  PlaybackProgress.progress_percent == obs_pct, PlaybackProgress.progress_seconds == obs_sec),
    # any row modified since observation is preserved.
    for i in range(0, len(obsolete_entries), _GUARDED_DELETE_BATCH):
        batch = obsolete_entries[i : i + _GUARDED_DELETE_BATCH]
        clauses = []
        for pid, obs_ts, obs_pct, obs_sec in batch:
            conds = [PlaybackProgress.id == pid]
            if obs_ts is None:
                conds.append(PlaybackProgress.updated_at.is_(None))
            else:
                conds.append(PlaybackProgress.updated_at == obs_ts)
            if obs_pct is None:
                conds.append(PlaybackProgress.progress_percent.is_(None))
            else:
                conds.append(PlaybackProgress.progress_percent == obs_pct)
            if obs_sec is None:
                conds.append(PlaybackProgress.progress_seconds.is_(None))
            else:
                conds.append(PlaybackProgress.progress_seconds == obs_sec)
            clauses.append(and_(*conds))
        guard = or_(*clauses) if len(clauses) > 1 else clauses[0]
        res = await db.execute(
            delete(PlaybackProgress).where(
                PlaybackProgress.user_id == user_id,
                guard,
            )
        )
        if res.rowcount is not None and res.rowcount >= 0:
            deleted_count += res.rowcount

    if deleted_count > 0:
        await db.commit()
    return deleted_count


async def run_nuvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
):
    async with _sync_semaphore:
        await _run_nuvio_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_nuvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
):
    logger.info("Starting Nuvio sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await _mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Pulling from Nuvio",
            ):
                logger.info("Nuvio sync job %s was cancelled before it started - skipping", job_id)
                return

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "nuvio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            else:
                conn_query = conn_query.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_query)
            conn = conn_result.scalar_one_or_none()
            if not conn or not tmdb_api_key:
                raise RuntimeError("Missing Nuvio connection or TMDB API key")

            try:
                profile_id = int(conn.server_user_id or "")
            except ValueError:
                raise RuntimeError("Invalid Nuvio profile index")
            if profile_id < 1 or profile_id > 6:
                raise RuntimeError("Invalid Nuvio profile index")

            # Supabase refresh tokens rotate; on_refresh persists the replacement
            # the moment it's issued, inside pull_sync_data, before the pull RPCs
            # run — a failed pull can no longer strand the connection on a
            # refresh token that's already been redeemed and rejected.
            async def _persist_refresh(refreshed: nuvio.NuvioSession) -> None:
                conn.token = refreshed.refresh_token
                await db.commit()

            async with nuvio.connection_lock(conn.id):
                # See core/nuvio.py's connection_lock docstring - conn may
                # have been loaded before another request already rotated
                # this single-use refresh token while this one waited.
                await db.refresh(conn)
                _, data = await nuvio.pull_sync_data(
                    conn.url, conn.token, profile_id, on_refresh=_persist_refresh, api_key=conn.app_key
                )

            library_records = data["library"] if conn.sync_collection else []
            watched_records = data["watched"] if conn.sync_watched else []
            scrobble_threshold = scrobble_threshold_for(conn)
            progress_records = []
            finished_progress = []
            for row in data["progress"] if conn.sync_playback else []:
                position = int(row.get("position") or 0)
                duration = int(row.get("duration") or 0)
                if reached_threshold(position, duration, scrobble_threshold):
                    finished_progress.append(row)
                else:
                    progress_records.append(row)
            if conn.sync_watched:
                watched_records = [*watched_records, *finished_progress]
            logger.info(
                "Nuvio profile %s (index #%s): pulled %s library, %s watched, "
                "and %s progress records; enabled for this sync: %s library, "
                "%s watched, %s progress",
                conn.server_username or f"#{profile_id}",
                profile_id,
                len(data["library"]),
                len(data["watched"]),
                len(data["progress"]),
                len(library_records),
                len(watched_records),
                len(progress_records),
            )

            all_nuvio_records = [*library_records, *watched_records, *progress_records]
            tmdb_ids = await _resolve_nuvio_tmdb_ids(
                all_nuvio_records,
                db,
                user_id,
                tmdb_api_key,
            )
            normalized_library = [
                normalized
                for record in library_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            normalized_watched = [
                normalized
                for record in watched_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        watched=True,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            normalized_progress = [
                normalized
                for record in progress_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            skipped_nuvio_records = len(all_nuvio_records) - (
                len(normalized_library) + len(normalized_watched) + len(normalized_progress)
            )

            if movie_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] == MediaType.movie][:movie_limit],
                    *[entry for entry in normalized_library if entry[0] != MediaType.movie],
                ]
            if show_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] != MediaType.series],
                    *[entry for entry in normalized_library if entry[0] == MediaType.series][:show_limit],
                ]

            series_tmdb_map = {
                str(record.get("content_id")): tmdb_id
                for record in [*library_records, *watched_records, *progress_records]
                if str(record.get("content_type") or "").lower() == "series"
                if (tmdb_id := tmdb_ids.get(str(record.get("content_id") or ""))) is not None
            }
            if series_tmdb_map:
                show_map, show_id_to_tmdb = await sync_shows_batch(
                    series_tmdb_map,
                    db,
                    api_key=tmdb_api_key,
                )
            else:
                show_map, show_id_to_tmdb = {}, {}

            all_entries = [*normalized_library, *normalized_watched, *normalized_progress]
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(all_entries))
            )
            await db.commit()

            stats = {"movies": 0, "series": 0, "episodes": 0, "skipped": skipped_nuvio_records, "errors": 0}
            warnings: list[dict] = []
            new_watched_ids: set[int] = set()
            new_collected_ids: set[int] = set()

            async def sync_group(
                entries: list[tuple[MediaType, dict]],
                media_type: MediaType,
                *,
                sync_collection: bool,
                sync_watched: bool,
            ) -> None:
                items = [item for item_type, item in entries if item_type == media_type]
                if not items:
                    return
                group_warnings = await sync_items(
                    items,
                    media_type,
                    CollectionSource.nuvio,
                    db,
                    stats,
                    user_id,
                    job_id,
                    show_map if media_type == MediaType.episode else {},
                    api_key=tmdb_api_key,
                    show_id_to_tmdb=show_id_to_tmdb if media_type == MediaType.episode else {},
                    sync_collection=sync_collection,
                    sync_watched=sync_watched,
                    sync_ratings=False,
                    new_watched_ids=new_watched_ids,
                    new_collected_ids=new_collected_ids,
                    connection_id=conn.id,
                )
                warnings.extend(group_warnings)

            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_library,
                    media_type,
                    sync_collection=True,
                    sync_watched=False,
                )
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_watched,
                    media_type,
                    sync_collection=False,
                    sync_watched=False,
                )
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_progress,
                    media_type,
                    sync_collection=False,
                    sync_watched=False,
                )

            if watched_records:
                new_watched_ids.update(
                    await _apply_nuvio_watch_history(
                        db,
                        user_id,
                        watched_records,
                        show_map,
                        tmdb_ids,
                    )
                )

            if progress_records:
                await _apply_nuvio_progress(db, user_id, progress_records, show_map, tmdb_ids)
            await _prune_obsolete_progress(db, user_id)

            # A pull only populates scrob's own data — it never automatically pushes to
            # other connections; users push explicitly per-service (the "Push" buttons).
            warnings = await _stamp_matched_show_warnings(db, user_id, warnings)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    stats=stats,
                    warnings=warnings or None,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            _apply_default_episode_order_bg(user_id, new_collected_ids)
            logger.info("Nuvio sync job %s completed. Stats: %s", job_id, stats)
        except SyncCancelled:
            logger.info("Nuvio sync job %s cancelled", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now())
            )
            await db.commit()
        except Exception as exc:
            logger.exception("Nuvio sync job %s failed", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.failed, error_message=str(exc)[:900])
            )
            await db.commit()


def _stremio_epoch_ms(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    try:
        parsed = parser.isoparse(str(value))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _stremio_advance_last_watched(state: dict, watched_at: str | None) -> None:
    """Move a library item's lastWatched forward, never back (#654).

    Stremio dates a newly watched episode with this field, so writing an older
    play over it makes the next pull record that episode with the old date.
    """
    new_ms = _stremio_epoch_ms(watched_at)
    if new_ms is None:
        return
    current_ms = _stremio_epoch_ms(state.get("lastWatched"))
    if current_ms is None or new_ms > current_ms:
        state["lastWatched"] = watched_at


def _stremio_video_parts(video: dict) -> tuple[int, int] | None:
    try:
        return int(video["season"]), int(video["episode"])
    except (KeyError, TypeError, ValueError):
        video_id = str(video.get("id") or "")
        parts = video_id.rsplit(":", 2)
        if len(parts) != 3:
            return None
        try:
            return int(parts[1]), int(parts[2])
        except ValueError:
            return None


async def _stremio_series_metadata(content_ids: set[str]) -> dict[str, dict]:
    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def fetch(content_id: str) -> tuple[str, dict | None]:
        try:
            async with semaphore:
                return content_id, await stremio.get_cinemeta_series(content_id)
        except stremio.StremioAPIError:
            logger.warning("Cinemeta metadata unavailable for %s", content_id)
            return content_id, None

    results = await asyncio.gather(*(fetch(content_id) for content_id in content_ids))
    return {
        content_id: metadata
        for content_id, metadata in results
        if metadata is not None
    }


def _stremio_valid_content_id(content_id: object) -> bool:
    value = str(content_id or "")
    return bool(re.fullmatch(r"tt\d+", value, flags=re.IGNORECASE)) or _parse_nuvio_tmdb_id(value) is not None


def _stremio_series_imdb_id(item: dict) -> str | None:
    """Cinemeta only understands IMDb ids, but a series' own `_id` may be a
    tmdb:<id> catalog id (e.g. items added via a TMDB-based addon). Episode
    identifiers embedded in state always carry the IMDb-prefixed episode id
    regardless of the catalog the series was added from, so fall back to
    those to find an IMDb id to key the Cinemeta lookup by."""
    content_id = str(item.get("_id") or "")
    if re.fullmatch(r"tt\d+", content_id, flags=re.IGNORECASE):
        return content_id
    state = item.get("state") if isinstance(item.get("state"), dict) else {}
    candidates = [str(state.get("video_id") or "")]
    watched = str(state.get("watched") or "")
    if watched:
        candidates.append(watched.rsplit(":", 2)[0])
    for candidate in candidates:
        imdb_id = candidate.split(":", 1)[0]
        if re.fullmatch(r"tt\d+", imdb_id, flags=re.IGNORECASE):
            return imdb_id
    return None


# An item Stremio synced that Scrob can't match (no IMDb id, a show TMDB doesn't
# know) is retried on the next syncs in case it was a transient failure; after
# this many failed attempts it is left alone until Stremio modifies it again.
STREMIO_MAX_PULL_ATTEMPTS = 5


def _stremio_pending_attempts(stored) -> dict[str, int]:
    """Failed-attempt count per content id, from the stored column. A bare list
    (the first shape this column had) counts as one failed attempt each."""
    if isinstance(stored, dict):
        attempts: dict[str, int] = {}
        for content_id, count in stored.items():
            try:
                attempts[str(content_id)] = int(count)
            except (TypeError, ValueError):
                attempts[str(content_id)] = 1
        return attempts
    if isinstance(stored, list):
        return {str(content_id): 1 for content_id in stored}
    return {}


def _stremio_next_pending(
    failed_ids: set[str],
    previous: dict[str, int],
) -> tuple[dict[str, int], set[str]]:
    """Carry the attempt counts forward: (ids to retry next sync, ids that just
    ran out of attempts). Ids that resolved this time are simply not in
    failed_ids, so they drop out."""
    pending: dict[str, int] = {}
    expired: set[str] = set()
    for content_id in failed_ids:
        attempts = previous.get(content_id, 0) + 1
        if attempts >= STREMIO_MAX_PULL_ATTEMPTS:
            expired.add(content_id)
        else:
            pending[content_id] = attempts
    return pending, expired


def _stremio_unresolved_ids(
    records: list[dict],
    tmdb_ids: dict[str, int],
    show_map: dict[str, int],
) -> set[str]:
    unresolved: set[str] = set()
    for record in records:
        content_id = str(record.get("content_id") or "")
        if content_id not in tmdb_ids:
            unresolved.add(content_id)
        elif record.get("content_type") == "series" and content_id not in show_map:
            unresolved.add(content_id)
    return unresolved


async def _stremio_records(
    items: list[dict],
    scrobble_threshold: float = 0.90,
    failed_ids: set[str] | None = None,
) -> tuple[list[dict], list[dict], list[dict], set[str]]:
    records = [
        item
        for item in items
        if str(item.get("type") or "") in ("movie", "series")
        and _stremio_valid_content_id(item.get("_id"))
    ]
    removed_ids = {
        str(item.get("_id"))
        for item in items
        if item.get("removed") and _stremio_valid_content_id(item.get("_id"))
    }
    series_needing_meta = [
        item
        for item in records
        if item.get("type") == "series"
        and (
            (item.get("state") or {}).get("watched")
            or (item.get("state") or {}).get("video_id")
        )
    ]
    series_imdb_ids = {
        str(item["_id"]): imdb_id
        for item in series_needing_meta
        if (imdb_id := _stremio_series_imdb_id(item)) is not None
    }
    for item in series_needing_meta:
        if str(item["_id"]) not in series_imdb_ids:
            logger.warning(
                "Stremio series %s has no IMDb id, so its watch state was skipped",
                item["_id"],
            )
    metas = await _stremio_series_metadata(set(series_imdb_ids.values()))
    if failed_ids is not None:
        failed_ids.update(
            content_id for content_id, imdb_id in series_imdb_ids.items() if imdb_id not in metas
        )

    library_records: list[dict] = []
    watched_records: list[dict] = []
    progress_records: list[dict] = []
    for item in records:
        content_id = str(item["_id"])
        content_type = str(item["type"])
        title = str(item.get("name") or content_id)
        state = item.get("state") if isinstance(item.get("state"), dict) else {}
        base = {
            "content_id": content_id,
            "content_type": content_type,
            "title": title,
        }
        if not item.get("removed") and not item.get("temp"):
            library_records.append(base)
        last_watched = _stremio_epoch_ms(state.get("lastWatched"))

        if content_type == "movie":
            try:
                times_watched = int(state.get("timesWatched") or 0)
            except (TypeError, ValueError):
                times_watched = 0
            try:
                position = int(state.get("timeOffset") or 0)
                duration = int(state.get("duration") or 0)
            except (TypeError, ValueError):
                position = duration = 0
            scrobbled = duration > 0 and position / duration >= scrobble_threshold
            if times_watched > 0 or scrobbled:
                watched_records.append({**base, "watched_at": last_watched})
            if position > 0 and duration > 0 and not scrobbled:
                progress_records.append(
                    {
                        **base,
                        "position": position,
                        "duration": duration,
                        "last_watched": last_watched,
                    }
                )
            continue

        videos = _stremio_videos(metas.get(series_imdb_ids.get(content_id, content_id), {}))
        video_ids = [str(video["id"]) for video in videos]
        watched_ids = stremio.decode_watched_bitfield(state.get("watched"), video_ids)
        for video in videos:
            video_id = str(video["id"])
            if video_id not in watched_ids:
                continue
            parts = _stremio_video_parts(video)
            if parts is None:
                continue
            season, episode = parts
            watched_records.append(
                {
                    **base,
                    "title": str(video.get("name") or title),
                    "season": season,
                    "episode": episode,
                    "watched_at": last_watched,
                }
            )

        current_video_id = str(state.get("video_id") or "")
        current_video = next(
            (video for video in videos if str(video.get("id")) == current_video_id),
            {"id": current_video_id},
        )
        current_parts = _stremio_video_parts(current_video)
        try:
            position = int(state.get("timeOffset") or 0)
            duration = int(state.get("duration") or 0)
        except (TypeError, ValueError):
            position = duration = 0
        if current_parts and position > 0 and duration > 0:
            season, episode = current_parts
            if position / duration >= scrobble_threshold:
                if current_video_id not in watched_ids:
                    watched_records.append(
                        {
                            **base,
                            "title": str(current_video.get("name") or title),
                            "season": season,
                            "episode": episode,
                            "watched_at": last_watched,
                        }
                    )
            else:
                progress_records.append(
                    {
                        **base,
                        "title": str(current_video.get("name") or title),
                        "season": season,
                        "episode": episode,
                        "position": position,
                        "duration": duration,
                        "last_watched": last_watched,
                    }
                )
    return library_records, watched_records, progress_records, removed_ids


async def _remove_stremio_collection_sources(
    db: AsyncSession,
    user_id: int,
    connection_id: int,
    *,
    removed_ids: set[str],
    complete_snapshot_ids: set[str] | None,
) -> set[int]:
    result = await db.execute(
        select(CollectionFile, Collection.media_id)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .where(
            Collection.user_id == user_id,
            CollectionFile.source == CollectionSource.stremio,
            CollectionFile.connection_id == connection_id,
        )
    )
    removed_media_ids: set[int] = set()
    expected = (
        {f"{connection_id}:{content_id}" for content_id in complete_snapshot_ids}
        if complete_snapshot_ids is not None
        else None
    )
    explicit = {f"{connection_id}:{content_id}" for content_id in removed_ids}
    for collection_file, media_id in result.all():
        should_remove = collection_file.source_id in explicit
        if expected is not None and collection_file.source_id not in expected:
            should_remove = True
        if not should_remove:
            continue
        collection_id = collection_file.collection_id
        await db.delete(collection_file)
        await db.flush()
        remaining = await db.execute(
            select(func.count(CollectionFile.id)).where(
                CollectionFile.collection_id == collection_id
            )
        )
        if remaining.scalar_one() == 0:
            collection = await db.get(Collection, collection_id)
            if collection:
                await db.delete(collection)
                removed_media_ids.add(media_id)
    return removed_media_ids


async def _pull_stremio_items(
    conn: MediaServerConnection,
    *,
    full_resync: bool,
) -> tuple[list[dict], bool, datetime]:
    started_at = datetime.now(timezone.utc).replace(tzinfo=None)
    complete_snapshot = full_resync or not conn.stremio_full_sync_done or conn.stremio_pull_cursor_at is None
    if complete_snapshot:
        return await stremio.datastore_get(conn.token, all_items=True), True, started_at

    cutoff = conn.stremio_pull_cursor_at - timedelta(minutes=5)
    meta = await stremio.datastore_meta(conn.token)
    changed_ids = []
    for row in meta:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        item_id = str(row[0] or "")
        modified_at = _nuvio_datetime(_stremio_epoch_ms(row[1]))
        if item_id and modified_at is not None and modified_at >= cutoff:
            changed_ids.append(item_id)
    pending_ids = list(_stremio_pending_attempts(conn.stremio_pending_pull_ids))
    if pending_ids:
        logger.info("Retrying %d Stremio items that failed in the previous sync", len(pending_ids))
    changed_ids = list(dict.fromkeys([*changed_ids, *pending_ids]))
    return await stremio.datastore_get(conn.token, ids=changed_ids), False, started_at


async def run_stremio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
    full_resync: bool = False,
) -> None:
    async with _sync_semaphore:
        await _run_stremio_sync(
            user_id,
            job_id,
            movie_limit,
            show_limit,
            connection_id,
            full_resync,
        )


async def _run_stremio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
    full_resync: bool = False,
) -> None:
    logger.info("Starting Stremio sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await _mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, current_step="Pulling from Stremio",
            ):
                logger.info("Stremio sync job %s was cancelled before it started - skipping", job_id)
                return
            settings_result = await db.execute(
                select(UserSettings).where(UserSettings.user_id == user_id)
            )
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)
            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "stremio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            conn = (await db.execute(conn_query.limit(1))).scalar_one_or_none()
            if not conn or not tmdb_api_key:
                raise RuntimeError("Missing Stremio connection or TMDB API key")

            items, complete_snapshot, pull_started_at = await _pull_stremio_items(
                conn,
                full_resync=full_resync,
            )
            lookup_failures: set[str] = set()
            library_records, watched_records, progress_records, removed_ids = await _stremio_records(
                items,
                scrobble_threshold=scrobble_threshold_for(conn),
                failed_ids=lookup_failures,
            )
            if not conn.sync_collection:
                library_records = []
                removed_ids = set()
            if not conn.sync_watched:
                watched_records = []
            if not conn.sync_playback:
                progress_records = []

            all_records = [*library_records, *watched_records, *progress_records]
            tmdb_ids = await _resolve_nuvio_tmdb_ids(
                all_records,
                db,
                user_id,
                tmdb_api_key,
                source=CollectionSource.stremio,
            )
            normalized_library = [
                normalized
                for record in library_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        conn.id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
            ]
            normalized_watched = [
                normalized
                for record in watched_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        conn.id,
                        watched=True,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
            ]
            normalized_progress = [
                normalized
                for record in progress_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        conn.id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
            ]
            if movie_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] == MediaType.movie][:movie_limit],
                    *[entry for entry in normalized_library if entry[0] != MediaType.movie],
                ]
            if show_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] != MediaType.series],
                    *[entry for entry in normalized_library if entry[0] == MediaType.series][:show_limit],
                ]

            series_tmdb_map = {
                str(record["content_id"]): tmdb_ids[str(record["content_id"])]
                for record in all_records
                if record.get("content_type") == "series"
                and str(record.get("content_id")) in tmdb_ids
            }
            show_map, show_id_to_tmdb = (
                await sync_shows_batch(series_tmdb_map, db, api_key=tmdb_api_key)
                if series_tmdb_map
                else ({}, {})
            )
            pending_ids, expired_ids = _stremio_next_pending(
                lookup_failures | _stremio_unresolved_ids(all_records, tmdb_ids, show_map),
                _stremio_pending_attempts(conn.stremio_pending_pull_ids),
            )
            if pending_ids:
                logger.warning(
                    "Stremio sync job %s: %d items could not be matched and will be retried next sync: %s",
                    job_id,
                    len(pending_ids),
                    ", ".join(sorted(pending_ids)[:20]),
                )
            if expired_ids:
                logger.warning(
                    "Stremio sync job %s: giving up on %d items after %d failed attempts "
                    "(they are retried again if Stremio modifies them): %s",
                    job_id,
                    len(expired_ids),
                    STREMIO_MAX_PULL_ATTEMPTS,
                    ", ".join(sorted(expired_ids)[:20]),
                )
            all_entries = [*normalized_library, *normalized_watched, *normalized_progress]
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(all_entries))
            )
            await db.commit()

            stats = {"movies": 0, "series": 0, "episodes": 0, "skipped": 0, "errors": 0}
            warnings: list[dict] = []
            new_watched_ids: set[int] = set()
            new_collected_ids: set[int] = set()

            async def sync_group(
                entries: list[tuple[MediaType, dict]],
                media_type: MediaType,
                *,
                sync_collection: bool,
            ) -> None:
                group = [item for item_type, item in entries if item_type == media_type]
                if not group:
                    return
                warnings.extend(
                    await sync_items(
                        group,
                        media_type,
                        CollectionSource.stremio,
                        db,
                        stats,
                        user_id,
                        job_id,
                        show_map if media_type == MediaType.episode else {},
                        api_key=tmdb_api_key,
                        show_id_to_tmdb=show_id_to_tmdb if media_type == MediaType.episode else {},
                        sync_collection=sync_collection,
                        sync_watched=False,
                        sync_ratings=False,
                        new_watched_ids=new_watched_ids,
                        new_collected_ids=new_collected_ids,
                        connection_id=conn.id,
                    )
                )

            for media_type in (MediaType.movie, MediaType.series):
                await sync_group(normalized_library, media_type, sync_collection=True)
            for media_type in (MediaType.movie, MediaType.episode):
                await sync_group(normalized_watched, media_type, sync_collection=False)
                await sync_group(normalized_progress, media_type, sync_collection=False)

            if watched_records:
                new_watched_ids.update(
                    await _apply_nuvio_watch_history(
                        db,
                        user_id,
                        watched_records,
                        show_map,
                        tmdb_ids,
                        source="stremio",
                        include_unknown_dates=True,
                        dedupe_by_media_id_only=True,
                    )
                )
            if progress_records:
                await _apply_nuvio_progress(db, user_id, progress_records, show_map, tmdb_ids)
            await _prune_obsolete_progress(db, user_id)

            complete_snapshot_ids = (
                {str(record["content_id"]) for record in library_records}
                if complete_snapshot and conn.sync_collection
                else None
            )
            removed_collected_ids = await _remove_stremio_collection_sources(
                db,
                user_id,
                conn.id,
                removed_ids=removed_ids,
                complete_snapshot_ids=complete_snapshot_ids,
            )
            # A pull only populates scrob's own data — it never automatically pushes to
            # other connections; users push explicitly per-service (the "Push" buttons).
            conn.stremio_pull_cursor_at = pull_started_at
            conn.stremio_full_sync_done = True
            conn.stremio_pending_pull_ids = pending_ids
            warnings = await _stamp_matched_show_warnings(db, user_id, warnings)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    stats=stats,
                    warnings=warnings or None,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            _apply_default_episode_order_bg(user_id, new_collected_ids)
        except Exception as exc:
            logger.exception("Stremio sync job %s failed", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.failed, error_message=str(exc)[:900])
            )
            await db.commit()


class LibrarySelectionBody(BaseModel):
    library_ids: list[str]


class PlexLibrarySelectionBody(BaseModel):
    library_keys: list[str]


async def _get_connection_or_404(db: AsyncSession, connection_id: int, user_id: int) -> MediaServerConnection:
    result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.id == connection_id,
            MediaServerConnection.user_id == user_id,
        )
    )
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    return conn


@router.get("/connection/{connection_id}/plex-friends")
async def get_plex_friends(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)
    if conn.type != "plex":
        raise HTTPException(status_code=400, detail="Connection is not a Plex server")
    from core import plex as plex_client
    friends = await plex_client.get_all_friends(conn.plex_account_token)
    return {"friends": friends}


@router.get("/connection/{connection_id}/libraries")
async def get_connection_libraries(
    connection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)

    try:
        if conn.type == "jellyfin":
            available = await jellyfin.get_libraries(conn.url, conn.token, conn.server_user_id)
            sel_result = await db.execute(
                select(JellyfinLibrarySelection).where(JellyfinLibrarySelection.connection_id == conn.id)
            )
            selected_ids = {row.library_id for row in sel_result.scalars().all()}
            libraries = [
                {"id": lib["Id"], "name": lib["Name"], "type": lib.get("CollectionType"), "selected": lib["Id"] in selected_ids}
                for lib in available if lib.get("CollectionType") in ("movies", "tvshows", "tv")
            ]
            return {"libraries": libraries, "all_selected": len(selected_ids) == 0}

        elif conn.type == "emby":
            available = await emby.get_libraries(conn.url, conn.token, conn.server_user_id)
            sel_result = await db.execute(
                select(EmbyLibrarySelection).where(EmbyLibrarySelection.connection_id == conn.id)
            )
            selected_ids = {row.library_id for row in sel_result.scalars().all()}
            libraries = [
                {"id": lib["Id"], "name": lib["Name"], "type": lib.get("CollectionType"), "selected": lib["Id"] in selected_ids}
                for lib in available if lib.get("CollectionType") in ("movies", "tvshows", "tv")
            ]
            return {"libraries": libraries, "all_selected": len(selected_ids) == 0}

        elif conn.type == "silo":
            available = await silo.get_libraries(conn.url, conn.token, conn.server_user_id)
            selection = await db.execute(
                select(SiloLibrarySelection.library_id).where(SiloLibrarySelection.connection_id == conn.id)
            )
            selected_ids = set(selection.scalars().all())
            libraries = [
                {"id": lib["Id"], "name": lib["Name"], "type": lib["CollectionType"], "selected": lib["Id"] in selected_ids}
                for lib in available
            ]
            return {"libraries": libraries, "all_selected": not selected_ids}

        elif conn.type == "plex":
            available = await plex.get_libraries(conn.url, conn.token)
            sel_result = await db.execute(
                select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
            )
            selected_keys = {row.library_key for row in sel_result.scalars().all()}
            libraries = [
                {"key": lib["key"], "name": lib["title"], "type": lib.get("type"), "selected": lib["key"] in selected_keys}
                for lib in available if lib.get("type") in ("movie", "show")
            ]
            return {"libraries": libraries, "all_selected": len(selected_keys) == 0}

        elif conn.type in ("nuvio", "stremio", "arvio"):
            return {"libraries": [], "all_selected": True}

        else:
            raise HTTPException(status_code=400, detail=f"Unknown connection type: {conn.type}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not reach server: {e}")


@router.post("/connection/{connection_id}/scan")
async def trigger_library_scan(
    connection_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)

    try:
        if conn.type in ("nuvio", "stremio", "arvio"):
            settings_result = await db.execute(
                select(UserSettings).where(UserSettings.user_id == current_user.id)
            )
            settings = settings_result.scalar_one_or_none()
            if not await _get_effective_tmdb_key(db, settings):
                raise HTTPException(status_code=400, detail="TMDB API key required")
            active_result = await db.execute(
                select(SyncJob)
                .where(
                    SyncJob.user_id == current_user.id,
                    SyncJob.connection_id == conn.id,
                    SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]),
                )
                .limit(1)
            )
            active_job = active_result.scalar_one_or_none()
            if active_job:
                return {
                    "status": "started",
                    "job_id": active_job.id,
                    "message": f"{conn.type.capitalize()} sync is already running",
                }
            job = SyncJob(
                user_id=current_user.id,
                source=CollectionSource(conn.type),
                status=SyncStatus.pending,
                connection_id=conn.id,
                job_type="pull",
            )
            db.add(job)
            await db.commit()
            await db.refresh(job)
            runner_fn = run_arvio_sync if conn.type == "arvio" else (run_nuvio_sync if conn.type == "nuvio" else run_stremio_sync)
            background_tasks.add_task(
                runner_fn,
                current_user.id,
                job.id,
                0,
                0,
                conn.id,
            )
            return {
                "status": "started",
                "job_id": job.id,
                "message": f"{conn.type.capitalize()} library, watched status, and playback progress sync started",
            }
        if conn.type in ("jellyfin", "emby"):
            client = jellyfin if conn.type == "jellyfin" else emby
            ok = await client.scan_libraries(conn.url, conn.token)
        elif conn.type == "plex":
            sel_result = await db.execute(
                select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
            )
            selected_keys = [row.library_key for row in sel_result.scalars().all()]
            ok = await plex.scan_libraries(conn.url, conn.token, selected_keys)
        else:
            raise HTTPException(status_code=400, detail=f"Unknown connection type: {conn.type}")

        if not ok:
            raise HTTPException(status_code=502, detail="Library scan request failed")
        return {"status": "ok", "message": "Library scan triggered successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not reach server: {e}")


@router.put("/connection/{connection_id}/libraries")
async def save_connection_libraries(
    connection_id: int,
    body: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)

    try:
        if conn.type == "jellyfin":
            library_ids: list[str] = body.get("library_ids", [])
            available = await jellyfin.get_libraries(conn.url, conn.token, conn.server_user_id)
            name_map = {lib["Id"]: lib["Name"] for lib in available}
            await db.execute(delete(JellyfinLibrarySelection).where(JellyfinLibrarySelection.connection_id == conn.id))
            for lid in library_ids:
                if lid in name_map:
                    db.add(JellyfinLibrarySelection(user_id=current_user.id, connection_id=conn.id, library_id=lid, library_name=name_map[lid]))
            await db.commit()
            return {"saved": len(library_ids)}

        elif conn.type == "emby":
            library_ids = body.get("library_ids", [])
            available = await emby.get_libraries(conn.url, conn.token, conn.server_user_id)
            name_map = {lib["Id"]: lib["Name"] for lib in available}
            await db.execute(delete(EmbyLibrarySelection).where(EmbyLibrarySelection.connection_id == conn.id))
            for lid in library_ids:
                if lid in name_map:
                    db.add(EmbyLibrarySelection(user_id=current_user.id, connection_id=conn.id, library_id=lid, library_name=name_map[lid]))
            await db.commit()
            return {"saved": len(library_ids)}

        elif conn.type == "silo":
            available = await silo.get_libraries(conn.url, conn.token, conn.server_user_id)
            requested = set(body.get("library_ids", []))
            chosen = [lib for lib in available if lib["Id"] in requested]
            await db.execute(delete(SiloLibrarySelection).where(SiloLibrarySelection.connection_id == conn.id))
            db.add_all(
                SiloLibrarySelection(
                    user_id=current_user.id, connection_id=conn.id, library_id=lib["Id"], library_name=lib["Name"]
                )
                for lib in chosen
            )
            await db.commit()
            return {"saved": len(chosen)}

        elif conn.type == "plex":
            library_keys: list[str] = body.get("library_keys", [])
            available = await plex.get_libraries(conn.url, conn.token)
            name_map = {lib["key"]: lib["title"] for lib in available}
            await db.execute(delete(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id))
            for key in library_keys:
                if key in name_map:
                    db.add(PlexLibrarySelection(user_id=current_user.id, connection_id=conn.id, library_key=key, library_name=name_map[key]))
            await db.commit()
            return {"saved": len(library_keys)}

        elif conn.type in ("nuvio", "stremio", "arvio"):
            return {"saved": 0}

        else:
            raise HTTPException(status_code=400, detail=f"Unknown connection type: {conn.type}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not reach server: {e}")


def _parse_arvio_timestamp(ts: Any) -> datetime | None:
    if not ts:
        return None
    if isinstance(ts, (int, float)):
        if ts > 1e11:
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)
        except Exception:
            return None
    if isinstance(ts, str):
        try:
            dt = parser.isoparse(ts)
            if dt.tzinfo:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            try:
                val = float(ts)
                return _parse_arvio_timestamp(val)
            except Exception:
                return None
    return None


async def _apply_arvio_watched_movie(
    db: AsyncSession,
    user_id: int,
    item: dict[str, Any] | int | str,
    tmdb_api_key: str | None,
) -> bool:
    if isinstance(item, (int, str)):
        item = {"tmdbId": item}
    elif not isinstance(item, dict):
        return False

    tmdb_id_raw = item.get("tmdbId") or item.get("tmdb_id") or item.get("id")
    if not tmdb_id_raw:
        return False
    try:
        tmdb_id = int(tmdb_id_raw)
    except (TypeError, ValueError):
        return False

    # updatedAt (in addition to updatedAtMs) matters here now too: a completed
    # continue-watching movie routed in via _apply_arvio_playback_progress's
    # high-completion branch may only carry that field, same as the episode
    # version of this fallback chain below.
    watched_at = _parse_arvio_timestamp(item.get("watchedAt") or item.get("timestamp") or item.get("updatedAtMs") or item.get("updatedAt"))

    result = await db.execute(
        select(Media).where(
            Media.tmdb_id == tmdb_id,
            Media.media_type == MediaType.movie,
        )
    )
    media = result.scalars().first()
    if not media:
        title = str(item.get("title") or f"Movie {tmdb_id}")
        media = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
        db.add(media)
        await db.flush()
        if tmdb_api_key:
            await enrich_media(media, api_key=tmdb_api_key)

    window_minutes = await get_dedup_window_minutes(db, user_id)
    existing = await find_duplicate_watch_event(db, user_id, media.id, watched_at, window_minutes)
    if not existing:
        event = WatchEvent(
            user_id=user_id,
            source="arvio",
            media_id=media.id,
            completed=True,
            watched_at=watched_at or datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(event)
        await db.commit()
        return True
    return False


def _parse_arvio_episode_info(item: dict[str, Any] | str | int) -> tuple[int, int, int] | None:
    """Extract (show_tmdb_id, season, episode) from various ARVIO item representations."""
    import re
    if isinstance(item, (int, str)):
        item_str = str(item).strip()
        match = re.search(r"(?:tv:|series:|tmdb:)?(\d+)[:_\-\s]+(?:s|season)?(\d+)[:_\-\s]+(?:e|ep|episode)?(\d+)", item_str, re.IGNORECASE)
        if match:
            try:
                return int(match.group(1)), int(match.group(2)), int(match.group(3))
            except ValueError:
                pass
        try:
            parsed = json.loads(item_str)
            if isinstance(parsed, dict):
                item = parsed
        except Exception:
            return None

    if isinstance(item, dict):
        for field in ("id", "mediaId", "episodeId", "item_id", "itemId"):
            val = item.get(field)
            if isinstance(val, str):
                match = re.search(r"(?:tv:|series:|tmdb:)?(\d+)[:_\-\s]+(?:s|season)?(\d+)[:_\-\s]+(?:e|ep|episode)?(\d+)", val, re.IGNORECASE)
                if match:
                    try:
                        return int(match.group(1)), int(match.group(2)), int(match.group(3))
                    except ValueError:
                        pass

        show_tmdb_id_raw = (
            item.get("showTmdbId")
            or item.get("show_tmdb_id")
            or item.get("showId")
            or item.get("seriesTmdbId")
            or item.get("series_tmdb_id")
            or item.get("seriesId")
            or item.get("series_id")
            or item.get("tmdbId")
            or item.get("tmdb_id")
        )
        season_raw = (
            item.get("season")
            or item.get("seasonNumber")
            or item.get("season_number")
            or item.get("seasonIndex")
            or item.get("s")
        )
        episode_raw = (
            item.get("episode")
            or item.get("episodeNumber")
            or item.get("episode_number")
            or item.get("episodeIndex")
            or item.get("e")
        )

        if show_tmdb_id_raw is not None and season_raw is not None and episode_raw is not None:
            try:
                return int(show_tmdb_id_raw), int(season_raw), int(episode_raw)
            except (TypeError, ValueError):
                pass

    return None


async def _apply_arvio_watched_episode(
    db: AsyncSession,
    user_id: int,
    item: dict[str, Any] | int | str,
    tmdb_api_key: str | None,
) -> bool:
    info = _parse_arvio_episode_info(item)
    if not info:
        return False

    show_tmdb_id, season, episode = info

    watched_at = None
    if isinstance(item, dict):
        watched_at = _parse_arvio_timestamp(item.get("watchedAt") or item.get("timestamp") or item.get("updatedAtMs") or item.get("updatedAt"))

    show_res = await db.execute(select(Show).where(Show.tmdb_id == show_tmdb_id))
    show = show_res.scalars().first()
    if not show:
        show_title = f"Show {show_tmdb_id}"
        if isinstance(item, dict):
            show_title = str(item.get("title") or item.get("showTitle") or item.get("seriesTitle") or show_title)
        show = Show(tmdb_id=show_tmdb_id, title=show_title)
        db.add(show)
        await db.flush()

    ep_res = await db.execute(
        select(Media).where(
            Media.show_id == show.id,
            Media.season_number == season,
            Media.episode_number == episode,
            Media.media_type == MediaType.episode,
        )
    )
    media = ep_res.scalars().first()
    if not media:
        ep_title = f"S{season:02d}E{episode:02d}"
        if isinstance(item, dict):
            ep_title = str(item.get("episodeTitle") or item.get("title") or ep_title)
        media = Media(
            show_id=show.id,
            season_number=season,
            episode_number=episode,
            media_type=MediaType.episode,
            title=ep_title,
        )
        db.add(media)
        await db.flush()
        if tmdb_api_key:
            await enrich_media(media, api_key=tmdb_api_key)

    window_minutes = await get_dedup_window_minutes(db, user_id)
    existing = await find_duplicate_watch_event(db, user_id, media.id, watched_at, window_minutes)
    if not existing:
        event = WatchEvent(
            user_id=user_id,
            source="arvio",
            media_id=media.id,
            completed=True,
            watched_at=watched_at or datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(event)
        await db.commit()
        return True
    return False


async def _apply_arvio_playback_progress(
    db: AsyncSession,
    user_id: int,
    item: dict[str, Any] | int | str,
    tmdb_api_key: str | None,
) -> bool:
    if isinstance(item, str):
        try:
            item = json.loads(item)
        except Exception:
            pass
    if not isinstance(item, dict):
        return False

    media_type_str = str(item.get("mediaType") or "").upper()
    progress_val = item.get("progress", 0)
    try:
        progress_pct = float(progress_val)
        if progress_pct <= 1.0 and progress_pct > 0:
            progress_pct *= 100.0
    except (TypeError, ValueError):
        progress_pct = 0.0

    is_completed = item.get("completed") is True or progress_pct >= 85.0

    if is_completed:
        ep_info = _parse_arvio_episode_info(item)
        if ep_info:
            return await _apply_arvio_watched_episode(db, user_id, item, tmdb_api_key)
        else:
            return await _apply_arvio_watched_movie(db, user_id, item, tmdb_api_key)

    if progress_pct < 1.0:
        return False

    pos_sec = item.get("resumePositionSeconds") or item.get("positionSeconds") or item.get("position")
    dur_sec = item.get("durationSeconds") or item.get("duration")

    try:
        position_seconds = float(pos_sec) if pos_sec is not None else 0.0
    except (TypeError, ValueError):
        position_seconds = 0.0

    try:
        duration_seconds = float(dur_sec) if dur_sec is not None else 0.0
    except (TypeError, ValueError):
        duration_seconds = 0.0

    if position_seconds <= 0 and duration_seconds > 0 and progress_pct > 0:
        position_seconds = (progress_pct / 100.0) * duration_seconds

    updated_at = _parse_arvio_timestamp(item.get("updatedAtMs") or item.get("updatedAt")) or datetime.now(timezone.utc).replace(tzinfo=None)

    season_raw = item.get("season")
    episode_raw = item.get("episode")
    is_episode = (
        media_type_str in ("TV", "EPISODE", "SERIES")
        or (season_raw is not None and episode_raw is not None)
        or _parse_arvio_episode_info(item) is not None
    )

    media: Media | None = None
    if is_episode:
        ep_info = _parse_arvio_episode_info(item)
        if not ep_info:
            return False
        show_tmdb_id, season, episode = ep_info

        show_res = await db.execute(select(Show).where(Show.tmdb_id == show_tmdb_id))
        show = show_res.scalars().first()
        if not show:
            show_title = str(item.get("seriesTitle") or item.get("title") or f"Show {show_tmdb_id}")
            show = Show(tmdb_id=show_tmdb_id, title=show_title)
            db.add(show)
            await db.flush()

        ep_res = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.season_number == season,
                Media.episode_number == episode,
                Media.media_type == MediaType.episode,
            )
        )
        media = ep_res.scalars().first()
        if not media:
            ep_title = str(item.get("episodeTitle") or item.get("title") or f"S{season:02d}E{episode:02d}")
            media = Media(
                show_id=show.id,
                season_number=season,
                episode_number=episode,
                media_type=MediaType.episode,
                title=ep_title,
            )
            db.add(media)
            await db.flush()
            if tmdb_api_key:
                await enrich_media(media, api_key=tmdb_api_key)
    else:
        tmdb_raw = item.get("tmdbId") or item.get("tmdb_id") or item.get("id")
        if not tmdb_raw:
            return False
        try:
            tmdb_id = int(tmdb_raw)
        except (TypeError, ValueError):
            return False

        m_res = await db.execute(
            select(Media).where(
                Media.tmdb_id == tmdb_id,
                Media.media_type == MediaType.movie,
            )
        )
        media = m_res.scalars().first()
        if not media:
            title = str(item.get("title") or f"Movie {tmdb_id}")
            media = Media(tmdb_id=tmdb_id, media_type=MediaType.movie, title=title)
            db.add(media)
            await db.flush()
            if tmdb_api_key:
                await enrich_media(media, api_key=tmdb_api_key)

    if not media:
        return False

    pp_res = await db.execute(
        select(PlaybackProgress).where(
            PlaybackProgress.user_id == user_id,
            PlaybackProgress.media_id == media.id,
        )
    )
    pp = pp_res.scalars().first()
    if not pp:
        pp = PlaybackProgress(
            user_id=user_id,
            media_id=media.id,
            progress_seconds=int(position_seconds),
            progress_percent=progress_pct,
            updated_at=updated_at,
        )
        db.add(pp)
    else:
        pp.progress_seconds = int(position_seconds)
        pp.progress_percent = progress_pct
        pp.updated_at = updated_at

    await db.commit()
    return True


async def run_arvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
) -> None:
    async with _sync_semaphore:
        await _run_arvio_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_arvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
) -> None:
    logger.info("Starting ARVIO sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            if not await _mark_job_running_unless_cancelled(
                db, job_id, processed_items=0, total_items=0, updated_at=func.now(),
            ):
                logger.info("ARVIO sync job %s was cancelled before it started - skipping", job_id)
                return

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "arvio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            else:
                conn_query = conn_query.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_query)
            conn = conn_result.scalar_one_or_none()
            if not conn:
                raise RuntimeError("Missing ARVIO connection")

            profile_id = str(conn.server_user_id) if conn.server_user_id is not None else ""
            if not profile_id:
                try:
                    # validate_connection redeems (rotates) conn.token, so the
                    # resulting session must be persisted here - discarding it
                    # would leave conn.token pointing at an already-used
                    # token, breaking the pull_sync_data call below.
                    async with arvio.connection_lock(conn.id):
                        await db.refresh(conn)
                        session, profiles = await arvio.validate_connection(
                            conn.url, conn.token, api_key=conn.app_key
                        )
                        conn.token = session.refresh_token
                        if profiles:
                            profile_id = profiles[0]["id"]
                            conn.server_user_id = profile_id
                        else:
                            profile_id = "0"
                        await db.commit()
                except Exception:
                    profile_id = "0"

            async def _persist_refresh(refreshed: arvio.ArvioSession) -> None:
                conn.token = refreshed.refresh_token
                await db.commit()

            async with arvio.connection_lock(conn.id):
                # See core/nuvio.py's connection_lock docstring - conn may
                # have been loaded before another request already rotated
                # this single-use refresh token while this one waited.
                await db.refresh(conn)
                session, sync_data = await arvio.pull_sync_data(
                    conn.url,
                    conn.token,
                    profile_id,
                    on_refresh=_persist_refresh,
                    api_key=conn.app_key,
                )
                conn.token = session.refresh_token
                await db.commit()

            watched_movies = sync_data.get("watched_movies", [])
            watched_episodes = sync_data.get("watched_episodes", [])
            progress_items = sync_data.get("progress", [])

            total_items = len(watched_movies) + len(watched_episodes) + len(progress_items)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(total_items=total_items, updated_at=func.now())
            )
            await db.commit()

            processed = 0

            if conn.sync_watched:
                for movie_item in watched_movies:
                    await _raise_if_cancelled(db, job_id)
                    await _apply_arvio_watched_movie(db, user_id, movie_item, tmdb_api_key)
                    processed += 1
                    if processed % 10 == 0:
                        await db.execute(
                            update(SyncJob)
                            .where(SyncJob.id == job_id)
                            .values(processed_items=processed, updated_at=func.now())
                        )
                        await db.commit()

                for ep_item in watched_episodes:
                    await _raise_if_cancelled(db, job_id)
                    await _apply_arvio_watched_episode(db, user_id, ep_item, tmdb_api_key)
                    processed += 1
                    if processed % 10 == 0:
                        await db.execute(
                            update(SyncJob)
                            .where(SyncJob.id == job_id)
                            .values(processed_items=processed, updated_at=func.now())
                        )
                        await db.commit()

            if conn.sync_playback:
                for cw_item in progress_items:
                    await _raise_if_cancelled(db, job_id)
                    await _apply_arvio_playback_progress(db, user_id, cw_item, tmdb_api_key)
                    processed += 1
                    if processed % 10 == 0:
                        await db.execute(
                            update(SyncJob)
                            .where(SyncJob.id == job_id)
                            .values(processed_items=processed, updated_at=func.now())
                        )
                        await db.commit()

            await _prune_obsolete_progress(db, user_id)

            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    processed_items=processed,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            logger.info("ARVIO sync completed for user %s, job %s: movies=%s episodes=%s cw=%s", user_id, job_id, len(watched_movies), len(watched_episodes), len(progress_items))

        except SyncCancelled:
            logger.info("ARVIO sync job %s cancelled", job_id)
        except Exception as exc:
            logger.error("ARVIO sync job %s failed: %s", job_id, exc, exc_info=True)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.failed,
                    error_message=str(exc)[:900],
                    updated_at=func.now(),
                )
            )
            await db.commit()


@router.post("/connection/{connection_id}")
async def sync_connection(
    connection_id: int,
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    full: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")


    source_map = {
        "jellyfin": CollectionSource.jellyfin,
        "emby": CollectionSource.emby,
        "plex": CollectionSource.plex,
        "nuvio": CollectionSource.nuvio,
        "stremio": CollectionSource.stremio,
        "arvio": CollectionSource.arvio,
        "silo": CollectionSource.silo,
    }
    source = source_map.get(conn.type)
    if not source:
        raise HTTPException(status_code=400, detail=f"Unknown connection type: {conn.type}")

    job = SyncJob(user_id=current_user.id, source=source, status=SyncStatus.pending, connection_id=connection_id, job_type="pull")
    db.add(job)
    await db.commit()
    await db.refresh(job)

    runner_map = {
        "jellyfin": run_jellyfin_sync,
        "emby": run_emby_sync,
        "plex": run_plex_sync,
        "nuvio": run_nuvio_sync,
        "stremio": run_stremio_sync,
        "arvio": run_arvio_sync,
        "silo": run_silo_sync,
    }
    runner_args = (current_user.id, job.id, movie_limit, show_limit, connection_id)
    if conn.type == "stremio":
        runner_args = (*runner_args, full)
    background_tasks.add_task(runner_map[conn.type], *runner_args)
    return {"status": "started", "job_id": job.id, "message": f"{conn.type.capitalize()} sync is running in the background"}


def _stremio_default_state() -> dict:
    return {
        "lastWatched": None,
        "timeWatched": 0,
        "timeOffset": 0,
        "overallTimeWatched": 0,
        "timesWatched": 0,
        "flaggedWatched": 0,
        "duration": 0,
        "video_id": None,
        "watched": None,
        "noNotif": False,
    }


def _stremio_videos(meta: dict) -> list[dict]:
    # Watched bitfields index the videos in the order Cinemeta delivers them, which
    # differs per show (specials can come first, in the middle or last): never sort.
    return [
        video
        for video in (meta.get("videos") or [])
        if isinstance(video, dict) and video.get("id")
    ]


def _stremio_new_library_item(
    record: dict,
    now: str,
    *,
    in_library: bool = True,
) -> dict:
    return {
        "_id": record["content_id"],
        "name": record.get("name") or record.get("title") or record["content_id"],
        "type": record["content_type"],
        "poster": record.get("poster"),
        "posterShape": record.get("poster_shape") or "poster",
        "removed": not in_library,
        "temp": not in_library,
        "_ctime": now,
        "_mtime": now,
        "state": _stremio_default_state(),
        "behaviorHints": {},
    }


def _stremio_same_item(left: dict, right: dict) -> bool:
    return (
        {key: value for key, value in left.items() if key != "_mtime"}
        == {key: value for key, value in right.items() if key != "_mtime"}
    )


async def _stremio_media_records(
    db: AsyncSession,
    media_ids: set[int],
    api_key: str | None,
) -> dict[int, dict]:
    if not media_ids:
        return {}
    media_rows = await _select_in_chunks(
        db,
        lambda chunk: select(Media).where(Media.id.in_(chunk)),
        list(media_ids),
    )
    show_ids = {media.show_id for media in media_rows if media.show_id is not None}
    shows_by_id: dict[int, Show] = {}
    if show_ids:
        shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {show.id: show for show in shows}
    await _ensure_nuvio_imdb_ids(media_rows, shows_by_id, api_key)

    records: dict[int, dict] = {}
    for media in media_rows:
        show = shows_by_id.get(media.show_id)
        content_id = _nuvio_imdb_id(show or media)
        if not content_id:
            continue
        if (
            media.media_type == MediaType.episode
            and show is not None
            and media.season_number is not None
            and media.episode_number is not None
        ):
            records[media.id] = {
                "content_id": content_id,
                "content_type": "series",
                "title": show.title,
                "season": media.season_number,
                "episode": media.episode_number,
            }
        elif media.media_type in (MediaType.movie, MediaType.series):
            records[media.id] = {
                "content_id": content_id,
                "content_type": media.media_type.value,
                "title": media.title,
            }
    return records


async def _stremio_changed_content_ids(
    db: AsyncSession,
    media_ids: set[int],
    api_key: str | None,
) -> set[str]:
    return {
        record["content_id"]
        for record in (await _stremio_media_records(db, media_ids, api_key)).values()
    }


async def _push_stremio_connection(
    db: AsyncSession,
    conn: MediaServerConnection,
    user_id: int,
    *,
    api_key: str | None,
    changed_media_ids: set[int] | None = None,
    watch_overrides: dict[int, bool] | None = None,
) -> int:
    effective_changed_ids = (
        set(changed_media_ids or set()) | set(watch_overrides or {})
        if changed_media_ids is not None or watch_overrides
        else None
    )
    all_library_records = (
        await _build_nuvio_library_items(db, user_id, api_key=api_key)
        if conn.push_collection
        else []
    )
    library_records = list(all_library_records)
    watched_records = (
        await _build_nuvio_watched_items(
            db,
            user_id,
            media_ids=effective_changed_ids,
            api_key=api_key,
            include_unknown_dates=True,
        )
        if conn.push_watched
        else []
    )
    if watch_overrides and conn.push_watched:
        override_media = await _stremio_media_records(
            db,
            set(watch_overrides),
            api_key,
        )
        watched_at_by_media = await _latest_watched_at(
            db,
            user_id,
            [media_id for media_id, watched in watch_overrides.items() if watched],
        )

        def watch_key(record: dict) -> tuple:
            return (
                record["content_id"],
                record.get("season"),
                record.get("episode"),
            )

        watched_by_key = {watch_key(record): record for record in watched_records}
        for media_id, watched in watch_overrides.items():
            record = override_media.get(media_id)
            if record is None:
                continue
            watched_by_key[watch_key(record)] = {
                **record,
                "watched": watched,
                "watched_at": watched_at_by_media.get(media_id),
            }
        watched_records = list(watched_by_key.values())
    progress_records = (
        await _build_nuvio_progress_items(db, user_id, api_key=api_key)
        if conn.push_playback
        else []
    )
    target_ids = (
        await _stremio_changed_content_ids(db, effective_changed_ids, api_key)
        if effective_changed_ids is not None
        else None
    )
    if target_ids is not None:
        library_records = [
            record for record in library_records if record["content_id"] in target_ids
        ]
        watched_records = [
            record for record in watched_records if record["content_id"] in target_ids
        ]
        progress_records = [
            record for record in progress_records if record["content_id"] in target_ids
        ]

    current_library_ids = {
        item["content_id"]
        for item in all_library_records
    }
    previously_pushed_ids = set(conn.stremio_pushed_library_ids or [])
    removed_library_ids = (
        previously_pushed_ids - current_library_ids
        if conn.push_collection and conn.stremio_pushed_library_ids is not None
        else set()
    )
    if target_ids is not None:
        removed_library_ids &= target_ids

    lock = _stremio_push_locks.setdefault(conn.id, asyncio.Lock())
    async with lock:
        remote_items = await stremio.datastore_get(conn.token, all_items=True)
        remote_by_id = {
            str(item.get("_id")): item
            for item in remote_items
            if isinstance(item, dict) and item.get("_id")
        }
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        candidates: dict[str, dict] = {}

        for record in library_records:
            content_id = str(record["content_id"])
            candidate = dict(
                remote_by_id.get(content_id)
                or _stremio_new_library_item(record, now)
            )
            candidate["removed"] = False
            candidate["temp"] = False
            candidate.setdefault("_ctime", now)
            candidate.setdefault("state", _stremio_default_state())
            candidates[content_id] = candidate

        for content_id in removed_library_ids:
            if content_id not in remote_by_id:
                continue
            candidate = dict(remote_by_id[content_id])
            candidate["removed"] = True
            candidate["temp"] = False
            candidates[content_id] = candidate

        records_by_series: dict[str, list[dict]] = {}
        for record in [*watched_records, *progress_records]:
            if record.get("content_type") == "series":
                records_by_series.setdefault(str(record["content_id"]), []).append(record)
        series_meta = await _stremio_series_metadata(set(records_by_series))

        for record in watched_records:
            content_id = str(record["content_id"])
            is_watched = bool(record.get("watched", True))
            base_item = candidates.get(content_id) or remote_by_id.get(content_id)
            if base_item is None:
                if not is_watched:
                    continue
                base_item = _stremio_new_library_item(
                    record,
                    now,
                    in_library=False,
                )
            candidate = dict(base_item)
            state = {**_stremio_default_state(), **(candidate.get("state") or {})}
            watched_at_ms = record.get("watched_at")
            watched_at = (
                datetime.fromtimestamp(
                    int(watched_at_ms) / 1000,
                    tz=timezone.utc,
                ).isoformat().replace("+00:00", "Z")
                if watched_at_ms is not None
                else None
            )
            season = record.get("season")
            episode = record.get("episode")
            if record.get("content_type") == "movie" or season is None or episode is None:
                state["timesWatched"] = (
                    max(1, int(state.get("timesWatched") or 0))
                    if is_watched
                    else 0
                )
                if not is_watched:
                    state["flaggedWatched"] = 0
                if is_watched:
                    _stremio_advance_last_watched(state, watched_at)
            else:
                videos = _stremio_videos(series_meta.get(content_id, {}))
                video_ids = [str(video["id"]) for video in videos]
                watched_ids = stremio.decode_watched_bitfield(
                    state.get("watched"),
                    video_ids,
                )
                matching_video = next(
                    (
                        video
                        for video in videos
                        if _stremio_video_parts(video)
                        == (int(season), int(episode))
                    ),
                    None,
                )
                if matching_video:
                    video_id = str(matching_video["id"])
                    if is_watched:
                        watched_ids.add(video_id)
                    else:
                        watched_ids.discard(video_id)
                    state["watched"] = stremio.encode_watched_bitfield(
                        watched_ids,
                        video_ids,
                    )
                    if is_watched:
                        _stremio_advance_last_watched(state, watched_at)
            candidate["state"] = state
            candidates[content_id] = candidate

        for record in progress_records:
            content_id = str(record["content_id"])
            base_item = (
                candidates.get(content_id)
                or remote_by_id.get(content_id)
                or _stremio_new_library_item(record, now, in_library=False)
            )
            candidate = dict(base_item)
            state = {**_stremio_default_state(), **(candidate.get("state") or {})}
            state["timeOffset"] = int(record["position"])
            state["duration"] = int(record["duration"])
            if record.get("content_type") == "movie":
                state["video_id"] = content_id
            else:
                videos = _stremio_videos(series_meta.get(content_id, {}))
                matching_video = next(
                    (
                        video
                        for video in videos
                        if _stremio_video_parts(video)
                        == (int(record["season"]), int(record["episode"]))
                    ),
                    None,
                )
                state["video_id"] = (
                    str(matching_video["id"])
                    if matching_video
                    else str(record.get("video_id") or "")
                )
            last_watched_ms = record.get("last_watched")
            if last_watched_ms:
                _stremio_advance_last_watched(
                    state,
                    datetime.fromtimestamp(
                        int(last_watched_ms) / 1000,
                        tz=timezone.utc,
                    ).isoformat().replace("+00:00", "Z"),
                )
            candidate["state"] = state
            candidates[content_id] = candidate

        changes = []
        for content_id, candidate in candidates.items():
            candidate["_mtime"] = now
            existing = remote_by_id.get(content_id)
            if existing is None or not _stremio_same_item(existing, candidate):
                changes.append(candidate)
        for start in range(0, len(changes), BATCH_SIZE):
            await stremio.datastore_put(
                conn.token,
                changes[start : start + BATCH_SIZE],
            )

    if conn.push_collection:
        conn.stremio_pushed_library_ids = sorted(current_library_ids)
    return len(changes)


# Shown on Connections when a full push cannot resolve a WatchEvent to a
# server item (#304). Must not look like an unmatched-TMDB pull warning:
# those have `title` + `reason` + `media_type` and a Match button.
WATCHED_STATE_UNREADABLE_REASON = "Could not read the item's watched state from the server, so nothing was pushed"
WATCHED_LOOKUP_FAILED_REASON = (
    "Not found on this server - no matching library item for this watch"
)


def watched_lookup_failed_warning(media_id: int, media: Media | None, series_name: str | None = None) -> dict:
    """Warning dict for a watch the full-push slow path could not resolve.

    series_name (episodes only) lets Connections group these the same way it
    already groups pull-side unmatched warnings - a large legacy watch
    history against a partial library can produce thousands of these for a
    handful of shows, and one row per episode makes the panel unusable (#400).
    """
    is_episode = bool(media and media.media_type == MediaType.episode)
    return {
        "type": "watched_lookup_failed",
        "media_id": media_id,
        "title": media.title if media else None,
        "media_type": media.media_type.value if media and media.media_type else None,
        "series_name": series_name if is_episode else None,
        "reason": WATCHED_LOOKUP_FAILED_REASON,
    }


PUSH_FAILED_WARNING_CAP = 5000
UNKNOWN_PUSH_FAILURE_REASON = "The server rejected the request or it failed - see the server log"


def push_failed_warning(media_id: int, media: Media | None, action: str, reason: str, series_name: str | None = None) -> dict:
    """Warning dict for a full-push item that was looked up or sent but did not
    land. action is the push key (watched, rating, season rating) so the panel
    can say what was being pushed; reason says why it failed.
    """
    is_episode = bool(media and media.media_type == MediaType.episode)
    return {
        "type": "push_failed",
        "media_id": media_id,
        "title": media.title if media else None,
        "media_type": media.media_type.value if media and media.media_type else None,
        "series_name": series_name if is_episode else None,
        "action": action,
        "reason": reason,
    }


def _progress_push_stats(result: ProgressPushResult | None) -> dict:
    """The playback-progress part of a push job's stats, empty when the job
    pushed no progress. "progress" matches the Nuvio push's own key."""
    if result is None:
        return {}
    return {
        "progress": result.pushed,
        "progress_unchanged": result.unchanged,
        "progress_missing": result.missing,
        "progress_failed": result.failed,
    }


async def _save_push_state(db: AsyncSession, push_state: PushState, connection_id: int) -> None:
    """Persist a push's state without ever masking the push's own outcome."""
    try:
        await push_state.save(db, connection_id)
    except Exception:
        logger.exception("Could not save push state for connection %s", connection_id)
        await db.rollback()


async def _run_full_push(user_id: int, connection_id: int, job_id: int, incremental: bool = False) -> None:
    """Push Scrob's watched status/ratings/collection to one connection.

    A manual push (the default) reconciles everything. `incremental` is for the
    auto-push scheduler: it skips items whose last pushed value is unchanged and
    lookups that recently found nothing (#421, #422), falling back to a full
    reconcile when none happened in the last week - see core/push_state.py.
    """
    import httpx as _httpx
    from routers.webhooks import mark_pushed_watched

    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        if not await _mark_job_running_unless_cancelled(db, job_id):
            print(f"Full push job {job_id} was cancelled before it started - skipping")
            return

        push_state: PushState | None = None
        try:
            conn_result = await db.execute(
                select(MediaServerConnection).where(
                    MediaServerConnection.id == connection_id,
                    MediaServerConnection.user_id == user_id,
                )
            )
            conn = conn_result.scalar_one_or_none()
            if not conn:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message="Connection not found"))
                await db.commit()
                return

            if conn.type == "stremio":
                settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                user_settings = settings_result.scalar_one_or_none()
                api_key = await _get_effective_tmdb_key(db, user_settings)
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(current_step="Pushing to Stremio"))
                await db.commit()
                changed = await _push_stremio_connection(
                    db,
                    conn,
                    user_id,
                    api_key=api_key,
                )
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(
                        status=SyncStatus.completed,
                        total_items=changed,
                        processed_items=changed,
                        stats={"succeeded": changed, "failed": 0},
                    )
                )
                await db.commit()
                logger.info(
                    "Full Stremio push for connection %s: %s changed items",
                    connection_id,
                    changed,
                )
                return

            push_plan = await plan_push(db, conn.id, incremental=incremental)
            push_mode = push_plan.mode
            push_state = await PushState.load(db, conn.id, push_plan)

            if conn.type == "nuvio":
                settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                user_settings = settings_result.scalar_one_or_none()
                api_key = await _get_effective_tmdb_key(db, user_settings)
                library_items = (
                    await _build_nuvio_library_items(db, user_id, api_key=api_key)
                    if conn.push_collection
                    else []
                )
                watched_entries = (
                    await _build_nuvio_watched_entries(db, user_id, api_key=api_key)
                    if conn.push_watched
                    else []
                )
                # Skip what an earlier push already sent with the same
                # watched_at; a full reconcile sends everything (#421).
                watched_items: list[dict] = []
                media_id_by_item: dict[int, int] = {}
                for entry_media_id, item in watched_entries:
                    if push_state.unchanged(entry_media_id, WATCHED, float(item.get("watched_at") or 0)):
                        continue
                    watched_items.append(item)
                    media_id_by_item[id(item)] = entry_media_id
                progress_items = (
                    await _build_nuvio_progress_items(db, user_id, api_key=api_key)
                    if conn.push_playback
                    else []
                )
                total = len(library_items) + len(watched_items) + len(progress_items)
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(total_items=total, processed_items=0, current_step="Pushing to Nuvio")
                )
                await db.commit()

                async def _persist_refresh(session: nuvio.NuvioSession) -> None:
                    conn.token = session.refresh_token
                    await db.commit()

                async def _record_nuvio_page(function_name: str, page: list[dict]) -> None:
                    # Recorded page by page, so a 429 on page 9 doesn't make the
                    # next run resend pages 1-8.
                    if function_name != "sync_push_watched_items":
                        return
                    for pushed in page:
                        pushed_media_id = media_id_by_item.get(id(pushed))
                        if pushed_media_id is not None:
                            push_state.record(pushed_media_id, WATCHED, float(pushed.get("watched_at") or 0))

                try:
                    async with nuvio.connection_lock(conn.id):
                        # See core/nuvio.py's connection_lock docstring - conn may
                        # have been loaded before another request already rotated
                        # this single-use refresh token while this one waited.
                        await db.refresh(conn)
                        if conn.push_collection:
                            # Merge rather than replace: a full/scheduled push only knows
                            # the current local library, not what changed since last time,
                            # so it must never drop remote-only items it can't account for.
                            # Real removals still propagate through the real-time delta
                            # push (_push_nuvio_library_delta) when an item is uncollected.
                            await nuvio.merge_library(
                                conn.url,
                                conn.token,
                                _nuvio_profile_id(conn),
                                additions=library_items,
                                removed_content_ids=set(),
                                on_refresh=_persist_refresh,
                                api_key=conn.app_key,
                            )
                        if watched_items or progress_items:
                            await nuvio.push_sync_items(
                                conn.url,
                                conn.token,
                                _nuvio_profile_id(conn),
                                watched_items,
                                progress_items,
                                on_refresh=_persist_refresh,
                                on_page=_record_nuvio_page,
                                api_key=conn.app_key,
                            )
                finally:
                    await _save_push_state(db, push_state, conn.id)

                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(
                        status=SyncStatus.completed,
                        processed_items=total,
                        stats={
                            "succeeded": total,
                            "failed": 0,
                            "collection": len(library_items),
                            "watched": len(watched_items),
                            "progress": len(progress_items),
                            "skipped": push_state.skipped,
                            "mode": push_mode,
                        },
                    )
                )
                await db.commit()
                logger.info(
                    "Nuvio push (%s) for connection %s: %s collection, %s watched "
                    "(%s unchanged, skipped), and %s progress items",
                    push_mode,
                    connection_id,
                    len(library_items),
                    len(watched_items),
                    push_state.skipped,
                    len(progress_items),
                )
                return

            conn_source = CollectionSource(conn.type)

            if conn.type == "plex" and conn.plex_push_watchlist:
                # The reconcile can import remote-only items when the pull
                # direction is also enabled, so it needs a TMDB key here too.
                wl_settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                wl_tmdb_key = await _get_effective_tmdb_key(db, wl_settings_result.scalar_one_or_none())
                await _reconcile_plex_watchlist(user_id, conn.id, wl_tmdb_key)

            # Resume points go first and on their own: they are not part of
            # the watched/ratings item count below, and a connection that only
            # pushes playback progress must not stop at "nothing to push".
            progress_result: ProgressPushResult | None = None
            if conn.type == "plex" and conn.push_playback:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(current_step="Pushing playback progress"))
                await db.commit()
                progress_result = await push_progress_to_plex(db, conn, user_id, push_state)
                print(
                    f"Full push ({push_mode}) for connection {connection_id}: playback progress "
                    f"{progress_result.pushed} pushed, {progress_result.unchanged} already current, "
                    f"{progress_result.missing} not on the server, {progress_result.failed} failed"
                )
            progress_stats = _progress_push_stats(progress_result)

            watched_ids: set[int] = set()
            ratings_map: RatingChanges = {}

            if conn.push_watched:
                # completed only - a WatchEvent can also be a started-but-
                # unfinished play (#253) or a manually logged partial watch,
                # and pushing one of those marks the item fully watched.
                watched_result = await db.execute(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == user_id,
                        WatchEvent.completed == True,  # noqa: E712
                    ).distinct()
                )
                watched_ids = {row[0] for row in watched_result.all()}

                # A show mid-rewatch has deliberately unwatched episodes on
                # the server again (seasons not yet reached this cycle) -
                # pushing full history would re-mark all of them watched and
                # destroy the server's own Next Up/Continue Watching position
                # for that show (#306). Scope those shows' pushed set to what
                # has actually been (re)watched this cycle instead; shows
                # with no active rewatch (or a completed one) keep today's
                # full-history behaviour. The excluded episodes are simply
                # omitted from this push, not actively unmarked, so anyone
                # whose server legitimately has them watched from before the
                # rewatch keeps that - same "don't push_watched=False"
                # asymmetry _handle_unwatch_toggle already relies on.
                show_id_by_media: dict[int, int] = {}
                watched_list = list(watched_ids)
                for i in range(0, len(watched_list), _MAX_IN_PARAMS):
                    chunk = watched_list[i : i + _MAX_IN_PARAMS]
                    rows = await db.execute(
                        select(Media.id, Media.show_id).where(Media.id.in_(chunk), Media.show_id.isnot(None))
                    )
                    show_id_by_media.update(dict(rows.all()))

                show_ids = list(set(show_id_by_media.values()))
                active_rewatches_by_show_id = await get_active_rewatches_for_shows(db, user_id, show_ids) if show_ids else {}
                if active_rewatches_by_show_id:
                    progress_q = await db.execute(
                        select(RewatchProgress.media_id).where(
                            RewatchProgress.rewatch_id.in_([r.id for r in active_rewatches_by_show_id.values()])
                        )
                    )
                    rewatch_progressed_media_ids = {row[0] for row in progress_q.all()}
                    watched_ids = {
                        mid for mid in watched_ids
                        if show_id_by_media.get(mid) not in active_rewatches_by_show_id
                        or mid in rewatch_progressed_media_ids
                    }

            if conn.push_ratings:
                ratings_query = select(Rating.media_id, Rating.season_number, Rating.rating).where(
                    Rating.user_id == user_id,
                    Rating.rating.isnot(None),
                    Rating.episode_order.is_(None),
                )
                if conn.type == "silo":
                    # Silo has no episode ratings.
                    ratings_query = ratings_query.join(Media, Media.id == Rating.media_id).where(
                        Media.media_type != MediaType.episode
                    )
                ratings_result = await db.execute(ratings_query)
                ratings_map = {
                    (media_id, season_number): float(rating)
                    for media_id, season_number, rating in ratings_result.all()
                }

            all_media_ids = watched_ids | {media_id for media_id, _ in ratings_map}
            if not all_media_ids:
                if progress_result is not None:
                    await _save_push_state(db, push_state, connection_id)
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed, total_items=0, processed_items=0,
                    **({"stats": {"succeeded": 0, "failed": 0, "mode": push_mode, **progress_stats}} if progress_stats else {}),
                ))
                await db.commit()
                print(f"Full push for connection {connection_id}: nothing to push")
                return

            # A scheduled push leaves out what an earlier push already sent with
            # the same value (#422): every re-sent rating is a write on the
            # server, every re-sent watched flag a read first.
            watched_todo = {mid for mid in watched_ids if not push_state.unchanged(mid, WATCHED, 1.0)}
            watched_at_by_media = await _latest_watched_at(db, user_id, list(watched_todo)) if watched_todo else {}
            ratings_todo = {
                (mid, season_number): rating
                for (mid, season_number), rating in ratings_map.items()
                if not push_state.unchanged(
                    mid,
                    RATING if season_number is None else season_rating_key(season_number),
                    rating,
                )
            }

            # Fast path: items we've already synced from this server have a known source_id
            source_ids_map: dict[int, list[str]] = {}
            all_media_list = list(all_media_ids)
            for i in range(0, len(all_media_list), _MAX_IN_PARAMS):
                chunk = all_media_list[i : i + _MAX_IN_PARAMS]
                files_chunk = await db.execute(
                    select(CollectionFile.source_id, Collection.media_id)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(
                        Collection.user_id == user_id,
                        Collection.media_id.in_(chunk),
                        CollectionFile.source == conn_source,
                        # Not just the source type - a ratingKey/item ID from a
                        # different connection of the same type (e.g. another
                        # Plex server) is meaningless here and would push to
                        # the wrong server. Items missing a connection_id
                        # (pre-migration data) fall through to the slow path.
                        CollectionFile.connection_id == conn.id,
                        CollectionFile.source_id.isnot(None),
                    )
                )
                for source_id, media_id in files_chunk.all():
                    source_ids_map.setdefault(media_id, []).append(source_id)

            # Slow path: unknown items and Plex season ratings need media metadata.
            missing_ids = all_media_ids - set(source_ids_map)
            season_rating_ids = {
                media_id
                for media_id, season_number in ratings_map
                if season_number is not None
            }
            lookup_media_ids = missing_ids | season_rating_ids
            media_info: dict[int, Media] = {}
            show_tmdb_map: dict[int, int] = {}  # show.id → show.tmdb_id
            show_tvdb_map: dict[int, int] = {}  # show.id → show.tvdb_id, fallback for TVDB-only shows (#436)
            show_title_map: dict[int, str] = {}  # show.id → show.title, for grouping lookup-failed warnings (#400)

            if lookup_media_ids:
                media_rows_list = await _select_in_chunks(
                    db,
                    lambda chunk: select(Media).where(Media.id.in_(chunk)),
                    list(lookup_media_ids),
                )
                for media in media_rows_list:
                    media_info[media.id] = media

                show_ids_needed = {m.show_id for m in media_info.values() if m.show_id is not None}
                if show_ids_needed:
                    show_ids_list = list(show_ids_needed)
                    for i in range(0, len(show_ids_list), _MAX_IN_PARAMS):
                        chunk = show_ids_list[i : i + _MAX_IN_PARAMS]
                        show_rows = await db.execute(select(Show.id, Show.tmdb_id, Show.tvdb_id, Show.title).where(Show.id.in_(chunk)))
                        for row in show_rows.all():
                            show_tmdb_map[row[0]] = row[1]
                            if row[2] is not None:
                                show_tvdb_map[row[0]] = row[2]
                            show_title_map[row[0]] = row[3]

            # For Jellyfin/Emby, AnyProviderIdEquals can't be trusted to
            # narrow results on every server version - a per-item lookup can
            # silently degrade into a full library scan (#300). When this job
            # actually needs live lookups against one of those connections,
            # build a movie/series tmdb_id -> item_id index once up front
            # instead, so every per-item lookup below is a dict lookup (or,
            # for episodes, one cheap SeriesId-scoped request) rather than a
            # request against the unreliable filter.
            jellyfin_movie_index: dict[int, str] = {}
            jellyfin_series_index: dict[int, str] = {}
            jellyfin_series_tvdb_index: dict[int, str] = {}
            if conn.type in ("jellyfin", "emby") and media_info:
                client_mod = jellyfin if conn.type == "jellyfin" else emby
                if any(m.media_type == MediaType.movie for m in media_info.values()):
                    jellyfin_movie_index = await client_mod.build_tmdb_index(conn.url, conn.token, "Movie")
                if any(m.media_type == MediaType.episode for m in media_info.values()):
                    jellyfin_series_index = await client_mod.build_tmdb_index(conn.url, conn.token, "Series")
                    # Shows Scrob only ever matched via TVDB (e.g. a legacy-agent
                    # Plex library) have no Show.tmdb_id at all, so the index
                    # above can never resolve them - and a show with both ids
                    # still misses it when the server only knows the series by
                    # its TVDB id (a TVDB-scraped library, #429). Only build
                    # this second, TVDB-keyed index when at least one such show
                    # is actually in play (#436).
                    if any(
                        m.media_type == MediaType.episode and m.show_id and show_tvdb_map.get(m.show_id)
                        and (not show_tmdb_map.get(m.show_id) or show_tmdb_map[m.show_id] not in jellyfin_series_index)
                        for m in media_info.values()
                    ):
                        jellyfin_series_tvdb_index = await client_mod.build_tvdb_index(conn.url, conn.token, "Series")

            silo_seasons: dict[tuple[str, int], asyncio.Task] = {}
            if conn.type == "silo" and media_info:
                if any(m.media_type == MediaType.movie for m in media_info.values()):
                    jellyfin_movie_index, _ = await silo.build_provider_indexes(
                        conn.url, conn.token, "Movie", conn.server_user_id
                    )
                if any(m.media_type == MediaType.episode for m in media_info.values()):
                    jellyfin_series_index, jellyfin_series_tvdb_index = await silo.build_provider_indexes(
                        conn.url, conn.token, "Series", conn.server_user_id
                    )

            # Build push list: (action, source_id, [rating])
            push_items: list[tuple] = []

            # Jellyfin/Emby's UserDataSaved webhook can echo a mark-watched push
            # straight back and, without this, land as a brand new WatchEvent
            # stamped at push time (see #247/#251). Its echo-suppression token
            # is armed in _push_watched_group below, right before the actual
            # mark_watched call - not here, up front: a full push of a large
            # library runs well past the token's 10-minute TTL, so anything
            # armed at the start of the job would have expired before its own
            # echo came back (#372).
            echoes_watched = conn.type in ("jellyfin", "emby", "silo")

            # A combined multi-episode file (Jellyfin/Emby's IndexNumber..
            # IndexNumberEnd) is ONE server item shared by N local media rows.
            # Pushing watched N times - once per row, as the code used to -
            # makes the server echo N times, and each echo (correctly) expands
            # over all N rows, since the payload can't say which sub-episode
            # triggered it. N echoes x N rows raced the 5-minute duplicate
            # guard below into writing spurious WatchEvent rows even though N
            # tokens were armed for exactly N echoes (#298). Grouping every
            # media row by its resolved server item id and sending exactly one
            # mark_watched per group - after arming a token for every row in
            # it - balances the books: one echo, expanded over exactly the
            # rows whose tokens were armed for it.
            watched_sid_to_mids: dict[str, set[int]] = {}
            # Jellyfin/Emby's own watched state for every sid in
            # watched_sid_to_mids, batch-fetched right before the push loop
            # below runs (see #362) - _already_watched_on_server then reads
            # this instead of making its own request per item.
            jellyfin_watched_state: dict[str, bool] = {}

            if conn.push_watched:
                for mid in watched_todo:
                    for sid in source_ids_map.get(mid, []):
                        if echoes_watched:
                            watched_sid_to_mids.setdefault(sid, set()).add(mid)
                        else:
                            push_items.append(("watched", sid, mid))

            if conn.push_ratings:
                for (mid, season_number), rating in ratings_todo.items():
                    if season_number is not None:
                        continue
                    for sid in source_ids_map.get(mid, []):
                        push_items.append(("rating", sid, rating, mid))

            # Items that need live lookup: defer as coroutines resolved during push.
            lookup_items: list[tuple] = []
            # Watched items still needing a live server-item lookup (Jellyfin/
            # Emby only) - resolved up front, below, so a combined file with
            # some rows already known and some still missing still lands in
            # one shared group instead of being pushed twice.
            watched_lookup_mids: list[int] = []

            if missing_ids:
                if conn.push_watched:
                    for mid in watched_todo & missing_ids:
                        if mid in media_info:
                            if echoes_watched:
                                watched_lookup_mids.append(mid)
                            else:
                                lookup_items.append(("watched", mid))
                if conn.push_ratings:
                    for key, rating in ratings_todo.items():
                        mid, season_number = key
                        if season_number is None and mid in missing_ids and mid in media_info:
                            lookup_items.append(("rating", mid, rating))
            if conn.type == "plex" and conn.push_ratings:
                for (mid, season_number), rating in ratings_todo.items():
                    if season_number is not None and mid in media_info:
                        lookup_items.append(("season_rating", mid, season_number, rating))

            watched_group_row_count = sum(len(mids) for mids in watched_sid_to_mids.values())
            total = len(push_items) + len(lookup_items) + watched_group_row_count + len(watched_lookup_mids)
            if total == 0:
                if progress_result is not None:
                    await _save_push_state(db, push_state, connection_id)
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed, total_items=0, processed_items=0,
                    stats={"succeeded": 0, "failed": 0, "skipped": push_state.skipped, "mode": push_mode, **progress_stats},
                ))
                await db.commit()
                print(f"Full push ({push_mode}) for connection {connection_id}: nothing to send"
                      f"{f' ({push_state.skipped} unchanged, skipped)' if push_state.skipped else ' - no items found for this server'}")
                return

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total, processed_items=0, current_step="Pushing watched status & ratings"))
            await db.commit()
            print(f"Full push ({push_mode}) for connection {connection_id}: pushing {total} items, {push_state.skipped} unchanged and skipped ({len(push_items)} known, {len(lookup_items)} via live lookup, {watched_group_row_count} watched rows in {len(watched_sid_to_mids)} groups, {len(watched_lookup_mids)} watched rows pending lookup)...")

            sem = asyncio.Semaphore(10)
            # Separate, higher limit for _resolve_watched_lookup only - a
            # read-only "does this exist" check, unlike everything else
            # sharing `sem` (which also issues mutating mark_watched/
            # set_rating calls and is kept conservative on purpose). A large
            # legacy watch history against a partial library can mean
            # thousands of these, almost all misses, and gating them behind
            # the same limit as writes made a full push take minutes longer
            # than it needed to (#400).
            lookup_sem = asyncio.Semaphore(25)
            _PROGRESS_INTERVAL = 20

            def _extract_source_id(item_dict: dict | None) -> str | None:
                if not item_dict:
                    return None
                if conn.type == "plex":
                    rk = item_dict.get("ratingKey")
                    return str(rk) if rk else None
                return item_dict.get("Id")

            # The full server item behind each resolved lookup, by its server id,
            # so a Plex rating push can compare userRating without fetching the
            # item again.
            found_items: dict[str, dict] = {}

            # Why an item failed, by media id, filled in where the failure is
            # known and turned into warnings when the item's push resolves.
            fail_reasons: dict[int, str] = {}

            def _why(mid: int, reason: str) -> None:
                fail_reasons[mid] = reason

            def _finish_lookup(mid: int, found: dict | None) -> str | None:
                sid = _extract_source_id(found)
                if sid:
                    found_items[sid] = found
                    push_state.forget(mid, MISS)
                else:
                    # Not on the server (yet): don't repeat the request on every
                    # scheduled run - see core/push_state.MISS_TTL.
                    push_state.record_miss(mid)
                return sid

            async def _find_source_id(mid: int) -> str | None:
                m = media_info.get(mid)
                if not m or not m.tmdb_id:
                    _why(mid, "No TMDB ID on this item, so it cannot be looked up on the server")
                    return None
                if m.media_type == MediaType.movie:
                    if conn.type == "plex":
                        if push_state.recent_miss(mid):
                            _why(mid, "Not found in the Plex library on a recent run (retried later)")
                            return None
                        sid = _finish_lookup(mid, await plex.find_movie_by_tmdb_id(conn.url, conn.token, m.tmdb_id))
                        if not sid:
                            _why(mid, "Movie not found in the Plex library by TMDB ID")
                        return sid
                    else:
                        # Resolved from the job's pre-built index (#300) -
                        # already the item id itself, no request needed.
                        sid = jellyfin_movie_index.get(m.tmdb_id)
                        if not sid:
                            _why(mid, "Movie not found in the server library by TMDB ID")
                        return sid
                elif m.media_type == MediaType.episode:
                    show_tmdb = show_tmdb_map.get(m.show_id) if m.show_id else None
                    show_tvdb = show_tvdb_map.get(m.show_id) if m.show_id else None
                    if (not show_tmdb and not show_tvdb) or m.season_number is None or m.episode_number is None:
                        _why(mid, "The show has no TMDB or TVDB ID, or the episode has no season or episode number")
                        return None
                    if push_state.recent_miss(mid):
                        _why(mid, "Not found on the server on a recent run (retried later)")
                        return None
                    if conn.type == "plex":
                        if not show_tmdb:
                            _why(mid, "Plex lookup needs a TMDB ID and this show only has a TVDB ID")
                            return None
                        found = await plex.find_episode_by_ids(conn.url, conn.token, show_tmdb, m.season_number, m.episode_number)
                        why_missing = "Show or episode not found in the Plex library by TMDB ID, season and episode number"
                    else:
                        series_id = jellyfin_series_index.get(show_tmdb) if show_tmdb else None
                        if not series_id and show_tvdb:
                            series_id = jellyfin_series_tvdb_index.get(show_tvdb)
                        if not series_id:
                            _why(mid, "Show not found in the server library")
                            return None
                        if conn.type == "silo":
                            try:
                                found = await silo.find_episode_in_series(
                                    conn.url, conn.token, series_id, m.season_number, m.episode_number,
                                    user_id=conn.server_user_id, seasons=silo_seasons,
                                )
                            except silo.SiloAPIError as exc:
                                _why(mid, str(exc))
                                return None
                        else:
                            client_mod = jellyfin if conn.type == "jellyfin" else emby
                            found = await client_mod.find_episode_in_series(
                                conn.url, conn.token, series_id, m.season_number, m.episode_number, user_id=conn.server_user_id
                            )
                        why_missing = "Episode not found in the show on the server by season and episode number"
                    sid = _finish_lookup(mid, found)
                    if not sid:
                        _why(mid, why_missing)
                    return sid
                else:
                    _why(mid, "Show-level items are not pushed (only movies, episodes and seasons)")
                    return None

            async def _plex_rating_matches(sid: str, rating: float) -> bool:
                """True when Plex already holds this exact rating for the item.
                PUT /:/rate is a write on Plex's own database even when the value
                is unchanged, so don't issue one that changes nothing (#422). If
                the item can't be read, say False and let the write happen, as
                it always did."""
                item = found_items.get(sid)
                try:
                    if item is None:
                        item = await plex.get_item(conn.url, conn.token, sid)
                    if item is None or item.get("userRating") is None:
                        return False
                    return abs(float(item["userRating"]) - rating) < 0.05
                except (TypeError, ValueError):
                    return False

            async def _set_rating(client: _httpx.AsyncClient, sid: str, rating: float) -> bool:
                if conn.type == "plex":
                    if await _plex_rating_matches(sid, rating):
                        return True
                    return await plex.set_rating(conn.url, conn.token, sid, rating, client=client)
                if conn.type == "jellyfin":
                    return await jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                if conn.type == "silo":
                    return await silo.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                return await emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)

            def _note_push(mid: int, key: str, value: float, ok: bool) -> None:
                """Remember a successful push (or that one failed, so a sibling
                that worked can't mark the item as done) - core/push_state.py."""
                if ok:
                    push_state.record(mid, key, value)
                else:
                    push_state.fail(mid, key)

            async def _already_watched_on_server(sid: str) -> bool | None:
                """Plex's /:/scrobble (and Jellyfin/Emby's mark-watched call)
                are not idempotent - calling them on an item the server
                already shows as watched still bumps its last-viewed
                timestamp and mints a fresh watch-history/activity entry
                dated today, with no way to backdate it. Unconditionally
                re-pushing a user's entire watched history on every full
                push was silently corrupting the server's own watch
                history/activity feed on every run (#302). Always check the
                server's own current state first and skip the push
                entirely when it already agrees.

                Returns None when the check itself couldn't be completed
                (network error, item not found) - callers must treat that
                the same as "don't push": guessing wrong here risks the
                exact corruption this exists to prevent, whereas skipping a
                genuinely-new watch just means it's retried on the next
                full push instead.
                """
                try:
                    if conn.type == "plex":
                        item = await plex.get_item(conn.url, conn.token, sid)
                        if item is None:
                            return None
                        return int(item.get("viewCount") or 0) > 0
                    else:
                        # Batch-fetched up front into jellyfin_watched_state
                        # (#362) instead of a get_item call per sid here - a
                        # sid missing from it means "not found", the same
                        # signal get_item's None used to carry.
                        return jellyfin_watched_state.get(sid)
                except Exception:
                    return None

            async def _push_known(client: _httpx.AsyncClient, item: tuple) -> bool:
                async with sem:
                    try:
                        if item[0] == "watched":
                            sid = item[1]
                            already = await _already_watched_on_server(sid)
                            if already is None:
                                _why(item[2], WATCHED_STATE_UNREADABLE_REASON)
                                return False
                            if already:
                                return True
                            if conn.type == "plex":
                                ok = await plex.mark_watched(conn.url, conn.token, sid, client=client)
                                if ok:
                                    await _record_plex_pending_push(user_id, item[2])
                                return ok
                            elif conn.type == "jellyfin":
                                return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(item[2]))
                            else:
                                return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(item[2]))
                        else:
                            return await _set_rating(client, item[1], item[2])
                    except Exception as exc:
                        _why(item[2] if item[0] == "watched" else item[3], f"Unexpected error: {exc}")
                        return False

            async def _push_lookup(client: _httpx.AsyncClient, item: tuple) -> bool:
                async with sem:
                    try:
                        mid = item[1]
                        if item[0] == "season_rating":
                            media = media_info.get(mid)
                            if not media or not media.tmdb_id:
                                _why(mid, "No TMDB ID on this show, so its season cannot be looked up")
                                return False
                            miss_key = season_miss_key(item[2])
                            if push_state.recent_miss(mid, miss_key):
                                _why(mid, "Season not found in the Plex library on a recent run (retried later)")
                                return False
                            sid = await plex.resolve_season_rating_key(
                                conn.url,
                                conn.token,
                                media.tmdb_id,
                                item[2],
                            )
                            if not sid:
                                push_state.record_miss(mid, miss_key)
                                _why(mid, "Show or season not found in the Plex library by TMDB ID and season number")
                                return False
                            push_state.forget(mid, miss_key)
                            return await _set_rating(client, sid, item[3])
                        sid = await _find_source_id(mid)
                        if not sid:
                            return False
                        if item[0] == "watched":
                            already = await _already_watched_on_server(sid)
                            if already is None:
                                _why(mid, WATCHED_STATE_UNREADABLE_REASON)
                                return False
                            if already:
                                return True
                            if conn.type == "plex":
                                ok = await plex.mark_watched(conn.url, conn.token, sid, client=client)
                                if ok:
                                    await _record_plex_pending_push(user_id, mid)
                                return ok
                            elif conn.type == "jellyfin":
                                mark_pushed_watched(user_id, mid)
                                return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(mid))
                            else:
                                mark_pushed_watched(user_id, mid)
                                return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=watched_at_by_media.get(mid))
                        else:
                            return await _set_rating(client, sid, item[2])
                    except Exception as exc:
                        _why(item[1], f"Unexpected error: {exc}")
                        return False

            async def _resolve_watched_lookup(mid: int) -> tuple[int, str | None]:
                async with lookup_sem:
                    return mid, await _find_source_id(mid)

            async def _push_watched_group(client: _httpx.AsyncClient, sid: str, mids: set[int]) -> bool:
                # One deduped mark_watched per server item, expanded over the N
                # local rows that share it (#298). The echo-suppression token
                # for every one of those rows is armed here, immediately before
                # the call - not when this group was queued: on a long push
                # that was minutes ago, past the token's 10-minute TTL (#372).
                # Arming only once the already-watched checks have passed also
                # means a skipped push leaves no stray token behind.
                async with sem:
                    try:
                        already = await _already_watched_on_server(sid)
                        if already is None:
                            for mid in mids:
                                _why(mid, WATCHED_STATE_UNREADABLE_REASON)
                            return False
                        if already:
                            return True
                        for mid in mids:
                            mark_pushed_watched(user_id, mid)
                        # A combined file's rows share one server item, so any
                        # one row's watched_at stands in for the group.
                        group_played_at = watched_at_by_media.get(next(iter(mids)))
                        if conn.type == "jellyfin":
                            return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=group_played_at)
                        elif conn.type == "silo":
                            return await silo.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client)
                        else:
                            return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client, played_at=group_played_at)
                    except Exception as exc:
                        for mid in mids:
                            _why(mid, f"Unexpected error: {exc}")
                        return False

            done = 0
            succeeded = 0
            failed_count = 0
            # Items where the server-side item couldn't be resolved at all
            # (as opposed to a transient push/network failure) - the "silent
            # drop" the job's own stats.failed count doesn't call out on its
            # own (#300).
            lookup_warnings: list[dict] = []

            async with _httpx.AsyncClient(timeout=_httpx.Timeout(15.0), follow_redirects=False) as client:
                if watched_lookup_mids:
                    resolved = await asyncio.gather(*[_resolve_watched_lookup(mid) for mid in watched_lookup_mids])
                    newly_failed = 0
                    for mid, sid in resolved:
                        if sid:
                            watched_sid_to_mids.setdefault(sid, set()).add(mid)
                        else:
                            newly_failed += 1
                            m = media_info.get(mid)
                            series_name = show_title_map.get(m.show_id) if m and m.show_id else None
                            lookup_warnings.append(watched_lookup_failed_warning(mid, m, series_name=series_name))
                    if newly_failed:
                        done += newly_failed
                        failed_count += newly_failed
                        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                        await db.commit()
                        await _raise_if_cancelled(db, job_id)

                # Every sid that will need an already-watched check below is
                # now known (watched_sid_to_mids is fully populated, including
                # anything just resolved above) - fetch Jellyfin/Emby's own
                # watched state for all of them in one batched pass instead of
                # a get_item call per sid inside _already_watched_on_server
                # (#362). Plex still checks per-item (plex.get_item), which
                # this doesn't touch.
                if echoes_watched and watched_sid_to_mids:
                    client_mod = {"jellyfin": jellyfin, "emby": emby, "silo": silo}[conn.type]
                    jellyfin_watched_state = await client_mod.get_items_watched_state(
                        conn.url, conn.token, list(watched_sid_to_mids.keys()),
                        user_id=conn.server_user_id, client=client,
                    )

                # (coroutine, weight) pairs - a grouped watched push counts as
                # every media row it covers once it resolves, not as 1, so
                # processed_items still sums to total at completion.
                async def _tracked(coro, notes: list[tuple[int, str, float]]) -> bool:
                    ok = await coro
                    for note_mid, note_key, note_value in notes:
                        _note_push(note_mid, note_key, note_value, ok is True)
                        if ok is not True and len(lookup_warnings) < PUSH_FAILED_WARNING_CAP:
                            m = media_info.get(note_mid)
                            series_name = show_title_map.get(m.show_id) if m and m.show_id else None
                            lookup_warnings.append(push_failed_warning(
                                note_mid, m, note_key,
                                fail_reasons.get(note_mid, UNKNOWN_PUSH_FAILURE_REASON),
                                series_name=series_name,
                            ))
                    return ok

                def _item_notes(item: tuple) -> list[tuple[int, str, float]]:
                    # push_items: ("watched", sid, mid) / ("rating", sid, rating, mid);
                    # lookup_items: ("watched", mid) / ("rating", mid, rating) /
                    # ("season_rating", mid, season_number, rating).
                    kind = item[0]
                    if kind == "season_rating":
                        return [(item[1], season_rating_key(item[2]), item[3])]
                    if kind == "watched":
                        return [(item[2] if len(item) == 3 else item[1], WATCHED, 1.0)]
                    mid = item[3] if len(item) == 4 else item[1]
                    rating = item[2]
                    return [(mid, RATING, rating)]

                weighted: list[tuple] = (
                    [(_tracked(_push_known(client, item), _item_notes(item)), 1) for item in push_items]
                    + [(_tracked(_push_lookup(client, item), _item_notes(item)), 1) for item in lookup_items]
                    + [
                        (_tracked(_push_watched_group(client, sid, mids), [(m, WATCHED, 1.0) for m in mids]), len(mids))
                        for sid, mids in watched_sid_to_mids.items()
                    ]
                )

                async def _weighted(coro, weight: int) -> tuple[bool, int]:
                    return await coro, weight

                for future in asyncio.as_completed([_weighted(c, w) for c, w in weighted]):
                    result, weight = await future
                    prev_done = done
                    done += weight
                    if result is True:
                        succeeded += weight
                    else:
                        failed_count += weight
                    if done // _PROGRESS_INTERVAL != prev_done // _PROGRESS_INTERVAL:
                        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                        await db.commit()
                        await _raise_if_cancelled(db, job_id)

            await _save_push_state(db, push_state, connection_id)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.completed,
                processed_items=total,
                stats={"succeeded": succeeded, "failed": failed_count, "skipped": push_state.skipped, "mode": push_mode, **progress_stats},
                warnings=lookup_warnings or None,
            ))
            await db.commit()
            print(f"Full push ({push_mode}) for connection {connection_id}: {succeeded}/{total} succeeded, {failed_count} failed, {push_state.skipped} unchanged and skipped"
                  f"{f', {len(lookup_warnings)} warnings' if lookup_warnings else ''}")

        except SyncCancelled:
            print(f"Full push for connection {connection_id} cancelled")
            if push_state:
                # What did go through is still worth remembering.
                await _save_push_state(db, push_state, connection_id)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled))
            await db.commit()

        except Exception as e:
            import traceback
            traceback.print_exc()
            if push_state:
                await _save_push_state(db, push_state, connection_id)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


@router.post("/connection/{connection_id}/push")
async def push_upstream(
    connection_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)
    if not conn.push_enabled:
        raise HTTPException(
            status_code=400,
            detail="Enable 'Scrob → Server' push flags for this connection first",
        )

    source_map = {
        "jellyfin": CollectionSource.jellyfin,
        "emby": CollectionSource.emby,
        "plex": CollectionSource.plex,
        "nuvio": CollectionSource.nuvio,
        "stremio": CollectionSource.stremio,
        "silo": CollectionSource.silo,
    }
    source = source_map.get(conn.type, CollectionSource.jellyfin)
    job = SyncJob(user_id=current_user.id, source=source, status=SyncStatus.pending, connection_id=connection_id, job_type="push")
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(_run_full_push, current_user.id, connection_id, job.id)
    return {"status": "started", "job_id": job.id, "message": "Full upstream push is running in the background"}


@router.post("/jellyfin")
async def sync_jellyfin(
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    conn_result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "jellyfin",
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    if not conn_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="No Jellyfin connection configured")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.jellyfin, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_jellyfin_sync, current_user.id, job.id, movie_limit, show_limit)
    return {"status": "started", "job_id": job.id, "message": "Jellyfin sync is running in the background"}


@router.post("/emby")
async def sync_emby(
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    conn_result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "emby",
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    if not conn_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="No Emby connection configured")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.emby, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_emby_sync, current_user.id, job.id, movie_limit, show_limit)
    return {"status": "started", "job_id": job.id, "message": "Emby sync is running in the background"}


@router.post("/plex")
async def sync_plex(
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    conn_result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "plex",
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    if not conn_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="No Plex connection configured")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.plex, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_plex_sync, current_user.id, job.id, movie_limit, show_limit)
    return {"status": "started", "job_id": job.id, "message": "Plex sync is running in the background"}


@router.get("/status")
async def get_sync_status(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    # A high enough limit that a long-running job (e.g. a large MDBList push) doesn't
    # fall out of the window just because other sync jobs (connection scans, etc.)
    # fired while it was still in flight — the frontend pollers each pick out their
    # own source from this list and would otherwise lose track of it mid-run.
    query = select(SyncJob).where(SyncJob.user_id == current_user.id).order_by(SyncJob.created_at.desc()).limit(20)
    result = await db.execute(query)
    jobs = result.scalars().all()
    return jobs


@router.post("/heal")
async def heal_metadata(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Re-enrich all collection items that are missing poster/date metadata."""
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    effective_key = await _get_effective_tmdb_key(db, settings)
    job = SyncJob(user_id=current_user.id, source=CollectionSource.tmdb, job_type="heal", status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)
    background_tasks.add_task(run_heal, current_user.id, effective_key, job.id)
    return {"status": "started", "message": "Metadata heal is running in the background"}


async def run_heal(user_id: int, api_key: str, job_id: int | None = None):
    from models.show import Show
    from routers.webhooks import _find_or_create_show
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        async def _update_job(**kwargs):
            if job_id is None:
                return
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(updated_at=func.now(), **kwargs))
            await db.commit()

        try:
            await _update_job(status=SyncStatus.running)
            await _raise_if_cancelled(db, job_id)

            # ── Phase 1: Re-enrich items that have show linkage but missing poster ──
            coll_q = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .where(
                    Collection.user_id == user_id,
                    Media.poster_path.is_(None),
                )
            )
            items = coll_q.scalars().all()

            movies = [m for m in items if m.media_type == MediaType.movie and m.tmdb_id]
            # Episodes enriched from TVDB (see #101) have no real TMDB
            # counterpart to re-fetch — retrying would just 404 every time.
            episodes = [
                m for m in items
                if m.media_type == MediaType.episode and m.show_id and m.season_number is not None
                and m.episode_number is not None and not is_unmapped_tvdb_episode(m)
            ]

            if movies or episodes:
                print(f"Heal: {len(movies)} movies, {len(episodes)} episodes to re-enrich for user {user_id}")

                show_ids = list({m.show_id for m in episodes})
                show_tmdb_map: dict[int, int] = {}
                if show_ids:
                    shows_q = await db.execute(select(Show).where(Show.id.in_(show_ids)))
                    for s in shows_q.scalars().all():
                        if s.tmdb_id:
                            show_tmdb_map[s.id] = s.tmdb_id

                to_enrich = [(m, None) for m in movies] + [
                    (m, show_tmdb_map[m.show_id]) for m in episodes if m.show_id in show_tmdb_map
                ]
                await _update_job(total_items=len(to_enrich), processed_items=0, current_step="Re-enriching metadata")
                await batch_enrich_items(db, to_enrich, api_key=api_key, user_id=user_id)
                await db.commit()
                await _update_job(processed_items=len(to_enrich))
                print(f"Heal: re-enriched {len(to_enrich)} items for user {user_id}")
            else:
                print(f"Heal: nothing to re-enrich for user {user_id}")
                await _update_job(total_items=0, processed_items=0, current_step="Re-enriching metadata")

            await _raise_if_cancelled(db, job_id)

            # ── Phase 2: Recover orphaned episodes via Jellyfin/Emby ─────────────
            # Webhook-created episodes may have show_id=None if the show wasn't in
            # the DB yet. Look them up by their source ID to re-link and enrich them.
            orphan_q = await db.execute(
                select(Media, CollectionFile, MediaServerConnection)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .join(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
                .where(
                    Collection.user_id == user_id,
                    Media.media_type == MediaType.episode,
                    Media.show_id.is_(None),
                    Media.season_number.isnot(None),
                    Media.episode_number.isnot(None),
                    CollectionFile.source.in_([CollectionSource.jellyfin, CollectionSource.emby]),
                    CollectionFile.connection_id.isnot(None),
                )
            )
            orphan_rows = orphan_q.all()

            if orphan_rows:
                await _update_job(current_step="Recovering orphaned episodes")
                recovered = 0
                seen: set[int] = set()
                for orphan_media, coll_file, conn in orphan_rows:
                    if orphan_media.id in seen:
                        continue
                    seen.add(orphan_media.id)
                    try:
                        # user_id is required here - Jellyfin's admin-only Items/{id}
                        # endpoint (no Users/ prefix) throws server-side for a
                        # non-admin token (see #179).
                        item_data = await jellyfin.get_item(conn.url, conn.token, coll_file.source_id, user_id=conn.server_user_id)
                        if not item_data:
                            continue
                        series_id = item_data.get("SeriesId")
                        if not series_id:
                            continue
                        series_data = await jellyfin.get_item(conn.url, conn.token, series_id, user_id=conn.server_user_id)
                        if not series_data:
                            continue
                        series_tmdb_raw = series_data.get("ProviderIds", {}).get("Tmdb")
                        if not series_tmdb_raw:
                            continue
                        series_tmdb_id = int(series_tmdb_raw)
                        show = await _find_or_create_show(db, series_tmdb_id, api_key)
                        orphan_media.show_id = show.id
                        orphan_media = await enrich_media_safely(db, orphan_media, api_key=api_key, series_tmdb_id=series_tmdb_id)
                        recovered += 1
                    except Exception as e:
                        print(f"Heal: failed to recover orphan '{orphan_media.title}' (id={orphan_media.id}): {e}")
                if recovered:
                    await db.commit()
                print(f"Heal: recovered {recovered}/{len(seen)} orphaned episode(s) for user {user_id}")

            await _update_job(status=SyncStatus.completed, stats={"healed": True})
            asyncio.create_task(pre_cache_all_collected_bg())

        except SyncCancelled:
            print(f"Heal job {job_id} cancelled for user {user_id}")
            await _update_job(status=SyncStatus.cancelled)

        except Exception as e:
            print(f"Heal failed for user {user_id}: {e}")
            import traceback
            traceback.print_exc()
            await _update_job(status=SyncStatus.failed, error_message=str(e)[:900])


@router.post("/abort")
async def abort_sync(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Aborts any pending or running sync jobs for the current user."""
    await db.execute(
        update(SyncJob)
        .where(SyncJob.user_id == current_user.id)
        .where(SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]))
        .values(status=SyncStatus.cancelled, error_message="Cancelled by user", updated_at=func.now())
    )
    await db.commit()
    return {"status": "ok", "message": "All active sync jobs have been cancelled"}


@router.post("/{job_id}/cancel")
async def cancel_sync_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cancel a single pending or running sync job owned by the current user.

    The background loop only notices on its next cooperative checkpoint (see
    _raise_if_cancelled), so the job may keep running briefly after this returns.
    """
    result = await db.execute(
        update(SyncJob)
        .where(SyncJob.id == job_id, SyncJob.user_id == current_user.id)
        .where(SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]))
        .values(status=SyncStatus.cancelled, error_message="Cancelled by user", updated_at=func.now())
        .returning(SyncJob.id)
    )
    cancelled_id = result.scalar_one_or_none()
    await db.commit()
    if cancelled_id is None:
        raise HTTPException(status_code=404, detail="No active sync job with that id")
    return {"status": "ok", "job_id": job_id}


async def _stamp_matched_show_warnings(db: AsyncSession, user_id: int, warnings: list[dict]) -> list[dict]:
    """Auto-stamp warnings for shows that have already been TVDB-matched by this user.

    On every sync, series/episode warnings are regenerated fresh without matched state.
    This helper checks each warning title against already-matched Media rows and stamps
    matched:true + tvdb/show info so the panel renders the correct badge without requiring
    the user to re-run the match action.
    """
    from sqlalchemy import func as sa_func

    titles = set()
    for w in warnings:
        t = w.get("title") or w.get("series_name")
        if t:
            titles.add(t.lower())

    if not titles:
        return warnings

    # Find any episode Media row per matched title (show_id set, show has tvdb_id)
    matched_ep_result = await db.execute(
        select(Media, Show)
        .join(Collection, Collection.media_id == Media.id)
        .join(Show, Show.id == Media.show_id)
        .where(
            Collection.user_id == user_id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            Show.tvdb_id.isnot(None),
            sa_func.lower(Media.tmdb_data["show_title"].astext).in_(list(titles)),
        )
        .limit(len(titles) * 5)
    )
    title_to_show: dict[str, Show] = {}
    for media, show in matched_ep_result.all():
        key = (media.tmdb_data or {}).get("show_title", "").lower()
        if key and key not in title_to_show:
            title_to_show[key] = show

    if not title_to_show:
        return warnings

    stamped = []
    for w in warnings:
        raw_title = w.get("title") or w.get("series_name") or ""
        show = title_to_show.get(raw_title.lower())
        if show and not w.get("matched"):
            stamped.append({
                **w,
                "matched": True,
                "matched_tvdb_id": show.tvdb_id,
                "matched_show_id": show.tmdb_id,
                "matched_show_title": show.title,
            })
        else:
            stamped.append(w)
    return stamped


# ── Season override endpoints ─────────────────────────────────────────────────

class SeasonOverrideBody(BaseModel):
    source_show_tmdb_id: int
    source_season_number: int
    # Exactly one of these two must be set - the target is either a TMDB show
    # or a TVDB show (#178).
    target_show_tmdb_id: int | None = None
    target_show_tvdb_id: int | None = None
    target_season_number: int

    @model_validator(mode="after")
    def _exactly_one_target(self) -> "SeasonOverrideBody":
        if bool(self.target_show_tmdb_id) == bool(self.target_show_tvdb_id):
            raise ValueError("Exactly one of target_show_tmdb_id or target_show_tvdb_id must be set")
        return self


@router.get("/season-overrides")
async def list_season_overrides(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    result = await db.execute(
        select(ShowSeasonOverride).where(ShowSeasonOverride.user_id == current_user.id)
    )
    overrides = result.scalars().all()

    # Resolve show titles for all distinct TMDB/TVDB IDs referenced by overrides
    all_tmdb_ids = {o.source_show_tmdb_id for o in overrides} | {o.target_show_tmdb_id for o in overrides if o.target_show_tmdb_id}
    all_tvdb_ids = {o.target_show_tvdb_id for o in overrides if o.target_show_tvdb_id}
    tmdb_title_map: dict[int, str] = {}
    tvdb_title_map: dict[int, str] = {}
    if all_tmdb_ids:
        shows_res = await db.execute(select(Show.tmdb_id, Show.title).where(Show.tmdb_id.in_(list(all_tmdb_ids))))
        for tmdb_id, title in shows_res.all():
            if tmdb_id is not None:
                tmdb_title_map[tmdb_id] = title
    if all_tvdb_ids:
        shows_res = await db.execute(select(Show.tvdb_id, Show.title).where(Show.tvdb_id.in_(list(all_tvdb_ids))))
        for tvdb_id, title in shows_res.all():
            if tvdb_id is not None:
                tvdb_title_map[tvdb_id] = title

    return [
        {
            "id": o.id,
            "source_show_tmdb_id": o.source_show_tmdb_id,
            "source_season_number": o.source_season_number,
            "source_show_title": tmdb_title_map.get(o.source_show_tmdb_id),
            "target_show_tmdb_id": o.target_show_tmdb_id,
            "target_show_tvdb_id": o.target_show_tvdb_id,
            "target_source": "tvdb" if o.target_show_tvdb_id else "tmdb",
            "target_season_number": o.target_season_number,
            "target_show_title": (
                tvdb_title_map.get(o.target_show_tvdb_id) if o.target_show_tvdb_id
                else tmdb_title_map.get(o.target_show_tmdb_id)
            ),
        }
        for o in overrides
    ]


@router.post("/season-overrides")
async def create_season_override(
    body: SeasonOverrideBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    existing = await db.execute(
        select(ShowSeasonOverride).where(
            ShowSeasonOverride.user_id == current_user.id,
            ShowSeasonOverride.source_show_tmdb_id == body.source_show_tmdb_id,
            ShowSeasonOverride.source_season_number == body.source_season_number,
        )
    )
    override = existing.scalar_one_or_none()
    if override:
        # Clear whichever target field isn't set - editing a TMDB-targeted
        # remap into a TVDB one (or vice versa) must not leave a stale id
        # from the previous target behind.
        override.target_show_tmdb_id = body.target_show_tmdb_id
        override.target_show_tvdb_id = body.target_show_tvdb_id
        override.target_season_number = body.target_season_number
    else:
        override = ShowSeasonOverride(
            user_id=current_user.id,
            source_show_tmdb_id=body.source_show_tmdb_id,
            source_season_number=body.source_season_number,
            target_show_tmdb_id=body.target_show_tmdb_id,
            target_show_tvdb_id=body.target_show_tvdb_id,
            target_season_number=body.target_season_number,
        )
        db.add(override)
    await db.commit()
    await db.refresh(override)
    return {
        "id": override.id,
        "source_show_tmdb_id": override.source_show_tmdb_id,
        "source_season_number": override.source_season_number,
        "target_show_tmdb_id": override.target_show_tmdb_id,
        "target_show_tvdb_id": override.target_show_tvdb_id,
        "target_season_number": override.target_season_number,
    }


@router.delete("/season-overrides/{override_id}")
async def delete_season_override(
    override_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(ShowSeasonOverride).where(
            ShowSeasonOverride.id == override_id,
            ShowSeasonOverride.user_id == current_user.id,
        )
    )
    override = result.scalar_one_or_none()
    if not override:
        raise HTTPException(status_code=404, detail="Override not found")
    await db.delete(override)
    await db.commit()
    return {"status": "ok"}


@router.post("/season-overrides/{override_id}/apply")
async def apply_season_override(
    override_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remap existing collection episodes to the target show/season and re-enrich metadata."""
    result = await db.execute(
        select(ShowSeasonOverride).where(
            ShowSeasonOverride.id == override_id,
            ShowSeasonOverride.user_id == current_user.id,
        )
    )
    override = result.scalar_one_or_none()
    if not override:
        raise HTTPException(status_code=404, detail="Override not found")

    tmdb_api_key = await _get_effective_tmdb_key(db, None)
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if settings and settings.tmdb_api_key:
        tmdb_api_key = settings.tmdb_api_key
    if not tmdb_api_key:
        raise HTTPException(status_code=400, detail="TMDB API key required")

    # Find source show by tmdb_id
    source_show_result = await db.execute(
        select(Show).where(Show.tmdb_id == override.source_show_tmdb_id)
    )
    source_show = source_show_result.scalar_one_or_none()
    if not source_show:
        raise HTTPException(status_code=404, detail="Source show not found in local DB")

    # Find all user-collection episodes for (source_show, source_season)
    ep_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id == source_show.id,
            Media.season_number == override.source_season_number,
            Media.media_type == MediaType.episode,
        )
    )
    episodes = ep_result.scalars().all()
    if not episodes:
        return {"status": "ok", "remapped": 0}

    if override.target_show_tvdb_id:
        # ── TVDB target (#178) - some shows have season/episode structures
        # that only line up under TVDB's numbering, not TMDB's, so the remap
        # target needs to be able to point at a TVDB show too. ──────────────
        from core import tvdb as tvdb_client
        from routers.shows import get_user_tvdb_key

        tvdb_api_key = await get_user_tvdb_key(db, current_user.id)
        if not tvdb_api_key:
            raise HTTPException(status_code=400, detail="TVDB API key required")
        tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))

        target_show_result = await db.execute(select(Show).where(Show.tvdb_id == override.target_show_tvdb_id))
        target_show = target_show_result.scalar_one_or_none()
        if not target_show:
            try:
                raw_series = await tvdb_client.get_series(override.target_show_tvdb_id, tvdb_api_key)
            except Exception as e:
                raise HTTPException(status_code=502, detail=f"Could not fetch target show from TVDB: {e}")
            show_fmt = tvdb_client.format_series(raw_series, language=tvdb_lang)
            target_show = Show(
                tvdb_id=override.target_show_tvdb_id,
                tmdb_id=None,
                canonical_source="tvdb",
                title=show_fmt.get("title") or f"TVDB #{override.target_show_tvdb_id}",
                original_title=show_fmt.get("original_title"),
                overview=show_fmt.get("overview"),
                poster_path=show_fmt.get("poster_path"),
                backdrop_path=show_fmt.get("backdrop_path"),
                status=show_fmt.get("status"),
                first_air_date=show_fmt.get("first_air_date"),
                last_air_date=show_fmt.get("last_air_date"),
                tmdb_data={"seasons": show_fmt.get("seasons", []), "genres": show_fmt.get("genres", []), "source": "tvdb"},
            )
            db.add(target_show)
            await db.flush()

        try:
            raw_eps = await tvdb_client.get_series_episodes(
                override.target_show_tvdb_id, override.target_season_number, tvdb_api_key, language=tvdb_lang
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch target season from TVDB: {e}")
        tvdb_ep_map = {e.get("number"): e for e in raw_eps}

        async def remap_episode_tvdb(media: Media, raw_ep: dict | None) -> None:
            media.show_id = target_show.id
            media.season_number = override.target_season_number
            if raw_ep:
                await enrich_episode_from_tvdb(media, tvdb_client.format_episode(raw_ep))

        for media in episodes:
            raw_ep = tvdb_ep_map.get(media.episode_number)
            await apply_media_change_safely(
                db, media, lambda media=media, raw_ep=raw_ep: remap_episode_tvdb(media, raw_ep)
            )

        await db.commit()
        return {"status": "ok", "remapped": len(episodes)}

    # Find or create the target Show
    target_show_result = await db.execute(
        select(Show).where(Show.tmdb_id == override.target_show_tmdb_id)
    )
    target_show = target_show_result.scalar_one_or_none()
    if not target_show:
        try:
            show_data = await tmdb.get_show(override.target_show_tmdb_id, api_key=tmdb_api_key)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch target show from TMDB: {e}")
        seasons_meta = [
            {
                "season_number": s["season_number"],
                "name": s.get("name"),
                "overview": s.get("overview"),
                "poster_path": tmdb.poster_url(s.get("poster_path")),
                "episode_count": s.get("episode_count"),
                "air_date": s.get("air_date"),
            }
            for s in show_data.get("seasons", [])
        ]
        target_show = Show(
            tmdb_id=override.target_show_tmdb_id,
            title=show_data.get("name") or show_data.get("original_name"),
            original_title=show_data.get("original_name"),
            overview=show_data.get("overview"),
            poster_path=tmdb.poster_url(show_data.get("poster_path")),
            backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
            tmdb_rating=show_data.get("vote_average"),
            status=show_data.get("status"),
            tagline=show_data.get("tagline"),
            first_air_date=show_data.get("first_air_date"),
            last_air_date=show_data.get("last_air_date"),
            tmdb_data={**show_data, "seasons": seasons_meta, "genres": [g["name"] if isinstance(g, dict) else g for g in show_data.get("genres", [])]},
        )
        db.add(target_show)
        await db.flush()

    # Fetch TMDB season data for the target season
    try:
        season_data = await tmdb.get_season(override.target_show_tmdb_id, override.target_season_number, api_key=tmdb_api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not fetch target season from TMDB: {e}")

    ep_map = {ep["episode_number"]: ep for ep in season_data.get("episodes", [])}

    def remap_episode(media: Media, ep: dict | None) -> None:
        media.show_id = target_show.id
        media.season_number = override.target_season_number
        if ep:
            media.tmdb_id = ep.get("id") or media.tmdb_id
            media.title = ep.get("name") or media.title
            media.overview = ep.get("overview")
            media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
            media.release_date = ep.get("air_date")
            media.tmdb_rating = ep.get("vote_average")
            media.runtime = ep.get("runtime") or media.runtime  # see #169
            media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

    # Remap and re-enrich episodes
    for media in episodes:
        ep = ep_map.get(media.episode_number)
        await apply_media_change_safely(db, media, lambda media=media, ep=ep: remap_episode(media, ep))

    await db.commit()
    return {"status": "ok", "remapped": len(episodes)}


# ── Unmatched show matching ───────────────────────────────────────────────────

class MatchUnmatchedBody(BaseModel):
    show_title: str
    tmdb_id: int | None = None
    tvdb_id: int | None = None


@router.post("/match-unmatched-show")
async def match_unmatched_show(
    body: MatchUnmatchedBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Link unmatched local episodes (no tmdb_id/show_id) to a TMDB or TVDB show."""
    if not body.tmdb_id and not body.tvdb_id:
        raise HTTPException(status_code=400, detail="Either tmdb_id or tvdb_id is required")

    from sqlalchemy import cast as sa_cast, Text as SAText, func as sa_func

    ep_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.tmdb_id.is_(None),
            Media.show_id.is_(None),
            Media.media_type == MediaType.episode,
            sa_func.lower(Media.tmdb_data["show_title"].astext) == body.show_title.lower(),
        )
        .distinct()
        .order_by(Media.id)
    )
    episodes = ep_result.scalars().all()
    if not episodes:
        # Episodes may already be linked (matched in a previous session before warning stamping
        # existed). Detect that case: find any matched episode for this show_title and stamp
        # warnings so the panel reflects the existing match.
        already_matched_result = await db.execute(
            select(Media)
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == current_user.id,
                Media.show_id.isnot(None),
                Media.media_type == MediaType.episode,
                sa_func.lower(Media.tmdb_data["show_title"].astext) == body.show_title.lower(),
            )
            .options(selectinload(Media.show))
            .limit(1)
        )
        already_matched_ep = already_matched_result.scalar_one_or_none()
        if already_matched_ep and already_matched_ep.show:
            target_show = already_matched_ep.show
            # Stamp warnings for shows that were matched before stamping was introduced
            title_lower = body.show_title.lower()
            def _stamp_known_match(w: dict) -> dict | None:
                if w.get("matched"):
                    return None
                if (
                    (w.get("series_name") or "").lower() == title_lower
                    or (w.get("title") or "").lower() == title_lower
                ):
                    return {
                        **w,
                        "matched": True,
                        "matched_tvdb_id": target_show.tvdb_id,
                        "matched_show_id": target_show.tmdb_id,
                        "matched_show_title": target_show.title,
                    }
                return None

            await _rewrite_job_warnings(db, current_user.id, title_lower, _WARNING_SHOW_TITLE_SQL, _stamp_known_match)
            await db.commit()
            return {
                "status": "ok",
                "matched": 0,
                "skipped": 0,
                "tvdb_id": target_show.tvdb_id,
                "show_id": target_show.tmdb_id,
            }

        # Locate stub episodes via source_id recorded in SyncJob warnings.
        # Scan all warnings (stamped or not) — once all episode warnings are stamped,
        # the unmatched-only filter would find nothing and we'd never reach the TVDB/TMDB path.
        title_lower = body.show_title.lower()
        stub_source_ids = await _warning_source_ids(
            db, current_user.id, title_lower, "coalesce(w->>'series_name', '')",
            lambda w: w.get("series_name") or "", completed_only=True
        )
        if stub_source_ids:
            stub_ep_res = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .where(
                    Collection.user_id == current_user.id,
                    CollectionFile.source_id.in_(stub_source_ids),
                    Media.media_type == MediaType.episode,
                )
                .options(selectinload(Media.show))
                .distinct()
            )
            stub_episodes = stub_ep_res.scalars().all()
            # Use all stub episodes for matching, including any already linked to a stale show.
            episodes = stub_episodes

        if not episodes:
            raise HTTPException(status_code=404, detail="No unmatched episodes found for this show title")

    from collections import defaultdict
    seasons_map: dict[int, list] = defaultdict(list)
    for ep in episodes:
        if ep.season_number is not None:
            seasons_map[ep.season_number].append(ep)

    matched = 0
    skipped = 0
    sem = asyncio.Semaphore(10)

    from core.episode_order import _merge_episode_media

    async def _apply_episode(media: Media, mutate) -> None:
        """Apply one episode match. If another stub already owns this episode's
        id - which happens when the user keeps two library versions of the same
        show (a colour and a B&W cut, say) - fold this stub's files and history
        into that row instead of leaving it stranded as 'unmatched'."""
        loser_id = media.id
        result = await apply_media_change_safely(db, media, mutate)
        if result is not None and result is not media:
            try:
                async with db.begin_nested():
                    await db.refresh(media)
                    await _merge_episode_media(db, result, media, keep_divergent_files=True)
            except Exception:
                logger.exception(
                    "match-unmatched-show: could not fold duplicate stub media %s into %s",
                    loser_id, result.id,
                )

    if body.tvdb_id:
        # ── TVDB path ──────────────────────────────────────────────────────
        from core import tvdb as tvdb_client
        from routers.shows import get_user_tvdb_key

        tvdb_api_key = await get_user_tvdb_key(db, current_user.id)
        if not tvdb_api_key:
            raise HTTPException(status_code=400, detail="TVDB API key required")
        tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))

        # Find or create Show row keyed by tvdb_id
        target_show_result = await db.execute(select(Show).where(Show.tvdb_id == body.tvdb_id))
        target_show = target_show_result.scalar_one_or_none()
        try:
            raw = await tvdb_client.get_series(body.tvdb_id, tvdb_api_key)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch show from TVDB: {e}")
        show_fmt = tvdb_client.format_series(raw, language=tvdb_lang)
        if not target_show:
            target_show = Show(
                tvdb_id=body.tvdb_id,
                tmdb_id=None,
                canonical_source="tvdb",
                title=show_fmt["title"] or body.show_title,
                original_title=show_fmt.get("original_title"),
                overview=show_fmt.get("overview"),
                poster_path=show_fmt.get("poster_path"),
                backdrop_path=show_fmt.get("backdrop_path"),
                status=show_fmt.get("status"),
                first_air_date=show_fmt.get("first_air_date"),
                last_air_date=show_fmt.get("last_air_date"),
                tmdb_data={"seasons": show_fmt.get("seasons", []), "genres": show_fmt.get("genres", []), "source": "tvdb"},
            )
            db.add(target_show)
            await db.flush()
        else:
            target_show.title = show_fmt["title"] or body.show_title or target_show.title
            target_show.original_title = show_fmt.get("original_title") or target_show.original_title
            target_show.overview = show_fmt.get("overview") or target_show.overview
            target_show.poster_path = show_fmt.get("poster_path") or target_show.poster_path
            target_show.backdrop_path = show_fmt.get("backdrop_path") or target_show.backdrop_path
            target_show.status = show_fmt.get("status") or target_show.status
            target_show.first_air_date = show_fmt.get("first_air_date") or target_show.first_air_date
            target_show.last_air_date = show_fmt.get("last_air_date") or target_show.last_air_date
            target_show.tmdb_data = {"seasons": show_fmt.get("seasons", []), "genres": show_fmt.get("genres", []), "source": "tvdb"}

        async def _fetch_season_tvdb(season_number: int) -> dict | None:
            async with sem:
                try:
                    raw_eps = await tvdb_client.get_series_episodes(body.tvdb_id, season_number, tvdb_api_key, language=tvdb_lang)
                except Exception:
                    return None
                return {e.get("number"): e for e in raw_eps}

        def apply_tvdb_episode(media: Media, ep: dict | None) -> None:
            media.show_id = target_show.id
            if ep:
                tvdb_ep_id = ep.get("id")
                # TVDB episode id lives in its own column (migration tvdb1st);
                # tmdb_id stays NULL for an episode TMDB doesn't have.
                if tvdb_ep_id:
                    media.tvdb_id = int(tvdb_ep_id)
                # TVDB sometimes has an episode with no name at all (see #173) -
                # media.title is NOT NULL, so a brand-new row needs a fallback.
                # Episode 0 is a real episode number, not "missing", hence the
                # explicit None checks rather than truthiness.
                ep_number = ep.get("number")
                if ep_number is None:
                    ep_number = media.episode_number
                fallback_title = f"Episode {ep_number}" if ep_number is not None else "Untitled Episode"
                media.title = ep.get("name") or media.title or fallback_title
                media.overview = ep.get("overview")
                if ep.get("image"):
                    media.poster_path = tvdb_client._image_url(ep["image"])
                media.release_date = ep.get("aired")
                # See enrich_media's matching comment (#169) - top-level runtime,
                # not just tmdb_data.runtime, is what Now Playing needs.
                media.runtime = ep.get("runtime") or media.runtime
                media.tmdb_data = {**(media.tmdb_data or {}), "runtime": ep.get("runtime"), "tvdb_episode_id": tvdb_ep_id, "source": "tvdb"}

        season_numbers = list(seasons_map.keys())
        # Fetches run concurrently (bounded by sem); mutations are applied sequentially
        # afterward since a single AsyncSession can't safely flush from concurrent tasks.
        ep_maps = await asyncio.gather(*[_fetch_season_tvdb(sn) for sn in season_numbers])
        for season_number, ep_map in zip(season_numbers, ep_maps):
            season_episodes = seasons_map[season_number]
            if ep_map is None:
                for media in season_episodes:
                    await apply_media_change_safely(db, media, lambda media=media: apply_tvdb_episode(media, None))
                skipped += len(season_episodes)
                continue
            for media in season_episodes:
                ep = ep_map.get(media.episode_number)
                await _apply_episode(media, lambda media=media, ep=ep: apply_tvdb_episode(media, ep))
                if ep:
                    matched += 1
                else:
                    skipped += 1

    else:
        # ── TMDB path (original behaviour) ────────────────────────────────
        settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
        settings = settings_result.scalar_one_or_none()
        tmdb_api_key = await _get_effective_tmdb_key(db, settings)
        if not tmdb_api_key:
            raise HTTPException(status_code=400, detail="TMDB API key required")

        try:
            show_data = await tmdb.get_show(body.tmdb_id, api_key=tmdb_api_key)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch show from TMDB: {e}")
        seasons_meta = [
            {
                "season_number": s["season_number"],
                "name": s.get("name"),
                "overview": s.get("overview"),
                "poster_path": tmdb.poster_url(s.get("poster_path")),
                "episode_count": s.get("episode_count"),
                "air_date": s.get("air_date"),
            }
            for s in show_data.get("seasons", [])
        ]

        # Prefer an existing show that shares the TVDB cross-reference from TMDB external_ids.
        # This consolidates TMDB matches with auto-matched TVDB shows so both versions of
        # the same Plex show (e.g. color + B&W) end up on the same show page.
        tmdb_tvdb_id = (show_data.get("external_ids") or {}).get("tvdb_id")
        target_show = None
        if tmdb_tvdb_id:
            tvdb_cross_result = await db.execute(select(Show).where(Show.tvdb_id == tmdb_tvdb_id))
            target_show = tvdb_cross_result.scalar_one_or_none()

        if target_show is not None:
            # Found a TVDB-matched show to consolidate with.
            # Clear tmdb_id from any stale TMDB-only show that previously claimed this TMDB ID,
            # then re-home its episodes to target_show so they aren't orphaned.
            if target_show.tmdb_id != body.tmdb_id:
                displaced_result = await db.execute(select(Show).where(Show.tmdb_id == body.tmdb_id))
                displaced_show = displaced_result.scalar_one_or_none()
                if displaced_show and displaced_show.id != target_show.id:
                    await db.execute(
                        update(Media).where(Media.show_id == displaced_show.id).values(show_id=target_show.id)
                    )
                    # Release the unique tmdb_id on the displaced row *in the database*
                    # before target_show claims it. Both writes otherwise stay pending
                    # until the first episode flush, which emits them in primary-key
                    # order - and when target_show.id sorts first it hits
                    # shows_tmdb_id_key while the displaced row still holds the value.
                    await db.execute(
                        update(Show).where(Show.id == displaced_show.id).values(tmdb_id=None)
                    )
                    displaced_show.tmdb_id = None
            target_show.tmdb_id = body.tmdb_id
            await db.flush()
        else:
            tmdb_show_result = await db.execute(select(Show).where(Show.tmdb_id == body.tmdb_id))
            target_show = tmdb_show_result.scalar_one_or_none()

        if not target_show:
            # No show holds tmdb_tvdb_id (the cross-reference lookup above came
            # back empty), so it is safe to claim it on the new row.
            target_show = Show(
                tmdb_id=body.tmdb_id,
                tvdb_id=coerce_id(tmdb_tvdb_id),
                title=show_data.get("name") or show_data.get("original_name"),
                original_title=show_data.get("original_name"),
                overview=show_data.get("overview"),
                poster_path=tmdb.poster_url(show_data.get("poster_path")),
                backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
                tmdb_rating=show_data.get("vote_average"),
                status=show_data.get("status"),
                tagline=show_data.get("tagline"),
                first_air_date=show_data.get("first_air_date"),
                last_air_date=show_data.get("last_air_date"),
                tmdb_data={**show_data, "seasons": seasons_meta, "genres": [g["name"] if isinstance(g, dict) else g for g in show_data.get("genres", [])]},
            )
            db.add(target_show)
            await db.flush()
        else:
            # Refresh metadata in case it has stale data from a previous wrong match.
            target_show.title = show_data.get("name") or show_data.get("original_name") or target_show.title
            target_show.original_title = show_data.get("original_name") or target_show.original_title
            target_show.overview = show_data.get("overview") or target_show.overview
            target_show.poster_path = tmdb.poster_url(show_data.get("poster_path")) or target_show.poster_path
            target_show.backdrop_path = tmdb.poster_url(show_data.get("backdrop_path"), size="w1280") or target_show.backdrop_path
            target_show.tmdb_rating = show_data.get("vote_average") or target_show.tmdb_rating
            target_show.status = show_data.get("status") or target_show.status
            target_show.tagline = show_data.get("tagline") or target_show.tagline
            target_show.first_air_date = show_data.get("first_air_date") or target_show.first_air_date
            target_show.last_air_date = show_data.get("last_air_date") or target_show.last_air_date
            target_show.tmdb_data = {**show_data, "seasons": seasons_meta}
            await link_show_ids(db, target_show, tvdb_id=tmdb_tvdb_id)

        async def _fetch_season(season_number: int) -> dict | None:
            async with sem:
                try:
                    season_data = await tmdb.get_season(body.tmdb_id, season_number, api_key=tmdb_api_key)
                except Exception:
                    return None
                return {ep["episode_number"]: ep for ep in season_data.get("episodes", [])}

        def apply_tmdb_episode(media: Media, ep: dict | None) -> None:
            media.show_id = target_show.id
            if ep:
                media.tmdb_id = ep.get("id") or media.tmdb_id
                media.title = ep.get("name") or media.title
                media.overview = ep.get("overview")
                media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
                media.release_date = ep.get("air_date")
                media.tmdb_rating = ep.get("vote_average")
                media.runtime = ep.get("runtime") or media.runtime  # see #169
                media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

        season_numbers = list(seasons_map.keys())
        # Fetches run concurrently (bounded by sem); mutations are applied sequentially
        # afterward since a single AsyncSession can't safely flush from concurrent tasks.
        ep_maps = await asyncio.gather(*[_fetch_season(sn) for sn in season_numbers])
        for season_number, ep_map in zip(season_numbers, ep_maps):
            season_episodes = seasons_map[season_number]
            if ep_map is None:
                skipped += len(season_episodes)
                continue
            for media in season_episodes:
                ep = ep_map.get(media.episode_number)
                await _apply_episode(media, lambda media=media, ep=ep: apply_tmdb_episode(media, ep))
                if ep:
                    matched += 1
                else:
                    skipped += 1

    # Stamp the matched state into all relevant SyncJob warnings so the panel
    # reflects the match immediately without a re-sync.
    title_lower = body.show_title.lower()
    def _stamp_match(w: dict) -> dict | None:
        if (
            (w.get("series_name") or "").lower() == title_lower
            or (w.get("title") or "").lower() == title_lower
        ):
            return {
                **w,
                "matched": True,
                "matched_tvdb_id": body.tvdb_id,
                "matched_show_id": target_show.tmdb_id if target_show else None,
                "matched_show_title": target_show.title if target_show else None,
            }
        return None

    await _rewrite_job_warnings(db, current_user.id, title_lower, _WARNING_SHOW_TITLE_SQL, _stamp_match)
    await db.commit()

    return {
        "status": "ok",
        "matched": matched,
        "skipped": skipped,
        "tvdb_id": body.tvdb_id,
        "show_id": target_show.tmdb_id if target_show else None,
    }


_WARNINGS_ELEMENTS_SQL = (
    "jsonb_array_elements(CASE WHEN jsonb_typeof(sync_jobs.warnings) = 'array' "
    "THEN sync_jobs.warnings ELSE '[]'::jsonb END)"
)
# SQL twins of the title tests the warning-rewrite callers apply in Python.
_WARNING_SHOW_TITLE_SQL = "(lower(coalesce(w->>'series_name', '')) = :t OR lower(coalesce(w->>'title', '')) = :t)"
_WARNING_MOVIE_TITLE_SQL = "(w->>'media_type' = 'movie' AND lower(coalesce(w->>'title', '')) = :t)"


def _is_postgres(db: AsyncSession) -> bool:
    return db.get_bind().dialect.name == "postgresql"


async def _job_ids_with_warning(db: AsyncSession, user_id: int, title_lower: str, match_sql: str, completed_only: bool = True) -> list[int]:
    """Ids of the user's sync jobs that may hold a warning matching match_sql.

    Postgres narrows this with a query over the JSONB; other dialects (the unit
    tests run on SQLite) return every job and leave the filtering to the caller.
    """
    status_sql = "AND status = 'completed' " if completed_only else ""
    if _is_postgres(db):
        res = await db.execute(
            text(
                f"SELECT id FROM sync_jobs WHERE user_id = :uid {status_sql}AND EXISTS "
                f"(SELECT 1 FROM {_WARNINGS_ELEMENTS_SQL} AS w WHERE {match_sql})"
            ),
            {"uid": user_id, "t": title_lower},
        )
        return list(res.scalars().all())
    query = select(SyncJob.id).where(SyncJob.user_id == user_id)
    if completed_only:
        query = query.where(SyncJob.status == SyncStatus.completed)
    return list((await db.execute(query)).scalars().all())


async def _rewrite_job_warnings(db: AsyncSession, user_id: int, title_lower: str, match_sql: str, rewrite) -> None:
    """Apply rewrite(warning) -> new warning | None across a user's completed sync jobs.

    Every sync run keeps its own job row with thousands of repeated warnings, so
    loading them all as ORM objects exhausted the container's memory (#489).
    Only the jobs that hold a candidate warning are touched, one at a time.
    """
    for job_id in await _job_ids_with_warning(db, user_id, title_lower, match_sql):
        warnings = (await db.execute(select(SyncJob.warnings).where(SyncJob.id == job_id))).scalar_one_or_none()
        new_warnings = []
        changed = False
        for w in warnings or []:
            replaced = rewrite(w)
            if replaced is not None:
                new_warnings.append(replaced)
                changed = True
            else:
                new_warnings.append(w)
        if changed:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(warnings=new_warnings))


async def _warning_source_ids(db: AsyncSession, user_id: int, title_lower: str, title_expr: str, title_of, completed_only: bool) -> list[str]:
    """source_ids of a user's sync warnings whose title equals title_lower.

    title_expr (SQL) and title_of (Python) must compute the same title; the
    Postgres path deduplicates in the database, the fallback walks one job at a time.
    """
    if _is_postgres(db):
        status_filter = "status = 'completed' AND " if completed_only else ""
        res = await db.execute(
            text(
                f"SELECT DISTINCT w->>'source_id' FROM sync_jobs, {_WARNINGS_ELEMENTS_SQL} AS w "
                f"WHERE user_id = :uid AND {status_filter}lower({title_expr}) = :t "
                f"AND coalesce(w->>'source_id', '') <> ''"
            ),
            {"uid": user_id, "t": title_lower},
        )
        return [str(r[0]) for r in res.all()]
    found: dict[str, None] = {}
    for job_id in await _job_ids_with_warning(db, user_id, title_lower, "", completed_only):
        warnings = (await db.execute(select(SyncJob.warnings).where(SyncJob.id == job_id))).scalar_one_or_none()
        for w in warnings or []:
            if w.get("source_id") and title_of(w).lower() == title_lower:
                found[str(w["source_id"])] = None
    return list(found)


async def _series_name_by_source_id(db: AsyncSession, user_id: int) -> dict[str, str]:
    """source_id -> series_name over all of a user's sync warnings that carry both."""
    if _is_postgres(db):
        res = await db.execute(
            text(
                f"SELECT DISTINCT w->>'source_id', w->>'series_name' FROM sync_jobs, {_WARNINGS_ELEMENTS_SQL} AS w "
                "WHERE user_id = :uid AND coalesce(w->>'source_id', '') <> '' AND coalesce(w->>'series_name', '') <> ''"
            ),
            {"uid": user_id},
        )
        return {sid: sn for sid, sn in res.all()}
    mapping: dict[str, str] = {}
    for job_id in await _job_ids_with_warning(db, user_id, "", "", completed_only=False):
        warnings = (await db.execute(select(SyncJob.warnings).where(SyncJob.id == job_id))).scalar_one_or_none()
        for w in warnings or []:
            if w.get("source_id") and w.get("series_name"):
                mapping[str(w["source_id"])] = w["series_name"]
    return mapping


@router.post("/heal-stub-show-titles")
async def heal_stub_show_titles(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Backfill tmdb_data['show_title'] for stub episodes that have it NULL,
    using series_name from SyncJob warnings matched via CollectionFile source_id."""
    # Aggregated in the database where possible: every sync run keeps its own job
    # row with thousands of repeated warnings, and decoding all of them into
    # Python used to exhaust the container's memory (#489).
    source_to_title = await _series_name_by_source_id(db, current_user.id)

    if not source_to_title:
        return {"status": "ok", "healed": 0}

    # Find stub episodes with NULL tmdb_data via those source_ids, in chunks so
    # the IN list stays under the driver's bind-parameter limit.
    healed = 0
    source_ids = list(source_to_title.keys())
    for i in range(0, len(source_ids), 5000):
        ep_res = await db.execute(
            select(Media, CollectionFile.source_id)
            .join(Collection, Collection.media_id == Media.id)
            .join(CollectionFile, CollectionFile.collection_id == Collection.id)
            .where(
                Collection.user_id == current_user.id,
                Media.media_type == MediaType.episode,
                Media.tmdb_data.is_(None),
                CollectionFile.source_id.in_(source_ids[i:i + 5000]),
            )
            .distinct()
        )
        for media, source_id in ep_res.all():
            title = source_to_title.get(source_id)
            if title:
                media.tmdb_data = {"show_title": title}
                healed += 1

    await db.commit()
    return {"status": "ok", "healed": healed}


@router.post("/heal-push-echo-duplicates")
async def heal_push_echo_duplicates(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Removes duplicate WatchEvents created by a Jellyfin/Emby mark-watched
    push echoing straight back as a UserDataSaved webhook, before the fix in
    #247/#251 - every pushed item got a brand new WatchEvent stamped at push
    time, on top of whatever real watch record it already had (that's the
    only reason it was being pushed in the first place).

    Only removes a provisional watch event when both hold:
    - it's NOT the earliest recorded watch for that item (so the item was
      already known-watched before this one was created - never true for a
      genuinely new watch, which this must not touch), and
    - it landed inside a burst of BURST_MIN_SIZE+ other provisional
      completions within BURST_GAP of each other for this user - the push's
      bulk-timing signature, not an isolated real completion, and not a
      legitimate bulk "mark season watched" from the media server's own UI
      (which only ever produces genuinely-first watch events, excluded by
      the first condition above regardless of burst size).
    """
    BURST_GAP = timedelta(minutes=2)
    BURST_MIN_SIZE = 5

    rows = (await db.execute(
        select(WatchEvent.id, WatchEvent.media_id, WatchEvent.watched_at)
        .where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.provisional == True,
            WatchEvent.completed == True,
            WatchEvent.watched_at.isnot(None),
        )
        .order_by(WatchEvent.watched_at)
    )).all()

    if not rows:
        return {"status": "ok", "healed": 0}

    media_ids = {r.media_id for r in rows}
    earliest_res = await db.execute(
        select(WatchEvent.media_id, func.min(WatchEvent.id))
        .where(WatchEvent.user_id == current_user.id, WatchEvent.media_id.in_(media_ids))
        .group_by(WatchEvent.media_id)
    )
    earliest_id_by_media: dict[int, int] = dict(earliest_res.all())

    to_delete: list[int] = []
    burst: list = []

    def _flush_burst():
        if len(burst) >= BURST_MIN_SIZE:
            for row in burst:
                if row.id != earliest_id_by_media.get(row.media_id):
                    to_delete.append(row.id)

    prev_at = None
    for row in rows:
        if prev_at is not None and (row.watched_at - prev_at) > BURST_GAP:
            _flush_burst()
            burst = []
        burst.append(row)
        prev_at = row.watched_at
    _flush_burst()

    if not to_delete:
        return {"status": "ok", "healed": 0}

    await db.execute(delete(WatchEvent).where(WatchEvent.id.in_(to_delete)))
    await db.commit()
    return {"status": "ok", "healed": len(to_delete)}


class HealDuplicateHistoryBody(BaseModel):
    window_minutes: int


@router.post("/heal-duplicate-history")
async def heal_duplicate_history(
    body: HealDuplicateHistoryBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually collapse this user's WatchEvent rows that are within
    window_minutes of another watch of the same movie/episode, regardless of
    which source produced either one - e.g. the same play recorded once by a
    Plex webhook and again hours later by a daily Trakt import (#390). Unlike
    the live prevention check (Settings > duplicate_watch_window_minutes),
    this is a one-off retroactive sweep the user runs on demand with their
    own window, for history that already has duplicates in it.

    Adjacent watches within the window chain into one cluster (A-B close and
    B-C close merges all three, even if A-C alone would exceed the window) -
    within a cluster, keeps the row most likely to be the real one: completed
    over provisional, then earliest.
    """
    if body.window_minutes < 1:
        raise HTTPException(status_code=422, detail="window_minutes must be at least 1")

    result = await db.execute(
        select(WatchEvent)
        .where(WatchEvent.user_id == current_user.id)
        .order_by(WatchEvent.media_id, WatchEvent.id)
    )
    events = result.scalars().all()

    def _effective_time(event: WatchEvent) -> datetime:
        return event.watched_at or event.created_at

    def _rank(event: WatchEvent) -> tuple[int, datetime]:
        if event.completed and not event.provisional:
            tier = 0
        elif event.completed:
            tier = 1
        else:
            tier = 2
        return (tier, _effective_time(event))

    # Group by what was watched, not by Media row: the same episode can exist
    # as two rows (a webhook and a Trakt import resolving it differently,
    # #527), and those plays are duplicates of each other too.
    positions = await db.execute(
        select(Media.id, Media.show_id, Media.season_number, Media.episode_number).where(
            Media.id.in_({e.media_id for e in events}),
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            Media.season_number.isnot(None),
            Media.episode_number.isnot(None),
        )
    )
    identity: dict[int, tuple] = {
        media_id: ("episode", show_id, season, episode) for media_id, show_id, season, episode in positions.all()
    }
    by_media: dict[tuple, list[WatchEvent]] = {}
    for event in events:
        by_media.setdefault(identity.get(event.media_id, ("media", event.media_id)), []).append(event)

    tolerance = timedelta(minutes=body.window_minutes).total_seconds()
    to_delete: list[int] = []
    for media_events in by_media.values():
        media_events.sort(key=_effective_time)
        cluster: list[WatchEvent] = []
        for event in media_events:
            if cluster and (_effective_time(event) - _effective_time(cluster[-1])).total_seconds() > tolerance:
                if len(cluster) > 1:
                    keeper = min(cluster, key=_rank)
                    to_delete.extend(e.id for e in cluster if e is not keeper)
                cluster = []
            cluster.append(event)
        if len(cluster) > 1:
            keeper = min(cluster, key=_rank)
            to_delete.extend(e.id for e in cluster if e is not keeper)

    if not to_delete:
        return {"status": "ok", "healed": 0}

    await db.execute(delete(WatchEvent).where(WatchEvent.id.in_(to_delete)))
    await db.commit()
    return {"status": "ok", "healed": len(to_delete)}


@router.post("/heal-stuck-unwatched")
async def heal_stuck_unwatched(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Removes WatchEvent rows stuck as completed=False from the #253 sync bug -
    Jellyfin/Emby can report PlayCount > 0 while Played is still False (a
    partial watch that never crossed their own played threshold), and before
    the fix that row blocked every later sync from ever recording the real
    completion once it happened - "Next Up" in particular kept resurfacing an
    episode the user had actually already finished.

    Deletes the stale row rather than assuming it's now complete - that lets
    the next sync (now fixed) re-record the item's real current state,
    whether that's now finished or still genuinely in progress.

    Scoped to items actually collected from Jellyfin/Emby: completed=False
    can also come from a deliberate manual "log a partial watch" entry (see
    the manual-add endpoint in routers/history.py), which this must leave
    alone entirely.
    """
    ids_res = await db.execute(
        select(WatchEvent.id)
        .join(Media, Media.id == WatchEvent.media_id)
        .join(Collection, Collection.media_id == Media.id)
        .join(CollectionFile, CollectionFile.collection_id == Collection.id)
        .where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.completed == False,
            Collection.user_id == current_user.id,
            CollectionFile.source.in_([CollectionSource.jellyfin, CollectionSource.emby]),
        )
        .distinct()
    )
    ids = [row[0] for row in ids_res.all()]
    if not ids:
        return {"status": "ok", "healed": 0}

    await db.execute(delete(WatchEvent).where(WatchEvent.id.in_(ids)))
    await db.commit()
    return {"status": "ok", "healed": len(ids)}


class UnmatchShowBody(BaseModel):
    show_title: str


@router.post("/unmatch-show")
async def unmatch_show(
    body: UnmatchShowBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Unlink stub episodes from their manually-matched Show row so they can be re-matched."""
    from sqlalchemy import func as sa_func

    ep_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            sa_func.lower(Media.tmdb_data["show_title"].astext) == body.show_title.lower(),
        )
        .distinct()
    )
    episodes = ep_result.scalars().all()
    if not episodes:
        # Fallback: find via source_ids from SyncJob warnings (tmdb_data may be NULL)
        title_lower_u = body.show_title.lower()
        fallback_source_ids = await _warning_source_ids(
            db, current_user.id, title_lower_u, "coalesce(nullif(w->>'series_name', ''), w->>'title', '')",
            lambda w: w.get("series_name") or w.get("title") or "", completed_only=False
        )
        if fallback_source_ids:
            fb_res = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .where(
                    Collection.user_id == current_user.id,
                    Media.media_type == MediaType.episode,
                    CollectionFile.source_id.in_(fallback_source_ids),
                )
                .distinct()
            )
            episodes = fb_res.scalars().all()
    if not episodes:
        raise HTTPException(status_code=404, detail="No matched stub episodes found for this show title")

    show_ids_to_check: set[int] = set()
    for ep in episodes:
        if ep.show_id:
            show_ids_to_check.add(ep.show_id)
        ep.show_id = None
        ep.tmdb_id = None
        ep.overview = None
        ep.poster_path = None
        ep.release_date = None
        ep.tmdb_rating = None

    await db.commit()

    # Remove Show rows that are now orphaned (no remaining linked media).
    # TMDB-only shows (no tvdb_id) are deleted so a future match creates a fresh row
    # instead of reusing a show row that may have stale/wrong metadata.
    # TVDB-tagged shows are kept — they carry a canonical TVDB ID used elsewhere.
    for show_id in show_ids_to_check:
        remaining = await db.execute(
            select(func.count()).select_from(Media).where(Media.show_id == show_id)
        )
        if remaining.scalar_one() == 0:
            show_q = await db.execute(
                select(Show).where(Show.id == show_id, Show.tvdb_id.is_(None))
            )
            orphaned = show_q.scalar_one_or_none()
            if orphaned:
                await db.delete(orphaned)

    # Clear matched stamps from SyncJob warnings
    title_lower = body.show_title.lower()
    def _clear_show_match(w: dict) -> dict | None:
        if w.get("matched") and (
            (w.get("series_name") or "").lower() == title_lower
            or (w.get("title") or "").lower() == title_lower
        ):
            return {k: v for k, v in w.items() if not k.startswith("matched")}
        return None

    await _rewrite_job_warnings(db, current_user.id, title_lower, _WARNING_SHOW_TITLE_SQL, _clear_show_match)
    await db.commit()

    return {"status": "ok", "unmatched": len(episodes)}


# ── Unmatched movie matching ──────────────────────────────────────────────────

class MatchUnmatchedMovieBody(BaseModel):
    movie_title: str
    tmdb_id: int


@router.post("/match-unmatched-movie")
async def match_unmatched_movie(
    body: MatchUnmatchedMovieBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Link unmatched local movies (no tmdb_id) to a TMDB movie."""
    from sqlalchemy import func as sa_func

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    tmdb_api_key = await _get_effective_tmdb_key(db, settings)
    if not tmdb_api_key:
        raise HTTPException(status_code=400, detail="TMDB API key required")

    movie_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.tmdb_id.is_(None),
            Media.media_type == MediaType.movie,
            sa_func.lower(Media.title) == body.movie_title.lower(),
        )
        .distinct()
    )
    movies = movie_result.scalars().all()
    if not movies:
        raise HTTPException(status_code=404, detail="No unmatched movies found for this title")

    # Fetch TMDB metadata once to get the canonical title
    try:
        movie_data = await tmdb.get_movie(body.tmdb_id, api_key=tmdb_api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not fetch movie from TMDB: {e}")

    matched_title = movie_data.get("title") or body.movie_title
    for media in movies:
        # Multiple unmatched stubs can share this title; if an earlier one in
        # this loop already claimed body.tmdb_id, this one stays unmatched
        # rather than colliding with it.
        result = await apply_media_change_safely(
            db, media, lambda media=media: setattr(media, "tmdb_id", body.tmdb_id)
        )
        if result.id == media.id:
            await enrich_media(media, api_key=tmdb_api_key)

    # Stamp the matched state into all relevant SyncJob warnings
    title_lower = body.movie_title.lower()
    def _stamp_movie_match(w: dict) -> dict | None:
        if (
            w.get("media_type") == "movie"
            and not w.get("matched")
            and (w.get("title") or "").lower() == title_lower
        ):
            return {
                **w,
                "matched": True,
                "matched_tmdb_id": body.tmdb_id,
                "matched_movie_title": matched_title,
            }
        return None

    await _rewrite_job_warnings(db, current_user.id, title_lower, _WARNING_MOVIE_TITLE_SQL, _stamp_movie_match)

    await db.commit()
    return {"status": "ok", "matched": len(movies), "tmdb_id": body.tmdb_id}


class UnmatchMovieBody(BaseModel):
    movie_title: str


@router.post("/unmatch-movie")
async def unmatch_movie(
    body: UnmatchMovieBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Clear TMDB link from locally-matched movies so they can be re-matched."""
    from sqlalchemy import func as sa_func

    movie_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.movie,
            Media.tmdb_id.isnot(None),
            sa_func.lower(Media.title) == body.movie_title.lower(),
        )
        .distinct()
    )
    movies = movie_result.scalars().all()
    if not movies:
        raise HTTPException(status_code=404, detail="No matched movies found for this title")

    for media in movies:
        media.tmdb_id = None
        media.overview = None
        media.poster_path = None
        media.backdrop_path = None
        media.release_date = None
        media.tmdb_rating = None
        media.tmdb_data = None

    # Clear matched stamps from SyncJob warnings
    title_lower = body.movie_title.lower()
    def _clear_movie_match(w: dict) -> dict | None:
        if (
            w.get("matched")
            and w.get("media_type") == "movie"
            and (w.get("title") or "").lower() == title_lower
        ):
            return {k: v for k, v in w.items() if not k.startswith("matched")}
        return None

    await _rewrite_job_warnings(db, current_user.id, title_lower, _WARNING_MOVIE_TITLE_SQL, _clear_movie_match)

    await db.commit()
    return {"status": "ok", "unmatched": len(movies)}


@router.get("/matched-shows")
async def list_matched_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Return all matched shows (TMDB or TVDB) for the current user.

    Used by the settings panel to overlay matched state onto SyncJob warnings that
    were stamped before the auto-stamping logic existed, without requiring a resync.

    Two sources are combined:
    1. Media rows with show_id → matched Show, keyed by tmdb_data["show_title"].
    2. SyncJob warnings with matched:true (covers shows where show_title is absent from
       tmdb_data, e.g. episodes that weren't created as stubs or had tmdb_data overwritten).
    """
    from sqlalchemy import func as sa_func

    # Fetch all shows in the system to build a db_id -> Show mapping
    # This allows us to map any database show.id to its tmdb_id dynamically,
    # correcting any legacy/already-stamped warning entries where matched_show_id was show.id.
    shows_res = await db.execute(select(Show.id, Show.tmdb_id, Show.tvdb_id, Show.title))
    show_id_map = {
        row.id: {
            "tmdb_id": row.tmdb_id,
            "tvdb_id": row.tvdb_id,
            "title": row.title,
        }
        for row in shows_res.all()
    }

    seen: dict[str, dict] = {}

    # Source 1: episodes linked to matched shows (TMDB or TVDB), keyed by show_title in tmdb_data
    result = await db.execute(
        select(
            Media.tmdb_data["show_title"].astext.label("show_title"),
            Show.tmdb_id.label("show_id"),
            Show.tvdb_id,
            Show.title.label("show_title_matched"),
        )
        .join(Collection, Collection.media_id == Media.id)
        .join(Show, Show.id == Media.show_id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            (Show.tvdb_id.isnot(None) | Show.tmdb_id.isnot(None)),
            Media.tmdb_data["show_title"].astext.isnot(None),
        )
        .distinct()
    )
    for row in result.all():
        key = (row.show_title or "").lower()
        if key and key not in seen:
            seen[key] = {
                "show_title": row.show_title,
                "show_id": row.show_id,
                "tvdb_id": row.tvdb_id,
                "show_title_matched": row.show_title_matched,
            }

    # Source 2: SyncJob warnings stamped with matched:true (fallback for missing show_title)
    jobs_res = await db.execute(
        select(SyncJob.warnings).where(
            SyncJob.user_id == current_user.id,
            SyncJob.status == SyncStatus.completed,
            SyncJob.warnings.isnot(None),
        ).order_by(SyncJob.created_at.desc()).limit(10)
    )
    for (warnings,) in jobs_res.all():
        if not warnings:
            continue
        for w in warnings:
            if not w.get("matched"):
                continue
            title = w.get("series_name") or w.get("title")
            if not title:
                continue
            key = title.lower()
            if key not in seen:
                legacy_show_id = w.get("matched_show_id")
                matched_tvdb_id = w.get("matched_tvdb_id")
                matched_show_id = legacy_show_id

                if legacy_show_id in show_id_map:
                    show_info = show_id_map[legacy_show_id]
                    # Only map if titles match (case-insensitive) or tmdb_id matches, preventing collisions
                    db_title = show_info["title"].lower()
                    matched_title = (w.get("matched_show_title") or "").lower()
                    if db_title == key or db_title == matched_title or show_info["tmdb_id"] == legacy_show_id:
                        matched_show_id = show_info["tmdb_id"]
                        if show_info["tvdb_id"]:
                            matched_tvdb_id = show_info["tvdb_id"]

                seen[key] = {
                    "show_title": title,
                    "show_id": matched_show_id,
                    "tvdb_id": matched_tvdb_id,
                    "show_title_matched": w.get("matched_show_title"),
                }

    return list(seen.values())
