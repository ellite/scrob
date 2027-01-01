"""Simkl integration router.

Endpoints:
  POST   /simkl/auth/pin/start   – Start the device auth flow (AUTH V2, through Scrob's own Simkl app)
  POST   /simkl/auth/pin/poll    – Poll for token completion
  DELETE /simkl/auth/disconnect  – Clear stored token
  POST   /simkl/sync             – Trigger a Simkl import (watched history + ratings + lists)
  POST   /simkl/push             – Push Scrob history/ratings to Simkl
"""

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import simkl as simkl_client
from core.episode_order import to_simkl_positions
from core.enrichment import enrich_media, is_unmapped_tvdb_episode, create_media_safely
from core.identity import coerce_id
from core.native_watchlist import sync_service_watchlist, watchlist_lock
from core.watchlist_reconcile import media_key
from core.rewatch import record_rewatch_progress
from core.timeutil import utcnow
from core.watch_dedup import (
    get_dedup_window_minutes,
    load_existing_watch_times,
    is_duplicate_watch_time,
)
from db import get_db, engine
from dependencies import get_current_user
from models.base import CollectionSource, MediaType
from models.events import WatchEvent
from models.media import Media
from models.ratings import Rating, RatingChanges
from models.show import Show
from models.sync import SyncJob, SyncStatus
from models.users import User, UserSettings
from models.global_settings import GlobalSettings

logger = logging.getLogger(__name__)

router = APIRouter()

TMDB_CONCURRENCY = 10
SIMKL_PUSH_BATCH_SIZE = 50


def _require_simkl_config(settings: UserSettings) -> None:
    if not settings.simkl_client_id:
        raise HTTPException(
            status_code=503,
            detail="Simkl is not connected. Connect it in Settings → Sync → Simkl.",
        )


# ── PIN Authentication ────────────────────────────────────────────────────────

@router.post("/auth/pin/start")
async def simkl_pin_start(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Start the device sign-in. Returns user_code + url."""
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()
    if not settings:
        settings = UserSettings(user_id=current_user.id)
        db.add(settings)

    # Always sign in through Scrob's own AUTH V2 app, so there is no app to
    # register. Whatever Client ID was saved before (an AUTH V1 one) is replaced,
    # which is how reconnecting moves a V1 user onto V2 (#455).
    client_id = simkl_client.SCROB_CLIENT_ID
    try:
        v2 = await simkl_client.start_device_auth_v2(client_id)
    except simkl_client.SimklNotV2Client:
        logger.error("Simkl rejected Scrob's own client_id as not enabled for AUTH V2")
        raise HTTPException(status_code=502, detail="Simkl rejected Scrob's app registration. Please report this.")
    except httpx.HTTPStatusError as exc:
        logger.warning("Simkl device auth start rejected: HTTP %s", exc.response.status_code)
        raise HTTPException(
            status_code=502,
            detail=f"Simkl rejected the request (HTTP {exc.response.status_code}). Try again in a moment.",
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Simkl device auth start failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not reach Simkl. Try again in a moment.")
    if not isinstance(v2, dict) or not v2.get("device_code") or not v2.get("user_code"):
        raise HTTPException(status_code=502, detail="Simkl did not return a device code. Try again in a moment.")

    settings.simkl_client_id = client_id
    settings.simkl_device_code = f"v2:{v2['device_code']}"
    await db.commit()
    return {
        "user_code": v2["user_code"],
        "url": v2.get("verification_uri_complete") or v2.get("verification_uri") or "https://simkl.com/pin",
        "expires_in": v2.get("expires_in", 900),
        "interval": v2.get("interval", 5),
    }


@router.post("/auth/pin/poll")
async def simkl_pin_poll(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Check if the user has authorised via PIN. Call repeatedly per the interval."""
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()

    if not settings or not settings.simkl_device_code:
        raise HTTPException(status_code=400, detail="No pending PIN authorization. Call /auth/pin/start first.")

    _require_simkl_config(settings)

    if settings.simkl_device_code.startswith("v2:"):
        try:
            tokens = await simkl_client.poll_device_token_v2(
                settings.simkl_client_id, settings.simkl_device_code[len("v2:"):]
            )
        except Exception as exc:
            settings.simkl_device_code = None
            await db.commit()
            raise HTTPException(status_code=400, detail=f"Authorization failed: {exc}")
        if tokens is None:
            return {"status": "pending"}
        if "media:write" not in str(tokens.get("scope") or ""):
            # Simkl silently downgrades to read-only; the push/scrobble features would
            # then fail on the first write, so say so now instead.
            logger.warning("Simkl granted scope %r without media:write", tokens.get("scope"))
        settings.simkl_access_token = tokens["access_token"]
        settings.simkl_refresh_token = tokens.get("refresh_token")
        settings.simkl_token_expires_at = simkl_client.token_expires_at(tokens)
        settings.simkl_device_code = None
        await db.commit()
        return {"status": "connected"}

    try:
        access_token = await simkl_client.poll_pin_token(
            settings.simkl_client_id,
            settings.simkl_device_code,
        )
    except Exception as exc:
        settings.simkl_device_code = None
        await db.commit()
        raise HTTPException(status_code=400, detail=f"Authorization failed: {exc}")

    if access_token is None:
        return {"status": "pending"}

    settings.simkl_access_token = access_token
    settings.simkl_refresh_token = None
    settings.simkl_token_expires_at = None
    settings.simkl_device_code = None
    await db.commit()

    return {"status": "connected"}


@router.delete("/auth/disconnect")
async def simkl_disconnect(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Clear stored Simkl token."""
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()

    if settings:
        if settings.simkl_refresh_token and settings.simkl_client_id:
            await simkl_client.revoke_token_v2(settings.simkl_client_id, settings.simkl_refresh_token)
        settings.simkl_access_token = None
        settings.simkl_refresh_token = None
        settings.simkl_token_expires_at = None
        settings.simkl_device_code = None
        await db.commit()

    return {"status": "disconnected"}


# ── AUTH V2 token refresh ─────────────────────────────────────────────────────

# Refreshing replaces the access token on the grant, so two refreshers racing on
# one user would cut each other off - serialise them per user.
_refresh_locks: dict[int, asyncio.Lock] = {}


async def ensure_simkl_token_fresh(db: AsyncSession, settings: UserSettings) -> bool:
    """Refresh a V2 access token that is expired or close to it. No-op (True)
    for a V1 connection or a token that is comfortably valid. Returns False when
    a refresh was needed but failed - the caller carries on with what it has."""
    if not simkl_client.needs_refresh(settings):
        return True
    lock = _refresh_locks.setdefault(settings.user_id, asyncio.Lock())
    async with lock:
        # Someone else may have refreshed while we waited.
        await db.refresh(settings)
        if not simkl_client.needs_refresh(settings):
            return True
        try:
            tokens = await simkl_client.refresh_access_token_v2(settings.simkl_client_id, settings.simkl_refresh_token)
        except simkl_client.SimklAuthError as exc:
            logger.warning("Simkl token refresh rejected for user %s: %s", settings.user_id, exc)
            return False
        except Exception as exc:
            logger.warning("Simkl token refresh failed for user %s: %s", settings.user_id, exc)
            return False
        settings.simkl_access_token = tokens["access_token"]
        if tokens.get("refresh_token"):
            settings.simkl_refresh_token = tokens["refresh_token"]
        settings.simkl_token_expires_at = simkl_client.token_expires_at(tokens)
        await db.commit()
        logger.info("Refreshed Simkl access token for user %s", settings.user_id)
        return True


async def refresh_expiring_simkl_tokens() -> int:
    """Refresh every V2 connection whose access token is expiring. Run at
    startup and periodically, which keeps every other Simkl call site (webhook
    scrobbles, push fan-out, scheduled syncs) on a fresh token without each
    one having to refresh for itself. Returns how many were refreshed."""
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    refreshed = 0
    async with maker() as db:
        rows = (
            await db.execute(select(UserSettings).where(UserSettings.simkl_refresh_token.isnot(None)))
        ).scalars().all()
        for settings in rows:
            if simkl_client.needs_refresh(settings) and await ensure_simkl_token_fresh(db, settings):
                refreshed += 1
    return refreshed


# ── Sync helpers (shared with run_simkl_sync) ─────────────────────────────────

async def _get_or_create_show(db: AsyncSession, tmdb_id: int, title: str, api_key: str | None) -> Show | None:
    result = await db.execute(select(Show).where(Show.tmdb_id == tmdb_id))
    show = result.scalars().first()
    if show:
        return show
    from core import tmdb
    try:
        d = await tmdb.get_show(tmdb_id, api_key=api_key)
        show = Show(
            tmdb_id=tmdb_id,
            title=d.get("name") or title,
            original_title=d.get("original_name"),
            overview=d.get("overview"),
            poster_path=tmdb.poster_url(d.get("poster_path")),
            backdrop_path=tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
            tmdb_rating=d.get("vote_average"),
            status=d.get("status"),
            tagline=d.get("tagline"),
            first_air_date=d.get("first_air_date"),
            last_air_date=d.get("last_air_date"),
            tmdb_data={
                "genres": [g["name"] for g in d.get("genres", [])],
                "external_ids": d.get("external_ids", {}),
                "original_language": d.get("original_language"),
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "poster_path": tmdb.poster_url(s.get("poster_path")),
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    }
                    for s in d.get("seasons", [])
                ],
            },
        )
        db.add(show)
        await db.flush()
        return show
    except Exception as exc:
        logger.warning("Could not fetch show tmdb=%s: %s", tmdb_id, exc)
        return None


async def _get_or_create_movie_media(db: AsyncSession, tmdb_id: int, title: str, api_key: str | None) -> Media | None:
    result = await db.execute(
        select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.movie)
    )
    media = result.scalars().first()
    if media:
        return media
    media, _created = await create_media_safely(db, tmdb_id, MediaType.movie, title=title)
    await enrich_media(media, api_key=api_key)
    return media


async def _get_or_create_series_media(db: AsyncSession, tmdb_id: int, title: str, api_key: str | None) -> Media | None:
    result = await db.execute(
        select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.series)
    )
    media = result.scalars().first()
    if media:
        return media
    media, _created = await create_media_safely(db, tmdb_id, MediaType.series, title=title)
    await enrich_media(media, api_key=api_key)
    return media


async def _get_or_create_episode_media(
    db: AsyncSession,
    show_id: int,
    show_tmdb_id: int,
    season_number: int,
    episode_number: int,
    api_key: str | None,
) -> Media | None:
    result = await db.execute(
        select(Media).where(
            Media.show_id == show_id,
            Media.season_number == season_number,
            Media.episode_number == episode_number,
            Media.media_type == MediaType.episode,
        )
    )
    media = result.scalars().first()
    if media:
        return media
    from core import tmdb
    try:
        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)
        async with semaphore:
            season_data = await tmdb.get_season(show_tmdb_id, season_number, api_key=api_key)
        ep_map = {ep["episode_number"]: ep for ep in season_data.get("episodes", [])}
        ep = ep_map.get(episode_number)
        if not ep:
            # TMDB has no such episode (provider numbering mismatch) — don't fabricate
            # a placeholder row for it; see routers/trakt.py's twin of this function.
            logger.warning(
                "Simkl episode s%se%s not found on TMDB for show tmdb=%s — skipping",
                season_number, episode_number, show_tmdb_id,
            )
            return None
        media, _created = await create_media_safely(
            db,
            ep["id"],
            MediaType.episode,
            title=ep["name"],
            overview=ep.get("overview"),
            poster_path=tmdb.poster_url(ep.get("still_path"), size="w500"),
            release_date=ep.get("air_date"),
            tmdb_rating=ep.get("vote_average"),
            runtime=ep.get("runtime"),  # see #169
            show_id=show_id,
            season_number=season_number,
            episode_number=episode_number,
            tmdb_data={"runtime": ep.get("runtime"), "cast": []},
        )
        return media
    except Exception as exc:
        logger.warning("Could not fetch episode s%se%s for show tmdb=%s: %s", season_number, episode_number, show_tmdb_id, exc)
        return None


def _parse_watched_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        from dateutil import parser as dt_parser
        dt = dt_parser.isoparse(raw)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _simkl_rating_value(item: dict) -> float | None:
    """Extract a Simkl sync/ratings entry's user-set rating, or None if this
    item isn't actually rated.

    Regression guard for issue #112: /sync/ratings returns the same per-item
    shape as /sync/all-items (status, last_watched_at, etc.) for every item
    the user has, rated or not - the rating itself lives under "user_rating"
    (most entries have it as None), not the generic "rating" key that
    Simkl's single-item rate/unrate endpoints use elsewhere in this API.
    Reading the wrong key meant every entry looked unrated and nothing ever
    imported, silently.
    """
    val = item.get("user_rating")
    return float(val) if val else None


# ── Background sync job ───────────────────────────────────────────────────────

async def run_simkl_sync(user_id: int, job_id: int) -> None:
    from routers.sync import SyncCancelled, _raise_if_cancelled, _short_error
    print(f"Starting Simkl sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.running, processed_items=0, total_items=0, current_step="Pulling from Simkl"
                )
            )
            await db.commit()

            result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = result.scalar_one_or_none()

            if not settings or not settings.simkl_access_token:
                err = "Simkl is not connected"
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            await ensure_simkl_token_fresh(db, settings)
            client_id    = settings.simkl_client_id
            access_token = settings.simkl_access_token

            _gs_result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
            _gs = _gs_result.scalar_one_or_none()
            api_key = settings.tmdb_api_key or (_gs.tmdb_api_key if _gs else None)

            stats: dict[str, int] = {"movies": 0, "episodes": 0, "ratings": 0, "lists": 0, "list_items": 0, "skipped": 0, "errors": 0}
            _new_watched: set[int] = set()
            _new_ratings: RatingChanges = {}

            print("  Fetching all items from Simkl…")
            all_items = await simkl_client.get_all_items(client_id, access_token)
            raw_movies = all_items.get("movies", []) or []
            raw_shows = [*(all_items.get("shows") or []), *(all_items.get("anime") or [])]

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(raw_movies) + len(raw_shows)))
            await db.commit()

            # ── Pre-load existing watch events ────────────────────────────────
            existing_times = await load_existing_watch_times(db, user_id)
            window_minutes = await get_dedup_window_minutes(db, user_id)

            def _is_duplicate_play(media_id: int, watched_at: datetime | None) -> bool:
                if watched_at is None:
                    return bool(existing_times.get(media_id))
                return is_duplicate_watch_time(existing_times, media_id, watched_at, window_minutes)

            # ── Movies ────────────────────────────────────────────────────────
            if settings.simkl_sync_watched:
                print(f"  Processing {len(raw_movies)} movies from Simkl…")
                for item in raw_movies:
                    if item.get("status") != "completed":
                        continue
                    movie_data = item.get("movie", {})
                    tmdb_id = movie_data.get("ids", {}).get("tmdb")
                    if not tmdb_id:
                        stats["skipped"] += 1
                        continue
                    tmdb_id = int(tmdb_id)
                    try:
                        async with db.begin_nested():
                            media = await _get_or_create_movie_media(db, tmdb_id, movie_data.get("title", ""), api_key)
                            if not media:
                                stats["errors"] += 1
                                continue
                            watched_at = _parse_watched_at(item.get("last_watched_at") or item.get("watched_at"))
                            if not _is_duplicate_play(media.id, watched_at):
                                db.add(WatchEvent(
                                    user_id=user_id,
                                    source="simkl",
                                    media_id=media.id,
                                    # A dateless Simkl play stays dateless (the
                                    # column is nullable, same as the Trakt
                                    # import) — stamping "now" floods history
                                    # with "watched today" on first sync (#127).
                                    watched_at=watched_at,
                                    completed=True,
                                    play_count=1,
                                ))
                                existing_times.setdefault(media.id, []).append(watched_at or utcnow())
                                _new_watched.add(media.id)
                                stats["movies"] += 1
                            else:
                                stats["skipped"] += 1
                    except Exception as exc:
                        logger.warning("Error processing Simkl movie tmdb=%s: %s", tmdb_id, exc)
                        stats["errors"] += 1
                await db.commit()
                await _raise_if_cancelled(db, job_id)

            # ── Shows / Episodes ──────────────────────────────────────────────
            if settings.simkl_sync_watched:
                print(f"  Processing {len(raw_shows)} shows from Simkl…")
                for show_entry in raw_shows:
                    show_data = show_entry.get("show") or show_entry.get("anime") or {}
                    show_tmdb_id = show_data.get("ids", {}).get("tmdb")
                    if not show_tmdb_id:
                        stats["skipped"] += 1
                        continue
                    show_tmdb_id = int(show_tmdb_id)

                    seasons = show_entry.get("seasons") or []
                    if not seasons:
                        # No per-episode data available for this show
                        stats["skipped"] += 1
                        continue

                    try:
                        async with db.begin_nested():
                            show = await _get_or_create_show(db, show_tmdb_id, show_data.get("title", ""), api_key)
                            if not show:
                                stats["errors"] += 1
                                continue
                            await db.flush()

                        for season_entry in seasons:
                            season_num = season_entry.get("number")
                            if season_num is None or season_num == 0:
                                continue
                            for ep_entry in season_entry.get("episodes", []):
                                ep_num = ep_entry.get("number")
                                if ep_num is None:
                                    continue
                                try:
                                    async with db.begin_nested():
                                        media = await _get_or_create_episode_media(
                                            db, show.id, show_tmdb_id, season_num, ep_num, api_key
                                        )
                                        if not media:
                                            stats["errors"] += 1
                                            continue
                                        watched_at = _parse_watched_at(ep_entry.get("watched_at") or ep_entry.get("last_watched_at"))
                                        if not _is_duplicate_play(media.id, watched_at):
                                            event = WatchEvent(
                                                user_id=user_id,
                                                source="simkl",
                                                media_id=media.id,
                                                # See the movie branch above (#127).
                                                watched_at=watched_at,
                                                completed=True,
                                                play_count=1,
                                            )
                                            db.add(event)
                                            await db.flush()
                                            await record_rewatch_progress(db, user_id, media.id, event.id)
                                            existing_times.setdefault(media.id, []).append(watched_at or utcnow())
                                            _new_watched.add(media.id)
                                            stats["episodes"] += 1
                                        else:
                                            stats["skipped"] += 1
                                except Exception as exc:
                                    logger.warning("Error processing Simkl episode s%se%s show tmdb=%s: %s", season_num, ep_num, show_tmdb_id, exc)
                                    stats["errors"] += 1
                    except Exception as exc:
                        logger.warning("Error processing Simkl show tmdb=%s: %s", show_tmdb_id, exc)
                        stats["errors"] += 1

                await db.commit()
                await _raise_if_cancelled(db, job_id)

            # ── Ratings ───────────────────────────────────────────────────────
            if settings.simkl_sync_ratings:
                print("  Fetching ratings from Simkl…")
                try:
                    ratings_data = await simkl_client.get_ratings(client_id, access_token)
                except Exception as exc:
                    logger.warning("Failed to fetch Simkl ratings: %s", exc)
                    ratings_data = {}

                rat_res = await db.execute(
                    select(Rating.media_id).where(
                        Rating.user_id == user_id,
                        Rating.season_number.is_(None),
                        Rating.episode_order.is_(None),
                    )
                )
                existing_rated: set[int] = {row[0] for row in rat_res}

                for item in ratings_data.get("movies", []):
                    movie_data = item.get("movie", {})
                    tmdb_id = movie_data.get("ids", {}).get("tmdb")
                    rating_val = _simkl_rating_value(item)
                    if not tmdb_id or not rating_val:
                        continue
                    tmdb_id = int(tmdb_id)
                    try:
                        async with db.begin_nested():
                            media = await _get_or_create_movie_media(db, tmdb_id, movie_data.get("title", ""), api_key)
                            if not media:
                                continue
                            if media.id not in existing_rated:
                                db.add(Rating(user_id=user_id, media_id=media.id, rating=float(rating_val)))
                                existing_rated.add(media.id)
                                _new_ratings[(media.id, None)] = float(rating_val)
                                stats["ratings"] += 1
                    except Exception as exc:
                        logger.warning("Error processing Simkl movie rating tmdb=%s: %s", tmdb_id, exc)
                        stats["errors"] += 1

                for item in ratings_data.get("shows", []):
                    show_data = item.get("show", {})
                    tmdb_id = show_data.get("ids", {}).get("tmdb")
                    rating_val = _simkl_rating_value(item)
                    if not tmdb_id or not rating_val:
                        continue
                    tmdb_id = int(tmdb_id)
                    try:
                        async with db.begin_nested():
                            media = await _get_or_create_series_media(db, tmdb_id, show_data.get("title", ""), api_key)
                            if media.id not in existing_rated:
                                db.add(Rating(user_id=user_id, media_id=media.id, rating=float(rating_val)))
                                existing_rated.add(media.id)
                                _new_ratings[(media.id, None)] = float(rating_val)
                                stats["ratings"] += 1
                    except Exception as exc:
                        logger.warning("Error processing Simkl show rating tmdb=%s: %s", tmdb_id, exc)
                        stats["errors"] += 1

                await db.commit()
                await _raise_if_cancelled(db, job_id)

            # ── Watchlist / plan-to-watch ─────────────────────────────────────
            if settings.simkl_sync_lists:
                print("  Processing Simkl watchlist (plan to watch)…")
                remote = {}
                for items, key_kind, getter in (
                    (raw_movies, "movie", _get_or_create_movie_media),
                    (raw_shows, "show", _get_or_create_series_media),
                ):
                    for item in items:
                        if item.get("status") != "plantowatch":
                            continue
                        data = item.get(key_kind) or {}
                        tmdb_id = coerce_id((data.get("ids") or {}).get("tmdb"))
                        if not tmdb_id:
                            continue

                        async def _resolve(getter=getter, tmdb_id=tmdb_id, title=data.get("title", "")):
                            return await getter(db, tmdb_id, title, api_key)

                        remote[media_key(key_kind, tmdb_id)] = _resolve

                # Simkl has no watchlist push, so this only ever pulls.
                async with watchlist_lock(user_id):
                    wl_result = await sync_service_watchlist(
                        db, user_id,
                        service="Simkl",
                        remote=remote,
                        baseline=settings.simkl_watchlist_synced_keys,
                        pull_enabled=True,
                        push_enabled=False,
                    )
                    if wl_result.baseline is not None:
                        settings.simkl_watchlist_synced_keys = wl_result.baseline
                    await db.commit()
                stats["list_items"] += wl_result.added
                stats["watchlist_removed"] = wl_result.removed

            # ── Dropped shows (#474) ──────────────────────────────────────────
            if settings.simkl_sync_dropped:
                from routers.trakt import _apply_dropped_shows_import

                # Simkl returns ids.tmdb as a string, and the shared importer
                # filters Show.tmdb_id (an integer column) with these as-is.
                dropped_items = []
                for s in raw_shows:
                    if s.get("status") != "dropped":
                        continue
                    try:
                        tmdb_id = int((s.get("show") or {}).get("ids", {}).get("tmdb"))
                    except (TypeError, ValueError):
                        continue
                    dropped_items.append({"show": {"ids": {"tmdb": tmdb_id}}})
                stats["dropped"] = await _apply_dropped_shows_import(db, user_id, dropped_items)

            print(
                f"Simkl sync job {job_id} completed. "
                f"Movies: {stats['movies']} new. "
                f"Episodes: {stats['episodes']} new. "
                f"Ratings: {stats['ratings']} new. "
                f"Lists: {stats['lists']} new, {stats['list_items']} items. "
                f"Dropped: {stats.get('dropped', 0)} new. "
                f"Skipped: {stats['skipped']}. Errors: {stats['errors']}."
            )
            # A pull only populates scrob's own data — it never automatically pushes
            # to other connections. Users push explicitly per-service (the "Push"
            # buttons), so a bulk pull of thousands of items doesn't unexpectedly
            # blast them out everywhere else at once.
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed,
                    stats=stats,
                    processed_items=stats["movies"] + stats["episodes"] + stats["ratings"],
                )
            )
            await db.commit()

        except SyncCancelled:
            print(f"Simkl sync job {job_id} cancelled")
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.cancelled,
                    stats=stats,
                    processed_items=stats["movies"] + stats["episodes"] + stats["ratings"],
                )
            )
            await db.commit()

        except Exception as exc:
            print(f"Simkl sync job {job_id} failed: {exc}")
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.failed, error_message=_short_error(exc)
                )
            )
            await db.commit()


@router.post("/sync")
async def sync_simkl(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()

    _require_simkl_config(settings)

    if not settings or not settings.simkl_access_token:
        raise HTTPException(status_code=400, detail="Simkl is not connected")

    _tmdb_key = settings.tmdb_api_key if settings else None
    if not _tmdb_key:
        _gs_r = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
        _gs = _gs_r.scalar_one_or_none()
        _tmdb_key = _gs.tmdb_api_key if _gs else None
    if not _tmdb_key:
        raise HTTPException(status_code=400, detail="TMDB API key required for sync")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.simkl, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_simkl_sync, current_user.id, job.id)
    return {"status": "started", "job_id": job.id, "message": "Simkl sync is running in the background"}


# ── Push (Scrob → Simkl) ──────────────────────────────────────────────────────

async def _run_simkl_push(user_id: int, job_id: int) -> None:
    from routers.sync import SyncCancelled, _raise_if_cancelled, _select_in_chunks, _short_error
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.running)
            )
            await db.commit()

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            if not settings or not settings.simkl_access_token or not settings.simkl_client_id:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message="Simkl is not connected"))
                await db.commit()
                return
            await ensure_simkl_token_fresh(db, settings)

            # Dropped shows Simkl is missing. The one-shot push at drop time is
            # best-effort (#329), so reconcile against Simkl's own dropped list.
            dropped_to_push: list[int] = []
            if settings.simkl_push_dropped:
                try:
                    from routers.trakt import _local_dropped_show_tmdb_ids

                    local_dropped = await _local_dropped_show_tmdb_ids(db, settings)
                    if local_dropped:
                        remote_all = await simkl_client.get_all_items(settings.simkl_client_id, settings.simkl_access_token)
                        remote_dropped = {
                            int(tid)
                            for item in (remote_all.get("shows") or [])
                            if item.get("status") == "dropped"
                            and (tid := (item.get("show") or {}).get("ids", {}).get("tmdb"))
                        }
                        dropped_to_push = sorted(local_dropped - remote_dropped)
                except Exception as exc:
                    logger.warning("Simkl push job %s: could not reconcile dropped shows: %s", job_id, exc)

            all_media_ids: set[int] = set()
            watched_ids:   set[int] = set()
            ratings_map:   dict[int, float] = {}

            if settings.simkl_push_watched:
                watched_result = await db.execute(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == user_id, WatchEvent.completed == True,
                    ).distinct()
                )
                watched_ids = {row[0] for row in watched_result.all()}
                all_media_ids |= watched_ids

                from routers.sync import _latest_watched_at
                watched_at_by_media = await _latest_watched_at(db, user_id, list(watched_ids))

            if settings.simkl_push_ratings:
                ratings_result = await db.execute(
                    select(Rating.media_id, Rating.rating).where(
                        Rating.user_id == user_id,
                        Rating.rating.isnot(None),
                        Rating.season_number.is_(None),
                        Rating.episode_order.is_(None),
                    )
                )
                ratings_map = {row[0]: row[1] for row in ratings_result.all()}
                all_media_ids |= set(ratings_map.keys())

            if not all_media_ids and not dropped_to_push:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats={"succeeded": 0, "failed": 0}, processed_items=0, total_items=0))
                await db.commit()
                return

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(all_media_ids) + len(dropped_to_push)))
            await db.commit()

            media_rows = await _select_in_chunks(
                db,
                lambda chunk: select(Media).where(Media.id.in_(chunk)),
                list(all_media_ids),
            )
            media_by_id: dict[int, Media] = {m.id: m for m in media_rows}

            show_ids = {m.show_id for m in media_by_id.values() if m.show_id}
            shows_by_id: dict[int, Show] = {}
            if show_ids:
                show_rows = await _select_in_chunks(
                    db,
                    lambda chunk: select(Show).where(Show.id.in_(chunk)),
                    list(show_ids),
                )
                shows_by_id = {s.id: s for s in show_rows}

            movie_candidates: list[tuple[int, datetime]] = []
            episode_candidates: list[tuple[int, int, int, datetime]] = []

            if settings.simkl_push_watched:
                for mid in watched_ids:
                    media = media_by_id.get(mid)
                    if not media or not media.tmdb_id or is_unmapped_tvdb_episode(media):
                        continue
                    # Simkl has no unknown-date representation, and watched_at=None
                    # means "stamp as now" on its side — skip rather than fabricate.
                    watched_at = watched_at_by_media.get(mid)
                    if watched_at is None:
                        continue
                    if media.media_type == MediaType.movie:
                        movie_candidates.append((media.tmdb_id, watched_at))
                    elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                        show = shows_by_id.get(media.show_id)
                        if show and show.tmdb_id:
                            episode_candidates.append((show.tmdb_id, media.season_number, media.episode_number, watched_at))
                # Push oldest-first so a mid-run failure (e.g. a rate limit) drops
                # the least-recently-watched items rather than an arbitrary slice.
                movie_candidates.sort(key=lambda item: item[1])
                episode_candidates.sort(key=lambda item: item[3])
                # Simkl indexes episodes by TVDB's layout, so send the TVDB
                # coordinates Scrob has mapped (#453). Order is preserved.
                simkl_positions = await to_simkl_positions(
                    db, [(show_id, season, episode) for show_id, season, episode, _ in episode_candidates]
                )
                episode_candidates = [
                    (show_id, season, episode, watched_at)
                    for (show_id, season, episode), (_, _, _, watched_at) in zip(simkl_positions, episode_candidates)
                ]

            movie_rating_candidates: list[tuple[int, float]] = []
            show_rating_candidates: list[tuple[int, float]] = []

            if settings.simkl_push_ratings:
                # Simkl has no "rated but not watched" state: rating an item that isn't
                # already in one of its lists auto-files it as watched (today's date),
                # and removing that watched status removes the rating right along with
                # it. So there's no way to represent "rated, never watched" on Simkl —
                # only push ratings for items scrob also considers watched.
                # Determined independent of settings.simkl_push_watched — a movie/show
                # can have local watch history even when the user chose not to push
                # watched history to Simkl this run.
                rating_media_ids = list(ratings_map.keys())
                media_ids_with_watch_event = set(
                    await _select_in_chunks(
                        db,
                        lambda chunk: select(WatchEvent.media_id).where(
                            WatchEvent.user_id == user_id,
                            WatchEvent.completed == True,  # Simkl would file a started title as watched
                            WatchEvent.media_id.in_(chunk),
                        ).distinct(),
                        rating_media_ids,
                    )
                )

                rated_show_tmdb_ids = {
                    media_by_id[mid].tmdb_id
                    for mid in rating_media_ids
                    if media_by_id.get(mid) and media_by_id[mid].media_type == MediaType.series and media_by_id[mid].tmdb_id
                }
                shows_with_watched_episode: set[int] = set()
                if rated_show_tmdb_ids:
                    shows_with_watched_episode = set(
                        await _select_in_chunks(
                            db,
                            lambda chunk: select(Show.tmdb_id)
                            .join(Media, Media.show_id == Show.id)
                            .join(WatchEvent, WatchEvent.media_id == Media.id)
                            .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Show.tmdb_id.in_(chunk))
                            .distinct(),
                            list(rated_show_tmdb_ids),
                        )
                    )

                for mid, rating in ratings_map.items():
                    media = media_by_id.get(mid)
                    if not media or not media.tmdb_id or is_unmapped_tvdb_episode(media):
                        continue
                    if media.media_type == MediaType.movie:
                        if mid not in media_ids_with_watch_event:
                            continue
                        movie_rating_candidates.append((media.tmdb_id, rating))
                    elif media.media_type == MediaType.series:
                        if media.tmdb_id not in shows_with_watched_episode:
                            continue
                        show_rating_candidates.append((media.tmdb_id, rating))
                    # MediaType.episode ratings have no Simkl equivalent — Simkl only
                    # supports whole-movie/whole-show ratings, not season or episode
                    # ratings — so they're intentionally dropped rather than pushed
                    # as a (wrong) show-level rating.

            # Combine items into multi-item request bodies (Simkl's /sync/history and
            # /ratings endpoints both accept arrays) instead of one HTTP call per item —
            # pushing thousands of items individually blows through Simkl's rate limit
            # (1000 requests/10 min) with no backoff, failing everything past the cliff.
            push_tasks: list[tuple[str, int, "asyncio.Future"]] = []

            history_pending: list[tuple[str, tuple]] = [("movie", item) for item in movie_candidates]
            history_pending.extend(("episode", item) for item in episode_candidates)
            for i in range(0, len(history_pending), SIMKL_PUSH_BATCH_SIZE):
                chunk = history_pending[i:i + SIMKL_PUSH_BATCH_SIZE]
                movies = [item for kind, item in chunk if kind == "movie"]
                episodes = [item for kind, item in chunk if kind == "episode"]
                push_tasks.append((
                    "watched",
                    len(chunk),
                    simkl_client.add_history_batch(settings.simkl_client_id, settings.simkl_access_token, movies, episodes),
                ))

            rating_pending: list[tuple[str, tuple]] = [("movie", item) for item in movie_rating_candidates]
            rating_pending.extend(("show", item) for item in show_rating_candidates)
            for i in range(0, len(rating_pending), SIMKL_PUSH_BATCH_SIZE):
                chunk = rating_pending[i:i + SIMKL_PUSH_BATCH_SIZE]
                movie_ratings = [item for kind, item in chunk if kind == "movie"]
                show_ratings = [item for kind, item in chunk if kind == "show"]
                push_tasks.append((
                    "ratings",
                    len(chunk),
                    simkl_client.set_ratings_batch(settings.simkl_client_id, settings.simkl_access_token, movie_ratings, show_ratings),
                ))

            total = sum(item_count for _, item_count, _ in push_tasks) + len(dropped_to_push)

            if not push_tasks and not dropped_to_push:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats={"succeeded": 0, "failed": 0}, processed_items=0))
                await db.commit()
                return

            print(f"Simkl full push: pushing {total} items in {len(push_tasks)} batch requests…")
            REQUEST_CONCURRENCY = 50
            succeeded = 0
            failed = 0
            for i in range(0, len(push_tasks), REQUEST_CONCURRENCY):
                batch = push_tasks[i:i + REQUEST_CONCURRENCY]
                results = await asyncio.gather(*[task for _, _, task in batch], return_exceptions=True)
                for (category, item_count, _), result in zip(batch, results):
                    if isinstance(result, Exception):
                        failed += item_count
                        logger.warning("Simkl push batch failed (%s, %d items): %s", category, item_count, result)
                    else:
                        # add_history_batch returns how many items Simkl
                        # accepted the request for but couldn't resolve (#453).
                        rejected = min(item_count, result) if isinstance(result, int) else 0
                        failed += rejected
                        succeeded += item_count - rejected
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=succeeded + failed))
                await db.commit()
                await _raise_if_cancelled(db, job_id)

            # Dropped goes last: a history/rating push can move a show back to
            # watching on Simkl's side, and the drop has to be the final word.
            for i in range(0, len(dropped_to_push), SIMKL_PUSH_BATCH_SIZE):
                chunk = dropped_to_push[i:i + SIMKL_PUSH_BATCH_SIZE]
                try:
                    rejected = await simkl_client.add_shows_to_dropped(
                        settings.simkl_client_id, settings.simkl_access_token, chunk
                    )
                    rejected = min(len(chunk), rejected)
                    failed += rejected
                    succeeded += len(chunk) - rejected
                except Exception as exc:
                    failed += len(chunk)
                    logger.warning("Simkl push batch failed (dropped, %d shows): %s", len(chunk), exc)
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=succeeded + failed))
                await db.commit()
                await _raise_if_cancelled(db, job_id)
            print(f"Simkl full push: {succeeded}/{total} succeeded")

            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(
                    status=SyncStatus.completed,
                    stats={"succeeded": succeeded, "failed": failed},
                    processed_items=succeeded + failed,
                )
            )
            await db.commit()

        except SyncCancelled:
            print(f"Simkl push job {job_id} cancelled")
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.cancelled,
                stats={"succeeded": succeeded, "failed": failed},
                processed_items=succeeded + failed,
            ))
            await db.commit()

        except Exception as exc:
            print(f"Simkl push job {job_id} failed: {exc}")
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=_short_error(exc)))
            await db.commit()


@router.post("/push")
async def push_simkl(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()
    _require_simkl_config(settings)
    if not settings or not settings.simkl_access_token:
        raise HTTPException(status_code=400, detail="Simkl is not connected")
    if not settings.simkl_push_watched and not settings.simkl_push_ratings and not settings.simkl_push_dropped:
        raise HTTPException(status_code=400, detail="Enable 'Scrob → Simkl' push flags first")
    job = SyncJob(user_id=current_user.id, source=CollectionSource.simkl, status=SyncStatus.pending, job_type="push")
    db.add(job)
    await db.commit()
    await db.refresh(job)
    background_tasks.add_task(_run_simkl_push, current_user.id, job.id)
    return {"status": "started", "job_id": job.id, "message": "Simkl push is running in the background"}
