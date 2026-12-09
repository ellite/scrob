import asyncio
import httpx
import time
from types import SimpleNamespace
from datetime import datetime, date, timezone
from pydantic import BaseModel
from fastapi import APIRouter, BackgroundTasks, Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select, update, delete, func, case, cast as sa_cast, Text, or_, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from models.events import WatchEvent
from models.collection import Collection, CollectionFile
from models.ratings import Rating
from models.lists import List as UserList, ListItem

from db import get_db, engine
from models.media import Media
from models.collection import Collection, CollectionFile
from models.base import CollectionSource, MediaType
from models.show import Show as ShowModel
from models.sync import SyncJob, SyncStatus
from models.users import User, UserSettings
from models.episode_order import EpisodeOrderMapping, UserShowEpisodeOrder
from models.rewatch import RewatchProgress
from routers.media import format_media, get_user_tmdb_key, check_tmdb_key, enrich_with_state, refresh_technical_data, _extract_show_content_rating, get_where_to_watch, _effective_sonarr, _get_global_settings, require_anon_nav_allowed, MyRatingValue, my_rating_value_sql

from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user_or_api_key, ANON_USER_ID
from core import tmdb
from core import tvdb as tvdb_client
from core.episode_order import (
    ensure_episode_order_mapping,
    refresh_episode_orders_for_show,
    get_default_episode_order,
    series_tmdb_ids_for_media,
    validate_default_episode_order,
    get_episode_order,
    reconcile_divergent_episode_media,
    series_tmdb_ids_with_preference,
    user_series_tmdb_ids,
    validate_episode_order,
    season_rating_order_values,
    ORDER_AIRED,
    normalize_order_key,
    is_aired_order,
    resolve_order_key,
    resolve_display_to_canonical,
    list_available_orders,
    build_order_positions,
    get_position_maps,
    _tvdb_season_type,
)
from core.enrichment import (
    tmdb_season_covers,
    enrich_episode_from_tvdb,
    create_media_safely,
    apply_media_change_safely,
    is_unmapped_tvdb_episode,
    is_ghost_candidate,
    unreferenced_media_ids,
)
from core.identity import find_media, link_show_ids
from core.watch_stats import WatchStats, get_watch_stats
from core.rewatch import (
    capped_season_episode_counts,
    total_aired_episodes,
    get_active_rewatch,
    get_active_rewatches_for_shows,
    get_rewatch_progress_media_ids,
)
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    get_show_translations,
    upsert_media_translation,
    upsert_show_translation,
    apply_media_translations,
    apply_show_translations,
)

router = APIRouter()


async def _last_watched_by_media(db: AsyncSession, user_id: int, media_ids: list[int]) -> dict[int, str]:
    """media_id -> ISO time of the user's most recent dated play (#317)."""
    if not media_ids:
        return {}
    rows = await db.execute(
        select(WatchEvent.media_id, func.max(WatchEvent.watched_at))
        .where(
            WatchEvent.user_id == user_id,
            WatchEvent.completed == True,
            WatchEvent.watched_at.isnot(None),
            WatchEvent.media_id.in_(media_ids),
        )
        .group_by(WatchEvent.media_id)
    )
    return {media_id: at.isoformat() for media_id, at in rows.all()}


async def get_user_tvdb_key(db: AsyncSession, user_id: int) -> str | None:
    """Resolve the effective TVDB key (personal override, else server-wide) and
    register its subscriber PIN with the TVDB client so every downstream request
    for that key sends it on /login (#322/#325)."""
    from core import tvdb
    from models.global_settings import GlobalSettings
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    s = result.scalar_one_or_none()
    if s and s.tvdb_api_key:
        tvdb.set_subscriber_pin(s.tvdb_api_key, s.tvdb_subscriber_pin)
        return s.tvdb_api_key
    gs_result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = gs_result.scalar_one_or_none()
    if gs and gs.tvdb_api_key:
        tvdb.set_subscriber_pin(gs.tvdb_api_key, gs.tvdb_subscriber_pin)
        return gs.tvdb_api_key
    return None


async def _find_local_show_for_tvdb(
    db: AsyncSession, tvdb_id: int, series_tmdb_id: int | None
) -> ShowModel | None:
    """The local Show for a TVDB series, matched by tvdb_id or (when TVDB
    cross-links one) by tmdb_id. series_tmdb_id is often None - a bare
    `ShowModel.tmdb_id == None` compiles to `tmdb_id IS NULL`, not "matches
    nothing", so ORing it in unconditionally would match every other
    TVDB-only show in the library and raise MultipleResultsFound the moment
    there's more than one (500 on a show as unremarkable as thetvdb.com's
    own "Formula 1" page)."""
    conditions = [ShowModel.tvdb_id == tvdb_id]
    if series_tmdb_id is not None:
        conditions.append(ShowModel.tmdb_id == series_tmdb_id)
    result = await db.execute(select(ShowModel).where(or_(*conditions)))
    return result.scalar_one_or_none()


async def _resolve_tvdb_show(
    db: AsyncSession,
    tvdb_id: int,
    show_data: dict,
    series_tmdb_id: int | None,
    tmdb_api_key: str | None,
) -> tuple[ShowModel, int | None]:
    """The local Show behind a TVDB page, created on first visit.

    Returns (show, series_tmdb_id). A TVDB series can cross-link a TMDB id
    whose entry has since been deleted (#585): TMDB answers 404 and the page
    would 500 even though TVDB has everything it needs. In that case the show
    is built from TVDB alone and the dead TMDB id is dropped (None) so callers
    don't keep chasing it."""
    show = await _find_local_show_for_tvdb(db, tvdb_id, series_tmdb_id)
    if show is not None:
        # A TVDB-only local show must not resurrect a dead cross-linked id.
        return show, show.tmdb_id
    if series_tmdb_id:
        from routers.webhooks import _find_or_create_show
        try:
            return await _find_or_create_show(db, series_tmdb_id, tmdb_api_key), series_tmdb_id
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:
                raise
            series_tmdb_id = None
    # Show has no (live) TMDB presence - mirrors the "resolve an unmatched
    # show to TVDB" flow in routers/sync.py.
    show = ShowModel(
        tvdb_id=tvdb_id,
        tmdb_id=None,
        canonical_source="tvdb",
        title=show_data.get("title") or f"TVDB #{tvdb_id}",
        original_title=show_data.get("original_title"),
        overview=show_data.get("overview"),
        poster_path=show_data.get("poster_path"),
        backdrop_path=show_data.get("backdrop_path"),
        status=show_data.get("status"),
        first_air_date=show_data.get("first_air_date"),
        last_air_date=show_data.get("last_air_date"),
        tmdb_data={"seasons": show_data.get("seasons", []), "genres": show_data.get("genres", []), "source": "tvdb"},
    )
    db.add(show)
    await db.flush()
    return show, series_tmdb_id


async def _enrich_tvdb_seasons(
    seasons: list[dict],
    mappings: list[EpisodeOrderMapping],
    *,
    tvdb_api_key: str,
    tvdb_language: str | None,
    series_tmdb_id: int | None,
    tmdb_api_key: str | None,
    metadata_language: str | None,
) -> tuple[list[dict], dict]:
    """Add translated TVDB metadata and TMDB ratings to TVDB seasons."""
    semaphore = asyncio.Semaphore(5)
    tvdb_metadata: dict[int, dict] = {}
    tmdb_show: dict = {}

    async def fetch_tvdb_season(season: dict) -> None:
        season_id = season.get("id")
        season_number = season.get("season_number")
        if season_id is None or season_number is None:
            return
        try:
            async with semaphore:
                raw = await tvdb_client.get_season(season_id, tvdb_api_key)
            tvdb_metadata[season_number] = tvdb_client.format_season(
                raw,
                language=tvdb_language,
            )
        except Exception:
            pass

    async def fetch_tmdb_show() -> None:
        nonlocal tmdb_show
        if series_tmdb_id is None or not tmdb_api_key:
            return
        try:
            tmdb_show = await tmdb.get_show(
                series_tmdb_id,
                tmdb_api_key,
                language=metadata_language,
            )
        except Exception:
            pass

    await asyncio.gather(
        *(fetch_tvdb_season(season) for season in seasons),
        fetch_tmdb_show(),
    )

    tmdb_seasons = {
        season.get("season_number"): season
        for season in (tmdb_show.get("seasons") or [])
        if season.get("season_number") is not None
    }
    mapping_counts: dict[int, dict[int, int]] = {}
    for mapping in mappings:
        if (
            mapping.tvdb_season_number is None
            or mapping.tmdb_season_number is None
        ):
            continue
        counts = mapping_counts.setdefault(mapping.tvdb_season_number, {})
        counts[mapping.tmdb_season_number] = (
            counts.get(mapping.tmdb_season_number, 0) + 1
        )

    enriched = []
    for season in seasons:
        season_number = season.get("season_number")
        tvdb_season = tvdb_metadata.get(season_number, {})
        candidates = mapping_counts.get(season_number, {})
        tmdb_season_number = (
            max(
                candidates,
                key=lambda candidate: (
                    candidates[candidate],
                    candidate == season_number,
                    -abs(candidate - season_number),
                ),
            )
            if candidates
            else season_number
        )
        tmdb_season = tmdb_seasons.get(tmdb_season_number, {})
        enriched.append({
            **season,
            "name": tvdb_season.get("name") or season.get("name"),
            "overview": (
                tvdb_season.get("overview")
                or tmdb_season.get("overview")
                or season.get("overview")
            ),
            "poster_path": (
                tvdb_season.get("poster_path")
                or season.get("poster_path")
            ),
            "air_date": (
                tvdb_season.get("air_date")
                or season.get("air_date")
                or tmdb_season.get("air_date")
            ),
            "tmdb_rating": tmdb_season.get("vote_average"),
        })
    return enriched, tmdb_show


def format_show(show: ShowModel) -> dict:
    return {
        "id": show.id,
        "tmdb_id": show.tmdb_id,
        "tvdb_id": show.tvdb_id,
        "type": "series",
        "title": show.title,
        "original_title": show.original_title,
        "overview": show.overview,
        "poster_path": show.poster_path,
        "backdrop_path": show.backdrop_path,
        "tmdb_rating": show.tmdb_rating,
        "status": show.status,
        "tagline": show.tagline,
        "first_air_date": show.first_air_date,
        "last_air_date": show.last_air_date,
        "genres": [g["name"] if isinstance(g, dict) else g for g in (show.tmdb_data or {}).get("genres", [])],
        "seasons_meta": (show.tmdb_data or {}).get("seasons", []),
        "original_language": (show.tmdb_data or {}).get("original_language"),
        "adult": (show.tmdb_data or {}).get("adult", False),
    }


async def _incomplete_show_ids(db: AsyncSession, user_id: int) -> list[int]:
    """Ids of collected shows missing at least one aired regular episode.

    One grouped query for the collected counts (distinct season/episode, like
    the card's collection_pct). The aired totals come from the cached Show row
    via total_aired_episodes - never a live TMDB call - so a still-airing show
    can disagree with its card for a while (the card asks TMDB live; accepted).
    A directly collected series with zero episode rows is incomplete too.
    Season 0 specials are excluded from both sides.
    """
    episodes = (
        select(Media.show_id.label("show_id"), Media.season_number, Media.episode_number)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == user_id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .group_by(Media.show_id, Media.season_number, Media.episode_number)
        .subquery()
    )
    counts = (
        select(episodes.c.show_id, func.count().label("collected"))
        .group_by(episodes.c.show_id)
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == user_id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )
    rows = (await db.execute(
        select(
            ShowModel.id,
            ShowModel.status,
            ShowModel.tmdb_data["seasons"].label("seasons"),
            ShowModel.tmdb_data["last_episode_to_air"].label("last_episode_to_air"),
            ShowModel.tmdb_data["next_episode_to_air"].label("next_episode_to_air"),
            counts.c.collected,
        )
        .outerjoin(counts, counts.c.show_id == ShowModel.id)
        .where(or_(
            counts.c.show_id.isnot(None),
            ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
        ))
    )).all()
    incomplete: list[int] = []
    for r in rows:
        show = SimpleNamespace(status=r.status, tmdb_data={
            "seasons": r.seasons or [],
            "last_episode_to_air": r.last_episode_to_air,
            "next_episode_to_air": r.next_episode_to_air,
        })
        total = total_aired_episodes(show)
        if total > 0 and (r.collected or 0) < total:
            incomplete.append(r.id)
    return incomplete


@router.get("")
async def list_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
    sort: str = Query(default="title"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    genre: list[str] = Query(default=[]),
    year: list[int] = Query(default=[]),
    status: list[str] = Query(default=[]),
    watched: list[str] = Query(default=[]),
    my_rating: list[MyRatingValue] = Query(default=[]),
    # in_list = in|out: membership of any of the user's lists (#255;
    # season-level list items live on the same series Media row and count too).
    in_list: str | None = Query(None),
    incomplete: bool = Query(False),
):
    offset = (page - 1) * page_size

    # A show is in the user's collection when either the series itself is
    # collected (cloud/watchlist providers) or at least one countable episode
    # is collected (media-server libraries).
    episode_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id.isnot(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .distinct()
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )

    base_query = select(ShowModel).where(
        or_(
            ShowModel.id.in_(select(episode_show_ids)),
            ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
        )
    )
    if in_list in ("in", "out"):
        series_in_list = (
            select(ListItem.id)
            .join(UserList, UserList.id == ListItem.list_id)
            .join(Media, Media.id == ListItem.media_id)
            .where(
                UserList.user_id == current_user.id,
                Media.media_type == MediaType.series,
                Media.tmdb_id == ShowModel.tmdb_id,
            )
            .exists()
        )
        base_query = base_query.where(series_in_list if in_list == "in" else ~series_in_list)
    if genre:
        base_query = base_query.where(or_(*[
            sa_cast(ShowModel.tmdb_data["genres"], Text).contains(f'"{g}"') for g in genre
        ]))
    if year:
        base_query = base_query.where(or_(*[ShowModel.first_air_date.like(f'{y}%') for y in year]))
    if status:
        base_query = base_query.where(ShowModel.status.in_(status))
    if incomplete:
        # Server-side so total_results and pagination stay exact.
        base_query = base_query.where(ShowModel.id.in_(await _incomplete_show_ids(db, current_user.id)))
    watched_states = set(watched)
    if watched_states and watched_states != {"watched", "unwatched"}:
        # "Watched" here means the user has watched at least one episode
        # (started); "unwatched" means zero episodes watched (not started).
        # This is deliberately not "fully watched" — that needs per-show aired
        # counts from TMDB, which enrich_with_state only computes for the
        # current page, not the full filtered/paginated set.
        watched_show_ids = (
            select(Media.show_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed == True,
                Media.media_type == MediaType.episode,
                Media.show_id.isnot(None),
                Media.season_number.isnot(None),
                Media.season_number != 0,
            )
            .distinct()
            .subquery()
        )
        if "watched" in watched_states:
            base_query = base_query.where(ShowModel.id.in_(select(watched_show_ids)))
        else:
            base_query = base_query.where(ShowModel.id.notin_(select(watched_show_ids)))

    # A whole-show rating is stored against a MediaType.series row rather than
    # the Show row. Match by either stable provider id so TVDB-only shows work
    # as well as TMDB-backed shows.
    rated_series = aliased(Media)
    user_rating = (
        select(func.max(Rating.rating))
        .join(rated_series, Rating.media_id == rated_series.id)
        .where(
            rated_series.media_type == MediaType.series,
            Rating.user_id == current_user.id,
            Rating.season_number.is_(None),
            Rating.rating.isnot(None),
            or_(
                and_(ShowModel.tmdb_id.isnot(None), rated_series.tmdb_id == ShowModel.tmdb_id),
                and_(ShowModel.tvdb_id.isnot(None), rated_series.tvdb_id == ShowModel.tvdb_id),
            ),
        )
        .correlate(ShowModel)
        .scalar_subquery()
    )
    if my_rating:
        base_query = base_query.where(my_rating_value_sql(user_rating).in_(my_rating))

    # Count total
    count_query = select(func.count()).select_from(base_query.subquery())
    total_result = await db.execute(count_query)
    total_count = total_result.scalar_one()
    total_pages = (total_count + page_size - 1) // page_size

    # Sort and Paginate
    if sort == "rating":
        q = base_query.order_by(ShowModel.tmdb_rating.desc().nulls_last())
    elif sort == "user_rating":
        q = base_query.order_by(
            user_rating.desc().nulls_last(),
            ShowModel.tmdb_rating.desc().nulls_last(),
            ShowModel.id.desc(),
        )
    elif sort == "release_date":
        q = base_query.order_by(ShowModel.first_air_date.desc().nulls_last())
    elif sort == "created_at":
        added_at_sq = (
            select(Media.show_id.label("show_id"), Collection.added_at.label("added_at"))
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == current_user.id,
                Media.show_id.isnot(None),
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
            )
            .union_all(
                select(ShowModel.id.label("show_id"), Collection.added_at.label("added_at"))
                .select_from(Media)
                .join(Collection, Collection.media_id == Media.id)
                .join(ShowModel, ShowModel.tmdb_id == Media.tmdb_id)
                .where(
                    Collection.user_id == current_user.id,
                    Media.media_type == MediaType.series,
                    Media.tmdb_id.isnot(None),
                )
            )
            .subquery()
        )
        show_added_at_sq = (
            select(added_at_sq.c.show_id, func.max(added_at_sq.c.added_at).label("max_added_at"))
            .group_by(added_at_sq.c.show_id)
            .subquery()
        )
        q = (
            base_query
            .outerjoin(show_added_at_sq, show_added_at_sq.c.show_id == ShowModel.id)
            .order_by(show_added_at_sq.c.max_added_at.desc().nulls_last())
        )
    elif sort == "last_watched":
        last_watched_sq = (
            select(Media.show_id, func.max(WatchEvent.watched_at).label("last_watched_at"))
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id, Media.show_id.isnot(None))
            .group_by(Media.show_id)
            .subquery()
        )
        q = (
            base_query
            .outerjoin(last_watched_sq, last_watched_sq.c.show_id == ShowModel.id)
            .order_by(last_watched_sq.c.last_watched_at.desc().nulls_last())
        )
    else:
        q = base_query.order_by(func.lower(ShowModel.title).asc())

    result = await db.execute(q.limit(page_size).offset(offset))
    results = [format_show(s) for s in result.scalars().all()]
    await enrich_with_state(db, current_user.id, results)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        show_ids = [r["id"] for r in results if r.get("id")]
        translations = await get_show_translations(db, show_ids, lang)
        apply_show_translations(results, translations)
    return {
        "page": page,
        "page_size": page_size,
        "total_results": total_count,
        "total_pages": total_pages,
        "results": results,
    }


@router.get("/years")
async def list_show_years(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Distinct first-air-date years present in the user's show collection, for the year filter."""
    episode_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id.isnot(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .distinct()
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )
    result = await db.execute(
        select(func.substr(ShowModel.first_air_date, 1, 4))
        .where(
            or_(
                ShowModel.id.in_(select(episode_show_ids)),
                ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
            ),
            ShowModel.first_air_date.isnot(None),
            ShowModel.first_air_date != "",
        )
        .distinct()
    )
    years = sorted(
        {int(row[0]) for row in result.all() if row[0] and row[0].isdigit()},
        reverse=True,
    )
    return {"years": years}


class EpisodeOrderRequest(BaseModel):
    # `episode_order` kept as the field name for frontend compatibility; its
    # value is now a full order key ("tmdb:aired", "tvdb:dvd", "tmdb:group:123",
    # or the legacy "tmdb"/"tvdb" which normalise on the way in).
    episode_order: str
    order_label: str | None = None
    force_refresh: bool = False


async def _apply_order_to_show(
    db: AsyncSession,
    user_id: int,
    series_tmdb_id: int,
    order_key: str,
    *,
    order_label: str | None = None,
    tmdb_api_key: str | None = None,
    tvdb_api_key: str | None = None,
    force: bool = False,
    on_progress=None,
) -> tuple[dict | None, int | None]:
    """Put one show on one order for one user: build the positions that order
    needs and point the preference row at it. Shared by the per-show switch,
    the bulk apply and the post-sync hook so all three leave a show in the
    same state. Returns (position summary, tvdb id), both None for aired
    order, which needs neither."""
    if is_aired_order(order_key):
        # Aired order needs no positions, but it is still stored as a row
        # rather than as the absence of one: "deliberately put back on aired
        # order" has to be distinguishable from "never chose", or the
        # post-sync default would re-map the first case behind the user's
        # back (#379 review). Every reader normalises, so an aired row and no
        # row behave identically everywhere else.
        preference = await get_episode_order(db, user_id, series_tmdb_id)
        if preference:
            preference.episode_order = ORDER_AIRED
            preference.order_label = order_label
        else:
            db.add(UserShowEpisodeOrder(
                user_id=user_id,
                series_tmdb_id=series_tmdb_id,
                episode_order=ORDER_AIRED,
                order_label=order_label,
                tvdb_id=None,
            ))
        return None, None

    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    local_show = show_result.scalar_one_or_none()

    summary = await build_order_positions(
        db, series_tmdb_id, order_key,
        show=local_show,
        tmdb_api_key=tmdb_api_key,
        tvdb_api_key=tvdb_api_key,
        force=force,
        on_progress=on_progress,
    )

    # `build_order_positions` may have resolved and set the tvdb id on
    # local_show; pick it up for the preference row.
    tvdb_id = local_show.tvdb_id if local_show else None

    preference = await get_episode_order(db, user_id, series_tmdb_id)
    if preference:
        preference.episode_order = order_key
        preference.order_label = order_label
        preference.tvdb_id = tvdb_id
    else:
        db.add(UserShowEpisodeOrder(
            user_id=user_id,
            series_tmdb_id=series_tmdb_id,
            episode_order=order_key,
            order_label=order_label,
            tvdb_id=tvdb_id,
        ))

    if local_show and order_key.startswith("tvdb:") and tvdb_id:
        # #162: TMDB<->TVDB positions are now known - merge any episode
        # previously tracked under the "wrong" (TVDB-native) numbering
        # into its canonical TMDB-numbered row.
        await reconcile_divergent_episode_media(db, local_show)

    return summary, tvdb_id


async def _run_default_episode_order(
    user_id: int,
    job_id: int,
    series_tmdb_ids: list[int],
    order_key: str,
    tmdb_api_key: str | None,
    tvdb_api_key: str | None,
) -> None:
    """Apply one episode order to many shows. Shows are done one at a time:
    building a show's positions already fans out a TMDB request per episode,
    so this loop is the throttle. One show's failure (no such order for it, a
    dead request) is recorded and skipped rather than failing the whole run."""
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with async_session() as db:
        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
            status=SyncStatus.running,
            total_items=len(series_tmdb_ids),
            processed_items=0,
            current_step=f"Applying {order_key} episode order",
        ))
        await db.commit()

        done = 0
        switched = 0
        failures: list[dict] = []

        for series_tmdb_id in series_tmdb_ids:
            try:
                await _apply_order_to_show(
                    db, user_id, series_tmdb_id, order_key,
                    tmdb_api_key=tmdb_api_key, tvdb_api_key=tvdb_api_key,
                )
                await db.commit()
                switched += 1
            except Exception as exc:
                await db.rollback()
                failures.append({"series_tmdb_id": series_tmdb_id, "error": str(exc)[:200]})

            done += 1
            if done % 5 == 0 or done == len(series_tmdb_ids):
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                    processed_items=done, updated_at=func.now(),
                ))
                await db.commit()

        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
            status=SyncStatus.completed,
            processed_items=done,
            stats={"episode_order": order_key, "switched": switched, "failed": len(failures)},
            warnings=failures or None,
        ))
        await db.commit()


# One attempt per (user, show) per TTL for the post-sync hook below, whatever
# its outcome. A show the default can't be applied to - TVDB has no match for
# it, a request died - would otherwise re-run its whole per-episode resolution
# on the next sync that sees it, for a result that is not going to change
# within minutes. Per-process, like the webhook guards in core/episode_order.
_DEFAULT_ORDER_ATTEMPT_TTL = 24 * 60 * 60
_default_order_attempts: dict[tuple[int, int], float] = {}


def _reset_default_order_attempts() -> None:
    """Test hook - forget recent attempts."""
    _default_order_attempts.clear()


def _claim_default_order_attempt(user_id: int, series_tmdb_id: int) -> bool:
    """True if this (user, show) hasn't been tried within the TTL, claiming it
    for this run."""
    now = time.monotonic()
    for key, deadline in list(_default_order_attempts.items()):
        if deadline <= now:
            _default_order_attempts.pop(key, None)
    key = (user_id, series_tmdb_id)
    if _default_order_attempts.get(key, 0) > now:
        return False
    _default_order_attempts[key] = now + _DEFAULT_ORDER_ATTEMPT_TTL
    return True


async def apply_default_episode_order_to_new_shows(user_id: int, new_media_ids: set[int]) -> None:
    """Fire-and-forget hook for the end of a sync: put the shows this sync just
    added on the user's default order.

    Scoped to what the sync added, and skipping shows that already have a
    preference row (an explicit aired-order choice is stored as a row too), so
    a choice the user made on purpose is never re-mapped behind their back."""
    if not new_media_ids:
        return

    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        async with async_session() as db:
            order_key = await get_default_episode_order(db, user_id)
            if is_aired_order(order_key):
                # Aired order is what a show without a preference row already
                # behaves as - nothing to write.
                return
            tmdb_api_key, tvdb_api_key = await asyncio.gather(
                get_user_tmdb_key(db, user_id), get_user_tvdb_key(db, user_id),
            )
            if not check_tmdb_key(tmdb_api_key):
                return
            if order_key.startswith("tvdb:") and not tvdb_api_key:
                return
            already_chosen = await series_tmdb_ids_with_preference(db, user_id)
            pending = [
                sid for sid in await series_tmdb_ids_for_media(db, new_media_ids)
                if sid not in already_chosen and _claim_default_order_attempt(user_id, sid)
            ]
            if not pending:
                return

        for series_tmdb_id in pending:
            async with async_session() as db:
                try:
                    await _apply_order_to_show(
                        db, user_id, series_tmdb_id, order_key,
                        tmdb_api_key=tmdb_api_key, tvdb_api_key=tvdb_api_key,
                    )
                    await db.commit()
                except Exception as exc:
                    await db.rollback()
                    print(f"Default episode order: show tmdb={series_tmdb_id} skipped ({exc})")
    except Exception as exc:
        print(f"Default episode order for user {user_id} failed: {exc}")


async def _run_episode_order_mapping(
    user_id: int,
    job_id: int,
    series_tmdb_id: int,
    order_key: str,
    order_label: str | None,
    tmdb_api_key: str,
    tvdb_api_key: str | None,
    force_refresh: bool,
) -> None:
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    # Called concurrently (up to 5 in flight) from ensure_episode_order_mapping's
    # per-episode fetch loop — each call gets its own short-lived session/connection
    # so concurrent progress writes never share a single AsyncSession.
    async def report_progress(done: int, total: int) -> None:
        async with async_session() as pdb:
            await pdb.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                processed_items=done, total_items=total, updated_at=func.now(),
            ))
            await pdb.commit()

    async with async_session() as db:
        try:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.running))
            await db.commit()

            summary, tvdb_id = await _apply_order_to_show(
                db, user_id, series_tmdb_id, order_key,
                order_label=order_label,
                tmdb_api_key=tmdb_api_key,
                tvdb_api_key=tvdb_api_key,
                force=force_refresh,
                on_progress=report_progress,
            )

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.completed,
                stats={
                    "episode_order": order_key,
                    "series_tmdb_id": series_tmdb_id,
                    "tvdb_id": tvdb_id,
                    "mapping": summary,
                    "redirect": f"/show/{series_tmdb_id}",
                },
            ))
            await db.commit()
        except Exception as exc:
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.failed, error_message=str(exc)[:900],
            ))
            await db.commit()


class ApplyDefaultEpisodeOrderRequest(BaseModel):
    # Defaults to the user's saved global default; passing it explicitly lets
    # the settings page apply a just-picked order without saving it first.
    order: str | None = None


@router.post("/episode-order/apply-default")
async def apply_default_episode_order(
    body: ApplyDefaultEpisodeOrderRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Force every show the user collected or watched onto one episode order,
    overriding per-show choices. The global default alone only covers shows
    with no choice yet (see apply_default_episode_order_to_new_shows)."""
    try:
        order_key = validate_default_episode_order(
            body.order or await get_default_episode_order(db, current_user.id)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    tmdb_api_key = tvdb_api_key = None
    if not is_aired_order(order_key):
        tmdb_api_key, tvdb_api_key = await asyncio.gather(
            get_user_tmdb_key(db, current_user.id),
            get_user_tvdb_key(db, current_user.id),
        )
        if not check_tmdb_key(tmdb_api_key):
            raise HTTPException(status_code=400, detail="TMDB API key not configured")
        if order_key.startswith("tvdb:") and not tvdb_api_key:
            raise HTTPException(status_code=400, detail="TVDB API key not configured")

    series_tmdb_ids = await user_series_tmdb_ids(db, current_user.id)
    if not series_tmdb_ids:
        return {"status": "noop", "shows": 0, "episode_order": order_key}

    job = SyncJob(
        user_id=current_user.id,
        source=CollectionSource.tmdb,
        job_type="episode_order_bulk",
        status=SyncStatus.pending,
        total_items=len(series_tmdb_ids),
        stats={"episode_order": order_key},
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(
        _run_default_episode_order,
        current_user.id, job.id, series_tmdb_ids, order_key, tmdb_api_key, tvdb_api_key,
    )
    return {"status": "started", "job_id": job.id, "shows": len(series_tmdb_ids), "episode_order": order_key}


@router.get("/episode-order/jobs/{job_id}")
async def get_episode_order_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    result = await db.execute(
        select(SyncJob).where(SyncJob.id == job_id, SyncJob.user_id == current_user.id)
    )
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


async def _tvdb_season_art(
    db: AsyncSession, user_id: int, order_key: str, tvdb_id: int | None,
) -> dict[int, dict]:
    """{display_season_number: {"poster_path", "name", "air_date"}} from
    TheTVDB's own season list for a `tvdb:*` order's season type - TVDB keeps
    separate season entries (with their own artwork) per type, so a DVD or
    absolute-order season has a real poster rather than the show's. Empty
    for non-TVDB orders, no TVDB key, no TVDB id, or a failed fetch; callers
    treat it as an optional overlay."""
    if not order_key.startswith("tvdb:") or not tvdb_id:
        return {}
    tvdb_api_key = await get_user_tvdb_key(db, user_id)
    if not tvdb_api_key:
        return {}
    try:
        raw = await tvdb_client.get_series(int(tvdb_id), tvdb_api_key)
    except Exception:
        return {}
    wanted = _tvdb_season_type(order_key)
    # TVDB fills artwork/names in on the official seasons far more often than
    # on the DVD/absolute/... entries (checked against Reacher: every official
    # season has a poster, only DVD S1 does), so each field falls back to the
    # official season with the same number before the caller falls back to
    # the show poster.
    typed: dict[int, dict] = {}
    official: dict[int, dict] = {}
    for s in raw.get("seasons") or []:
        stype = s.get("type") or {}
        if s.get("number") is None:
            continue
        entry = {
            "poster_path": tvdb_client._image_url(s.get("image")),
            "name": s.get("name"),
            "air_date": s.get("premiereDate"),
        }
        if stype.get("type") == "official":
            official[int(s["number"])] = entry
        matches = str(stype.get("id")) == wanted if wanted.isdigit() else stype.get("type") == wanted
        if matches:
            typed[int(s["number"])] = entry
    art: dict[int, dict] = {}
    for number in set(typed) | set(official):
        t = typed.get(number) or {}
        o = official.get(number) or {}
        art[number] = {k: t.get(k) or o.get(k) for k in ("poster_path", "name", "air_date")}
    return art


def _remap_show_seasons(payload: dict, by_canonical: dict, season_art: dict[int, dict] | None = None) -> None:
    """Rewrite a get_show payload's `seasons` dict and `seasons_meta` list into a
    non-aired ordering, in place. `by_canonical` maps
    (canonical_season, canonical_episode) -> ShowEpisodePosition. Episodes the
    ordering doesn't place are dropped from the season view (rare - a provider
    ordering that omits an episode). `season_art` (see _tvdb_season_art)
    supplies per-display-season poster/name/air_date; without it the show
    poster stands in."""
    from collections import defaultdict
    season_art = season_art or {}

    remapped: dict[int, list] = defaultdict(list)
    for eps in (payload.get("seasons") or {}).values():
        for ep in eps:
            pos = by_canonical.get((ep.get("season_number"), ep.get("episode_number")))
            if not pos:
                continue
            remapped[pos.display_season].append({
                **ep,
                "canonical_season_number": ep.get("season_number"),
                "canonical_episode_number": ep.get("episode_number"),
                "season_number": pos.display_season,
                "episode_number": pos.display_episode,
            })
    for lst in remapped.values():
        lst.sort(key=lambda e: e["episode_number"])
    payload["seasons"] = {f"season_{k}": v for k, v in sorted(remapped.items())}

    counts: dict[int, int] = defaultdict(int)
    for pos in by_canonical.values():
        counts[pos.display_season] += 1
    payload["seasons_meta"] = [
        {
            "season_number": ds,
            "name": (season_art.get(ds) or {}).get("name") or f"Season {ds}",
            "overview": None,
            "poster_path": (season_art.get(ds) or {}).get("poster_path") or payload.get("poster_path"),
            "episode_count": count,
            "air_date": (season_art.get(ds) or {}).get("air_date"),
        }
        for ds, count in sorted(counts.items())
    ]
    # Episode cards inside a season inherit that season's poster where the
    # aired-order view would have used the TMDB season poster.
    for ds, eps in remapped.items():
        poster = (season_art.get(ds) or {}).get("poster_path")
        if not poster:
            continue
        for ep in eps:
            if not ep.get("poster_path") or ep.get("poster_path") == payload.get("poster_path"):
                ep["poster_path"] = poster


async def _resolve_ordered_season(
    db: AsyncSession, series_tmdb_id: int, order_key: str, display_season: int,
    api_key: str, metadata_lang: str | None,
    season_art: dict[int, dict] | None = None,
) -> tuple[dict, set[tuple[int, int]]] | None:
    """For a non-aired order, build a synthetic TMDB-season payload for one
    *display* season: the ordering's episodes for that group, pulled from their
    real canonical TMDB seasons and renumbered. Returns
    `(synthetic_season_data, {(canonical_season, canonical_episode), ...})` or
    None when the order is aired / has no positions for this group yet."""
    if is_aired_order(order_key):
        return None
    _, by_display = await get_position_maps(db, series_tmdb_id, order_key)
    group = {pos for (ds, _de), pos in by_display.items() if ds == display_season}
    if not group:
        return None

    canon_seasons = sorted({pos.tmdb_season_number for pos in group})
    season_datas = await asyncio.gather(*[
        tmdb.get_season(series_tmdb_id, cs, api_key=api_key, language=metadata_lang)
        for cs in canon_seasons
    ])
    canon_ep_by_id: dict[int, dict] = {}
    header: dict = {}
    for sd in season_datas:
        header = header or sd
        for ep in sd.get("episodes", []):
            if ep.get("id") is not None:
                canon_ep_by_id[ep["id"]] = ep

    episodes = []
    for pos in sorted(group, key=lambda p: p.display_episode):
        base = canon_ep_by_id.get(pos.tmdb_episode_id)
        if not base:
            continue
        episodes.append({
            **base,
            "season_number": pos.display_season,
            "episode_number": pos.display_episode,
            "_canonical_season": pos.tmdb_season_number,
            "_canonical_episode": pos.tmdb_episode_number,
        })

    art = (season_art or {}).get(display_season) or {}
    synth = {
        "id": None,
        "name": art.get("name") or f"Season {display_season}",
        "overview": None,
        # TMDB-relative path (the header's canonical season poster) - callers
        # run it through tmdb.poster_url. poster_url is an already-absolute
        # TVDB season poster that wins over it when present.
        "poster_path": header.get("poster_path"),
        "poster_url": art.get("poster_path"),
        "backdrop_path": header.get("backdrop_path"),
        "air_date": art.get("air_date"),
        "vote_average": None,
        "episodes": episodes,
    }
    return synth, {(p.tmdb_season_number, p.tmdb_episode_number) for p in group}


@router.get("/{series_tmdb_id}/episode-orders")
async def get_episode_orders(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Every ordering offered for this show (#174) plus the user's current pick,
    for the Episode Order selector."""
    show = (await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )).scalar_one_or_none()
    tmdb_api_key, tvdb_api_key = await asyncio.gather(
        get_user_tmdb_key(db, current_user.id),
        get_user_tvdb_key(db, current_user.id),
    )
    orders = await list_available_orders(
        db, series_tmdb_id, show,
        tmdb_api_key if check_tmdb_key(tmdb_api_key) else None,
        tvdb_api_key,
    )
    return {
        "orders": orders,
        "selected": await resolve_order_key(db, current_user.id, series_tmdb_id),
    }


@router.post("/{series_tmdb_id}/episode-order")
async def set_show_episode_order(
    series_tmdb_id: int,
    body: EpisodeOrderRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        order_key = validate_episode_order(body.episode_order)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if is_aired_order(order_key):
        # Aired order needs no positions, so it is applied inline rather than
        # as a background job - but through the same helper as every other
        # order, so the row it leaves behind is the same one.
        await _apply_order_to_show(
            db, current_user.id, series_tmdb_id, order_key, order_label=body.order_label,
        )
        await db.commit()
        return {
            "episode_order": ORDER_AIRED,
            "series_tmdb_id": series_tmdb_id,
            "redirect": f"/show/{series_tmdb_id}",
        }

    tmdb_api_key, tvdb_api_key = await asyncio.gather(
        get_user_tmdb_key(db, current_user.id),
        get_user_tvdb_key(db, current_user.id),
    )
    if not check_tmdb_key(tmdb_api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")
    if order_key.startswith("tvdb:") and not tvdb_api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    # Positions are built in the background: a tvdb:official mapping fans out one
    # TMDB request per episode and can take minutes, and even the cheap builds
    # shouldn't risk the reverse proxy's read timeout. The frontend polls the
    # job and navigates to its redirect on completion.
    job = SyncJob(
        user_id=current_user.id,
        source=CollectionSource.tmdb,
        job_type="episode_order",
        status=SyncStatus.pending,
        stats={"series_tmdb_id": series_tmdb_id, "episode_order": order_key},
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(
        _run_episode_order_mapping,
        current_user.id, job.id, series_tmdb_id, order_key, body.order_label,
        tmdb_api_key, tvdb_api_key, body.force_refresh,
    )
    return {"status": "started", "job_id": job.id}


@router.get("/{series_tmdb_id}/episode-order/job")
async def get_active_episode_order_job(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Look up an in-flight TVDB mapping job for this show, if any — lets the
    page recover its progress after a refresh instead of losing track of it."""
    result = await db.execute(
        select(SyncJob)
        .where(
            SyncJob.user_id == current_user.id,
            SyncJob.job_type == "episode_order",
            SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]),
            SyncJob.stats["series_tmdb_id"].astext == str(series_tmdb_id),
        )
        .order_by(SyncJob.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


@router.get("/{series_tmdb_id}")
async def get_show(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == effective_user_id))
    _show_settings = settings_q.scalar_one_or_none()
    dropped_show_ids = set(_show_settings.dropped_shows or []) if _show_settings else set()

    # 1. Try to find locally
    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()
    order_preference = await get_episode_order(db, effective_user_id, series_tmdb_id)
    selected_episode_order = normalize_order_key(
        order_preference.episode_order if order_preference else None
    )
    selected_order_label = order_preference.order_label if order_preference else None
    order_positions_by_canonical: dict = {}
    if not is_aired_order(selected_episode_order):
        order_positions_by_canonical, _ = await get_position_maps(
            db, series_tmdb_id, selected_episode_order
        )

    if show:
        # Fetch local episodes
        episodes_result = await db.execute(
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
            .order_by(Media.season_number.asc(), Media.episode_number.asc())
        )
        episodes = episodes_result.scalars().all()

        # #581: under TMDB aired order on a TMDB-canonical show, hide
        # unreferenced TVDB-sourced rows - they have no TMDB counterpart and
        # would only show as dead ghost episodes.
        if (
            show.tmdb_id is not None
            and show.canonical_source != "tvdb"
            and is_aired_order(selected_episode_order)
        ):
            ghosts = [ep for ep in episodes if is_ghost_candidate(ep)]
            if ghosts:
                hidden = await unreferenced_media_ids(db, [ep.id for ep in ghosts])
                if hidden:
                    episodes = [ep for ep in episodes if ep.id not in hidden]

        seasons_meta = {
            s["season_number"]: s for s in (show.tmdb_data or {}).get("seasons", [])
        }

        seasons: dict = {}
        for ep in episodes:
            s_num = ep.season_number or 0
            season_poster = (
                seasons_meta.get(s_num, {}).get("poster_path") or show.poster_path
            )
            ep_formatted = format_media(ep)
            ep_formatted["poster_path"] = ep.poster_path or season_poster
            seasons.setdefault(s_num, []).append(ep_formatted)

        # Fetch networks + recommendations from TMDB if key is available
        networks = []
        recommendations = []
        cast = []
        crew = []
        tmdb_extra: dict | None = None
        api_key = await get_user_tmdb_key(db, effective_user_id)
        metadata_lang = await get_user_metadata_language(db, effective_user_id)
        if check_tmdb_key(api_key):
            try:
                tmdb_extra = await tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang)
                networks = [
                    {
                        "id": n["id"],
                        "name": n["name"],
                        "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                        if n.get("logo_path")
                        else None,
                        "origin_country": n.get("origin_country"),
                    }
                    for n in tmdb_extra.get("networks", [])
                ]
                recommendations = [
                    {
                        "id": None,
                        "tmdb_id": r["id"],
                        "type": "series",
                        "title": r.get("name") or r.get("title"),
                        "original_title": r.get("original_name")
                        or r.get("original_title"),
                        "overview": r.get("overview"),
                        "poster_path": tmdb.poster_url(r.get("poster_path")),
                        "backdrop_path": tmdb.poster_url(
                            r.get("backdrop_path"), size="w1280"
                        ),
                        "release_date": r.get("first_air_date")
                        or r.get("release_date"),
                        "tmdb_rating": r.get("vote_average"),
                        "adult": r.get("adult", False),
                    }
                    for r in tmdb_extra.get("recommendations", {}).get("results", [])[
                        :12
                    ]
                ]
                await enrich_with_state(db, effective_user_id, recommendations)
                cast = [
                    {
                        "tmdb_id": c.get("id"),
                        "name": c.get("name"),
                        "character": c.get("character"),
                        "profile_path": tmdb.poster_url(c.get("profile_path")),
                    }
                    for c in tmdb_extra.get("credits", {}).get("cast", [])[:12]
                ]
                crew = tmdb.notable_crew(tmdb_extra.get("credits", {}))
                if metadata_lang:
                    try:
                        await upsert_show_translation(
                            db, show.id, metadata_lang,
                            tmdb_extra.get("name"),
                            tmdb_extra.get("overview"),
                            tmdb_extra.get("tagline"),
                            tmdb_extra.get("poster_path"),
                        )
                        await db.commit()
                    except Exception:
                        pass
            except Exception:
                pass

        state_item: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        # Pass last_episode_to_air from the already-fetched tmdb_extra so enrich_with_state
        # doesn't make a redundant second TMDB call for the same data.
        if tmdb_extra and tmdb_extra.get("last_episode_to_air"):
            state_item["_last_episode_to_air"] = tmdb_extra["last_episode_to_air"]
        await enrich_with_state(db, effective_user_id, [state_item])

        # While a rewatch is active, "watched" for this show reads from that
        # rewatch's progress instead of full history - computed once here and
        # reused below for the season stats, top-level rewatch field, and
        # (via enrich_with_state) the show's own watched/watch_pct.
        active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)

        # --- Per-season states ---
        season_states: dict = {}

        # Collected and watched episode counts per season in one query
        coll_a = aliased(Collection)
        if active_rewatch:
            watched_case = case((RewatchProgress.id.isnot(None), Media.episode_number), else_=None)
        else:
            watch_a = aliased(WatchEvent)
            watched_case = case((watch_a.id.isnot(None), Media.episode_number), else_=None)
        season_stats_query = (
            select(
                Media.season_number,
                func.count(func.distinct(
                    case((coll_a.id.isnot(None), Media.episode_number), else_=None)
                )).label("collected"),
                func.count(func.distinct(watched_case)).label("watched"),
            )
            .outerjoin(coll_a, and_(coll_a.media_id == Media.id, coll_a.user_id == effective_user_id))
        )
        if active_rewatch:
            season_stats_query = season_stats_query.outerjoin(
                RewatchProgress,
                and_(RewatchProgress.media_id == Media.id, RewatchProgress.rewatch_id == active_rewatch.id),
            )
        else:
            season_stats_query = season_stats_query.outerjoin(
                watch_a, and_(watch_a.media_id == Media.id, watch_a.user_id == effective_user_id)
            )
        season_stats_q = await db.execute(
            season_stats_query.where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.episode_number.isnot(None),
            )
            .group_by(Media.season_number)
        )
        coll_per_season: dict = {}
        watched_per_season: dict = {}
        for sn, collected, watched in season_stats_q.all():
            coll_per_season[sn] = collected
            watched_per_season[sn] = watched

        # For a non-aired order the per-canonical-season aggregates above are in
        # the wrong buckets - grab per-episode collected/watched flags so the
        # season-group states can be re-bucketed by display season below.
        ordered_ep_state: dict[tuple[int, int], tuple[int, int]] = {}
        if order_positions_by_canonical:
            _ca = aliased(Collection)
            _wa = aliased(WatchEvent)
            per_ep_rows = (await db.execute(
                select(
                    Media.season_number, Media.episode_number,
                    func.max(case((_ca.id.isnot(None), 1), else_=0)),
                    func.max(case((_wa.id.isnot(None), 1), else_=0)),
                )
                .outerjoin(_ca, and_(_ca.media_id == Media.id, _ca.user_id == effective_user_id))
                .outerjoin(_wa, and_(_wa.media_id == Media.id, _wa.user_id == effective_user_id))
                .where(
                    Media.show_id == show.id,
                    Media.media_type == MediaType.episode,
                    Media.season_number.isnot(None),
                    Media.episode_number.isnot(None),
                )
                .group_by(Media.season_number, Media.episode_number)
            )).all()
            for cs, ce, c, w in per_ep_rows:
                ordered_ep_state[(cs, ce)] = (int(c), int(w))

        # Season user ratings (stored against the show's Media row with season_number)
        show_media_q = await db.execute(
            select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
        )
        show_media = show_media_q.scalar_one_or_none()
        if show_media and not show_media.adult and (tmdb_extra or {}).get("adult", False):
            show_media.adult = True
            await db.commit()
        season_ratings: dict = {}
        if show_media:
            ratings_q = await db.execute(
                select(Rating.season_number, func.max(Rating.rating))
                .where(
                    Rating.media_id == show_media.id,
                    Rating.user_id == effective_user_id,
                    Rating.season_number.isnot(None),
                    # Season ratings are stored under the ordering they were made
                    # in (NULL = aired), so read the ones for the order on screen
                    # - otherwise a rating made under DVD/TVDB order vanishes (#563).
                    (
                        Rating.episode_order.in_(season_rating_order_values(selected_episode_order))
                        if season_rating_order_values(selected_episode_order)
                        else Rating.episode_order.is_(None)
                    ),
                )
                .group_by(Rating.season_number)
            )
            season_ratings = dict(ratings_q.all())

        # Season list membership (stored against the show's Media row with season_number)
        season_list_membership: dict[int, list[int]] = {}
        if show_media:
            user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
            user_list_ids = [r[0] for r in user_lists_q.all()]
            if user_list_ids:
                season_lists_q = await db.execute(
                    select(ListItem.season_number, ListItem.list_id).where(
                        ListItem.media_id == show_media.id,
                        ListItem.season_number.isnot(None),
                        ListItem.list_id.in_(user_list_ids),
                    )
                )
                for sn_, list_id in season_lists_q.all():
                    season_list_membership.setdefault(sn_, []).append(list_id)

        # Episode counts per season from stored TMDB metadata, capped at the
        # last aired episode for shows still airing.
        season_ep_counts = capped_season_episode_counts(show, tmdb_extra)

        if order_positions_by_canonical:
            # Season-group states, re-bucketed by display season from the ordering.
            from collections import defaultdict as _dd
            agg: dict[int, list[int]] = _dd(lambda: [0, 0, 0])  # [total, collected, watched]
            for (cs, ce), pos in order_positions_by_canonical.items():
                a = agg[pos.display_season]
                a[0] += 1
                c, w = ordered_ep_state.get((cs, ce), (0, 0))
                a[1] += c
                a[2] += w
            for ds, (total, collected, watched) in agg.items():
                season_states[ds] = {
                    "in_library": collected > 0,
                    "collection_pct": min(100, int((collected / total) * 100)) if total > 0 else 0,
                    "watched": watched >= total if total > 0 else False,
                    "watch_pct": min(100, int((watched / total) * 100)) if total > 0 else 0,
                    "watch_started": watched > 0,
                    "user_rating": season_ratings.get(ds),
                    "in_lists": [],
                }
        else:
            # Build season states for all known seasons
            for sn in set(list(coll_per_season.keys()) + list(season_ep_counts.keys())):
                collected = coll_per_season.get(sn, 0)
                watched = watched_per_season.get(sn, 0)
                total = season_ep_counts.get(sn, 0)

                # Use distinct (season, episode) from user's collection for calculation
                # to be consistent with how total is calculated (unique episodes in season).
                season_states[sn] = {
                    "in_library": collected > 0,
                    "collection_pct": min(100, int((collected / total) * 100)) if total > 0 else 0,
                    "watched": watched >= total if total > 0 else False,
                    "watch_pct": min(100, int((watched / total) * 100)) if total > 0 else 0,
                    "watch_started": watched > 0,
                    "user_rating": season_ratings.get(sn),
                    "in_lists": season_list_membership.get(sn, []),
                }

        # Enhance seasons_meta with live TMDB data (id, rating, overview, air_date)
        tmdb_season_map: dict = {}
        if tmdb_extra:
            tmdb_season_map = {s["season_number"]: s for s in tmdb_extra.get("seasons", [])}
        base_seasons_meta = (show.tmdb_data or {}).get("seasons", [])
        enhanced_seasons_meta = [
            {
                **s,
                "tmdb_season_id": tmdb_season_map.get(s["season_number"], {}).get("id"),
                "tmdb_rating": tmdb_season_map.get(s["season_number"], {}).get("vote_average"),
                # Prefer live TMDB (translated) overview; fall back to DB value
                "overview": tmdb_season_map.get(s["season_number"], {}).get("overview") or s.get("overview"),
                "air_date": s.get("air_date") or tmdb_season_map.get(s["season_number"], {}).get("air_date"),
            }
            for s in base_seasons_meta
        ]

        where_to_watch = await get_where_to_watch(
            db, effective_user_id, series_tmdb_id, MediaType.series, show=show, tmdb_key=api_key
        )

        # Overlay episode translations for the seasons dict
        if metadata_lang:
            all_ep_ids = [ep["id"] for ep_list in seasons.values() for ep in ep_list if ep.get("id")]
            if all_ep_ids:
                ep_trans = await get_media_translations(db, all_ep_ids, metadata_lang)
                for ep_list in seasons.values():
                    apply_media_translations(ep_list, ep_trans)

        rewatch_info = None
        if active_rewatch:
            progress_ids = await get_rewatch_progress_media_ids(db, active_rewatch.id)
            rewatch_info = {
                "started_at": active_rewatch.started_at.isoformat(),
                "watched": len(progress_ids),
                "total": total_aired_episodes(show),
            }

        show_watch_stats = await get_watch_stats(db, effective_user_id, show_id=show.id)

        show_dict = format_show(show)
        if metadata_lang and tmdb_extra:
            for field, tmdb_key in [("title", "name"), ("overview", "overview"), ("tagline", "tagline")]:
                val = tmdb_extra.get(tmdb_key)
                if val:
                    show_dict[field] = val
            # Use the language-specific poster when TMDB has one - its
            # get_show(language=...) already returns the localized poster if it
            # exists, or the default otherwise, so this only changes anything
            # when a translated poster is actually available (#235 follow-up).
            tmdb_poster = tmdb_extra.get("poster_path")
            if tmdb_poster:
                show_dict["poster_path"] = tmdb.poster_url(tmdb_poster)

        show_payload = {
            **show_dict,
            "episode_order": selected_episode_order,
            "episode_order_label": selected_order_label,
            "tvdb_id": (
                (order_preference.tvdb_id if order_preference else None)
                or show.tvdb_id
                or (tmdb_extra or show.tmdb_data or {}).get("external_ids", {}).get("tvdb_id")
            ),
            "seasons_meta": enhanced_seasons_meta,
            "original_language": (show.tmdb_data or {}).get("original_language") or (tmdb_extra or {}).get("original_language"),
            "age_rating": _extract_show_content_rating(tmdb_extra) if tmdb_extra else None,
            "imdb_id": (tmdb_extra or show.tmdb_data or {}).get("external_ids", {}).get("imdb_id"),
            "adult": (tmdb_extra or show.tmdb_data or {}).get("adult", False),
            "in_library": state_item.get("collection_pct", 0) > 0 if state_item else False,
            "watched": state_item.get("watched", False) if state_item else False,
            "rewatch": rewatch_info,
            "dropped": show.id in dropped_show_ids,
            "in_lists": state_item.get("in_lists", []),
            "collection_pct": state_item.get("collection_pct", 0),
            "watch_pct": state_item.get("watch_pct", 0),
            "watch_started": state_item.get("watch_started", False),
            "is_monitored": state_item.get("is_monitored", False),
            "request_enabled": state_item.get("request_enabled", False),
            "request_status": state_item.get("request_status"),
            "user_rating": state_item.get("user_rating"),
            "play_count": show_watch_stats.plays,
            "watch_time_minutes": show_watch_stats.watch_time_minutes,
            "last_watched_at": show_watch_stats.last_watched_at,
            "season_states": season_states,
            "seasons": {f"season_{k}": v for k, v in sorted(seasons.items())},
            "created_by": [
                {"tmdb_id": c["id"], "name": c["name"]}
                for c in (tmdb_extra or show.tmdb_data or {}).get("created_by", [])
            ],
            "cast": cast,
            "crew": crew,
            "networks": networks,
            "where_to_watch": where_to_watch,
        }
        if order_positions_by_canonical:
            season_art = await _tvdb_season_art(
                db, effective_user_id, selected_episode_order, show_payload.get("tvdb_id"),
            )
            _remap_show_seasons(show_payload, order_positions_by_canonical, season_art)
        return show_payload

    # 2. If not local, fetch from TMDB - pass the viewer's metadata language so
    # list-only / non-library shows are translated too (in-library shows use the
    # stored ShowTranslation instead; see the `if show:` branch above). #235.
    api_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(api_key):
        raise HTTPException(
            status_code=404, detail="Show not found and TMDB key not configured"
        )

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang)

        cast = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in data.get("credits", {}).get("cast", [])[:12]
        ]

        crew = tmdb.notable_crew(data.get("credits", {}))

        networks = [
            {
                "id": n["id"],
                "name": n["name"],
                "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                if n.get("logo_path")
                else None,
                "origin_country": n.get("origin_country"),
            }
            for n in data.get("networks", [])
        ]

        state_item_tmdb: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        await enrich_with_state(db, effective_user_id, [state_item_tmdb])

        where_to_watch = await get_where_to_watch(
            db, effective_user_id, series_tmdb_id, MediaType.series, tmdb_key=api_key
        )

        # This branch has no local Show row, so none of the watched/collection
        # per-season stats above are available - but season list membership only
        # needs the show's Media row (independent of the local Show table), so it
        # can still be populated here rather than left as an empty season_states.
        season_list_membership: dict[int, list[int]] = {}
        show_media_q = await db.execute(
            select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
        )
        show_media = show_media_q.scalar_one_or_none()
        if show_media:
            user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
            user_list_ids = [r[0] for r in user_lists_q.all()]
            if user_list_ids:
                season_lists_q = await db.execute(
                    select(ListItem.season_number, ListItem.list_id).where(
                        ListItem.media_id == show_media.id,
                        ListItem.season_number.isnot(None),
                        ListItem.list_id.in_(user_list_ids),
                    )
                )
                for sn_, list_id in season_lists_q.all():
                    season_list_membership.setdefault(sn_, []).append(list_id)
        season_states_tmdb = {
            s["season_number"]: {
                "in_library": False,
                "collection_pct": 0,
                "watched": False,
                "watch_pct": 0,
                "watch_started": False,
                "user_rating": None,
                "in_lists": season_list_membership.get(s["season_number"], []),
            }
            for s in data.get("seasons", [])
        }

        tmdb_show_payload = {
            "id": None,
            "tmdb_id": series_tmdb_id,
            "episode_order": selected_episode_order,
            "episode_order_label": selected_order_label,
            "tvdb_id": (
                (order_preference.tvdb_id if order_preference else None)
                or data.get("external_ids", {}).get("tvdb_id")
            ),
            "title": data.get("name"),
            "original_title": data.get("original_name"),
            "overview": data.get("overview"),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(data.get("backdrop_path"), size="w1280"),
            "tmdb_rating": data.get("vote_average"),
            "status": data.get("status"),
            "tagline": data.get("tagline"),
            "first_air_date": data.get("first_air_date"),
            "last_air_date": data.get("last_air_date"),
            "genres": [g["name"] for g in data.get("genres", [])],
            "original_language": data.get("original_language"),
            "age_rating": _extract_show_content_rating(data),
            "imdb_id": data.get("external_ids", {}).get("imdb_id"),
            "adult": data.get("adult", False),
            "in_library": state_item_tmdb.get("collection_pct", 0) > 0,
            "watched": state_item_tmdb.get("watched", False),
            "in_lists": state_item_tmdb.get("in_lists", []),
            "collection_pct": state_item_tmdb.get("collection_pct", 0),
            "is_monitored": state_item_tmdb.get("is_monitored", False),
            "request_enabled": state_item_tmdb.get("request_enabled", False),
            "request_status": state_item_tmdb.get("request_status"),
            "user_rating": state_item_tmdb.get("user_rating"),
            "created_by": [
                {"tmdb_id": c["id"], "name": c["name"]}
                for c in data.get("created_by", [])
            ],
            "cast": cast,
            "crew": crew,
            "networks": networks,
            "seasons_meta": [
                {
                    "season_number": s["season_number"],
                    "poster_path": tmdb.poster_url(s.get("poster_path")),
                    "episode_count": s["episode_count"],
                    "name": s["name"],
                    "air_date": s.get("air_date"),
                    "overview": s.get("overview"),
                    "tmdb_rating": s.get("vote_average"),
                }
                for s in data.get("seasons", [])
            ],
            "seasons": {},
            "season_states": season_states_tmdb,
            "where_to_watch": where_to_watch,
        }
        if order_positions_by_canonical:
            season_art = await _tvdb_season_art(
                db, effective_user_id, selected_episode_order,
                (data.get("external_ids") or {}).get("tvdb_id"),
            )
            _remap_show_seasons(tmdb_show_payload, order_positions_by_canonical, season_art)
        return tmdb_show_payload
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"TMDB Show not found: {e}")


@router.get("/{series_tmdb_id}/recommendations")
async def get_show_recommendations(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    """Fetch series recommendations from TMDB and enrich with state."""
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    tmdb_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=tmdb_key)
        recs_raw = data.get("recommendations", {}).get("results", [])[:12]
        recommendations = [
            {
                "id": None,
                "tmdb_id": r["id"],
                "type": "series",
                "title": r.get("name") or r.get("title"),
                "original_title": r.get("original_name") or r.get("original_title"),
                "overview": r.get("overview"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("first_air_date") or r.get("release_date"),
                "tmdb_rating": r.get("vote_average"),
            }
            for r in recs_raw
        ]
        await enrich_with_state(db, effective_user_id, recommendations)
        return {"results": recommendations}
    except Exception:
        return {"results": []}


@router.get("/{series_tmdb_id}/season/{season_number}")
async def get_show_season(
    series_tmdb_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    # 1. Try to find show and local episodes for this season
    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()

    order_pref_row = await get_episode_order(db, effective_user_id, series_tmdb_id)
    order_key = normalize_order_key(order_pref_row.episode_order if order_pref_row else None)
    # `season_number` in the route is a *display* season under a non-aired order.
    ordered_season: tuple[dict, set[tuple[int, int]]] | None = None

    # 2. Always fetch full season data from TMDB for consistent metadata
    api_key = await get_user_tmdb_key(db, effective_user_id)
    metadata_lang = await get_user_metadata_language(db, effective_user_id)

    tmdb_show_data = None
    if not is_aired_order(order_key) and check_tmdb_key(api_key):
        if not show:
            tmdb_show_data = await tmdb.get_show(
                series_tmdb_id, api_key=api_key, language=metadata_lang,
            )
        season_art = await _tvdb_season_art(
            db, effective_user_id, order_key,
            (order_pref_row.tvdb_id if order_pref_row else None)
            or (show.tvdb_id if show else None)
            or ((((show.tmdb_data if show else tmdb_show_data) or {}).get("external_ids") or {}).get("tvdb_id")),
        )
        ordered_season = await _resolve_ordered_season(
            db, series_tmdb_id, order_key, season_number, api_key, metadata_lang, season_art,
        )

    local_episodes = []
    if show:
        ep_query = (
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
        )
        if ordered_season:
            # The display season's episodes live in one or more canonical seasons.
            pairs = ordered_season[1]
            ep_query = ep_query.where(
                or_(*[
                    and_(Media.season_number == cs, Media.episode_number == ce)
                    for cs, ce in pairs
                ]) if pairs else False
            )
        else:
            ep_query = ep_query.where(Media.season_number == season_number)
        ep_result = await db.execute(ep_query.order_by(Media.episode_number.asc()))
        local_episodes = ep_result.scalars().all()

    try:
        if check_tmdb_key(api_key):
            import asyncio

            # Fetch season and show info (if not local) in parallel
            if not show:
                if ordered_season:
                    tmdb_data = ordered_season[0]
                else:
                    tmdb_data, tmdb_show_data = await asyncio.gather(
                        tmdb.get_season(series_tmdb_id, season_number, api_key=api_key, language=metadata_lang),
                        tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang),
                    )
                show_info = {
                    "id": None,
                    "tmdb_id": series_tmdb_id,
                    "title": tmdb_show_data.get("name"),
                    "poster_path": tmdb.poster_url(tmdb_show_data.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(
                        tmdb_show_data.get("backdrop_path"), size="w1280"
                    ),
                }
            elif ordered_season:
                tmdb_data = ordered_season[0]
                show_info = format_show(show)
                by_canonical, _ = await get_position_maps(db, series_tmdb_id, order_key)
                _remap_show_seasons(show_info, by_canonical, season_art)
            else:
                tmdb_data = await tmdb.get_season(
                    series_tmdb_id, season_number, api_key=api_key, language=metadata_lang
                )
                show_info = format_show(show)

            if not show and ordered_season:
                by_canonical, _ = await get_position_maps(db, series_tmdb_id, order_key)
                _remap_show_seasons(show_info, by_canonical, season_art)

            # Bulk fetch watched state and ratings for episodes in this season
            tmdb_episodes = tmdb_data.get("episodes", [])
            total_in_season = len(tmdb_episodes)
            today_str = date.today().isoformat()
            total_aired_in_season = sum(
                1 for ep in tmdb_episodes
                if ep.get("air_date") and ep["air_date"] <= today_str
            )
            season_ep_tmdb_ids = [
                ep.get("id") for ep in tmdb_episodes if ep.get("id")
            ]

            watched_ep_ids: set = set()
            last_watched_at: dict[int, str] = {}
            episode_ratings: dict = {}

            # Find all local Media rows for these episodes (even if show_id is null)
            # and map them by TMDB ID for easy lookup.
            local_media_by_tmdb: dict[int, Media] = {}
            local_episode_media_ids: list[int] = []
            if season_ep_tmdb_ids:
                media_q = await db.execute(
                    select(Media).where(
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids)
                    )
                )
                for m in media_q.scalars().all():
                    local_episode_media_ids.append(m.id)
                    local_media_by_tmdb[m.tmdb_id] = m

            local_media_ids = [m.id for m in local_media_by_tmdb.values()]
            season_watch_stats = await get_watch_stats(
                db, effective_user_id, media_ids=local_episode_media_ids
            )

            if local_media_ids:
                active_rewatch = await get_active_rewatch(db, effective_user_id, show.id) if show else None
                if active_rewatch:
                    watched_q = await db.execute(
                        select(RewatchProgress.media_id).where(
                            RewatchProgress.rewatch_id == active_rewatch.id,
                            RewatchProgress.media_id.in_(local_media_ids),
                        ).distinct()
                    )
                else:
                    watched_q = await db.execute(
                        select(WatchEvent.media_id).where(
                            WatchEvent.user_id == effective_user_id,
                            WatchEvent.media_id.in_(local_media_ids),
                        ).distinct()
                    )
                watched_ep_ids = {r[0] for r in watched_q.all()}
                last_watched_at = await _last_watched_by_media(db, effective_user_id, local_media_ids)

                ep_ratings_q = await db.execute(
                    select(Rating.media_id, Rating.rating).where(
                        Rating.user_id == effective_user_id,
                        Rating.media_id.in_(local_media_ids),
                        Rating.season_number.is_(None),
                    )
                )
                episode_ratings = {r[0]: r[1] for r in ep_ratings_q.all()}

            # Fetch list membership per episode
            episode_in_lists: dict[int, list[int]] = {}
            if local_media_ids:
                user_lists_q = await db.execute(
                    select(UserList.id).where(UserList.user_id == effective_user_id)
                )
                user_list_ids = [r[0] for r in user_lists_q.all()]
                if user_list_ids:
                    ep_lists_q = await db.execute(
                        select(Media.tmdb_id, ListItem.list_id)
                        .join(ListItem, ListItem.media_id == Media.id)
                        .where(
                            Media.id.in_(local_media_ids),
                            ListItem.list_id.in_(user_list_ids),
                        )
                        .distinct()
                    )
                    for ep_tmdb_id, list_id in ep_lists_q.all():
                        episode_in_lists.setdefault(ep_tmdb_id, []).append(list_id)

            # Merge local library status
            local_map = {ep.episode_number: ep for ep in local_episodes}

            # Subquery to check which (season, episode) pairs are in the user collection.
            # Primary path: match by show_id. The outerjoin also catches rows where show_id
            # points to a different DB row for the same TMDB show (duplicate show rows).
            # Under a non-aired order the route season number is a display season, so
            # scope by the canonical (season, episode) pairs the order maps into it.
            coll_show_conditions = [ShowModel.tmdb_id == series_tmdb_id]
            if show:
                coll_show_conditions.insert(0, Media.show_id == show.id)
            if ordered_season:
                _pairs = ordered_season[1]
                season_scope = or_(*[
                    and_(Media.season_number == cs, Media.episode_number == ce)
                    for cs, ce in _pairs
                ]) if _pairs else and_(False)
            else:
                season_scope = Media.season_number == season_number
            user_coll_eps_q = await db.execute(
                select(Media.season_number, Media.episode_number)
                .join(Collection, Collection.media_id == Media.id)
                .outerjoin(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    Collection.user_id == effective_user_id,
                    Media.media_type == MediaType.episode,
                    season_scope,
                    or_(*coll_show_conditions)
                )
                .distinct()
            )
            user_collected_eps = {(r[0], r[1]) for r in user_coll_eps_q.all()}

            # Fallback: also match by TMDB episode ID for rows where show_id is null.
            if season_ep_tmdb_ids:
                tmdb_id_coll_q = await db.execute(
                    select(Media.season_number, Media.episode_number)
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == effective_user_id,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                        Media.show_id.is_(None),
                    )
                    .distinct()
                )
                user_collected_eps |= {(r[0], r[1]) for r in tmdb_id_coll_q.all()}

            episodes = []
            for ep in tmdb_episodes:
                ep_num = ep.get("episode_number")
                canon_s = ep.get("_canonical_season", season_number)
                canon_e = ep.get("_canonical_episode", ep_num)
                # tmdb episode id is the order-invariant key; fall back to the
                # aired-numbered local map only when not remapping.
                local_ep = local_media_by_tmdb.get(ep.get("id"))
                if local_ep is None and not ordered_season:
                    local_ep = local_map.get(ep_num)
                local_media_id = local_ep.id if local_ep else None

                is_in_library = (canon_s, canon_e) in user_collected_eps

                episodes.append(
                    {
                        "id": local_media_id,
                        "tmdb_id": ep.get("id"),
                        "type": "episode",
                        "title": ep.get("name"),
                        "overview": ep.get("overview"),
                        "poster_path": tmdb.poster_url(
                            ep.get("still_path"), size="w500"
                        ),
                        "air_date": ep.get("air_date"),
                        "episode_number": ep_num,
                        "season_number": season_number,
                        "canonical_season_number": canon_s,
                        "canonical_episode_number": canon_e,
                        "tmdb_rating": ep.get("vote_average"),
                        "in_library": is_in_library,
                        "runtime": ep.get("runtime"),
                        "watched": local_media_id in watched_ep_ids if local_media_id else False,
                        "last_watched_at": last_watched_at.get(local_media_id) if local_media_id in watched_ep_ids else None,
                        "user_rating": episode_ratings.get(local_media_id) if local_media_id else None,
                        "in_lists": episode_in_lists.get(ep.get("id"), []),
                    }
                )

            # Episode votes keep moving after the row is first enriched, and
            # nothing else refreshes them, so the show page's rating heat map
            # (built from the stored value) drifted from this live one (#456).
            ratings_changed = False
            for ep in tmdb_episodes:
                vote = ep.get("vote_average")
                stored = local_media_by_tmdb.get(ep.get("id"))
                if vote is not None and stored is not None and stored.tmdb_rating != vote:
                    stored.tmdb_rating = vote
                    ratings_changed = True
            if ratings_changed:
                try:
                    await db.commit()
                except Exception:
                    await db.rollback()

            # Store episode translations for library browsing
            if metadata_lang:
                try:
                    for ep_item in episodes:
                        if ep_item.get("id"):
                            await upsert_media_translation(
                                db, ep_item["id"], metadata_lang,
                                ep_item.get("title"),
                                ep_item.get("overview"),
                                None,
                                None,
                            )
                    await db.commit()
                except Exception:
                    pass

            show_state: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
            await enrich_with_state(db, effective_user_id, [show_state])

            # Season-level stats: watched, in_library, collection_pct, user_rating
            collected_in_season = 0
            if ordered_season:
                # Display season - derive straight from the per-episode flags
                # computed above rather than the aired-season-scoped SQL below.
                collected_in_season = sum(1 for ep in episodes if ep.get("in_library"))
            elif show:
                # Count collected episodes in this season.
                # Primary path: match by show_id.
                coll_q = await db.execute(
                    select(func.count(func.distinct(Media.episode_number)))
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Media.show_id == show.id,
                        Media.season_number == season_number,
                        Collection.user_id == effective_user_id,
                        Media.media_type == MediaType.episode,
                        Media.episode_number.isnot(None),
                    )
                )
                collected_in_season = coll_q.scalar_one()

                # Fallback: count any collected episodes matched only by TMDB ID (show_id null).
                # This covers rows created before show_id was reliably set on manual collects.
                if season_ep_tmdb_ids:
                    null_show_coll_q = await db.execute(
                        select(Media.episode_number)
                        .join(Collection, Collection.media_id == Media.id)
                        .where(
                            Collection.user_id == effective_user_id,
                            Media.media_type == MediaType.episode,
                            Media.tmdb_id.in_(season_ep_tmdb_ids),
                            Media.show_id.is_(None),
                            Media.episode_number.isnot(None),
                        )
                        .distinct()
                    )
                    null_show_ep_nums = {r[0] for r in null_show_coll_q.all()}
                    
                    # Merge: avoid double-counting episodes already found via show_id.
                    already_by_show_q = await db.execute(
                        select(Media.episode_number)
                        .join(Collection, Collection.media_id == Media.id)
                        .where(
                            Media.show_id == show.id,
                            Media.season_number == season_number,
                            Collection.user_id == effective_user_id,
                            Media.media_type == MediaType.episode,
                            Media.episode_number.isnot(None),
                        )
                        .distinct()
                    )
                    already_ep_nums = {r[0] for r in already_by_show_q.all()}
                    extra = null_show_ep_nums - already_ep_nums
                    collected_in_season += len(extra)
            elif season_ep_tmdb_ids:
                # If no local show, just count by TMDB IDs
                coll_q = await db.execute(
                    select(func.count(func.distinct(Media.episode_number)))
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == effective_user_id,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                        Media.episode_number.isnot(None),
                    )
                )
                collected_in_season = coll_q.scalar_one()

            season_in_library = collected_in_season > 0
            aired_denom = total_aired_in_season if total_aired_in_season > 0 else total_in_season
            season_collection_pct = min(100, int((collected_in_season / aired_denom) * 100)) if aired_denom > 0 else 0

            # Count unique episodes in this season that have been watched
            # episodes list contains "watched": True/False for each episode.
            watched_count = sum(1 for ep in episodes if ep.get("watched"))
            season_watched = watched_count >= aired_denom if aired_denom > 0 else False
            season_watch_pct = min(100, int((watched_count / aired_denom) * 100)) if aired_denom > 0 else 0
            season_watch_started = watched_count > 0

            # Season user rating (stored against show's Media row with season_number)
            season_user_rating = None
            season_in_lists: list[int] = []
            show_media_q = await db.execute(
                select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
            )
            show_media = show_media_q.scalar_one_or_none()
            if show_media:
                rating_q = await db.execute(
                    select(Rating.rating).where(
                        Rating.media_id == show_media.id,
                        Rating.user_id == effective_user_id,
                        Rating.season_number == season_number,
                        (Rating.episode_order == order_key) if ordered_season
                        else Rating.episode_order.is_(None),
                    )
                )
                season_user_rating = rating_q.scalar_one_or_none()

                if not ordered_season:
                    season_lists_q = await db.execute(
                        select(ListItem.list_id)
                        .join(UserList, UserList.id == ListItem.list_id)
                        .where(
                            ListItem.media_id == show_media.id,
                            ListItem.season_number == season_number,
                            UserList.user_id == effective_user_id,
                        )
                    )
                    season_in_lists = [r[0] for r in season_lists_q.all()]

            return {
                "id": tmdb_data.get("id"),
                "tmdb_id": series_tmdb_id,
                "episode_order": order_key,
                "season_number": season_number,
                "name": tmdb_data.get("name"),
                "overview": tmdb_data.get("overview"),
                "poster_path": tmdb_data.get("poster_url") or tmdb.poster_url(tmdb_data.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    tmdb_data.get("backdrop_path"), size="w1280"
                ),
                "air_date": tmdb_data.get("air_date"),
                "tmdb_rating": tmdb_data.get("vote_average"),
                "episodes": episodes,
                "show": show_info,
                "show_watched": show_state.get("watched", False),
                "season_watched": season_watched,
                "season_watch_pct": season_watch_pct,
                "season_watch_started": season_watch_started,
                "season_in_library": season_in_library,
                "season_collection_pct": season_collection_pct,
                "season_user_rating": season_user_rating,
                "play_count": season_watch_stats.plays,
                "watch_time_minutes": season_watch_stats.watch_time_minutes,
                "last_watched_at": season_watch_stats.last_watched_at,
                "season_in_lists": season_in_lists,
                "show_in_lists": show_state.get("in_lists", []),
                "show_in_library": show_state.get("collection_pct", 0) > 0,
                "show_collection_pct": show_state.get("collection_pct", 0),
                "show_request_enabled": show_state.get("request_enabled", False),
                "show_is_monitored": show_state.get("is_monitored", False),
            }
        elif show:
            # Fallback to local only if no TMDB key
            local_season_watch_stats = await get_watch_stats(
                db, effective_user_id, media_ids=[episode.id for episode in local_episodes]
            )
            return {
                "season_number": season_number,
                "name": f"Season {season_number}",
                "episodes": [format_media(ep) for ep in local_episodes],
                "show": format_show(show),
                "play_count": local_season_watch_stats.plays,
                "watch_time_minutes": local_season_watch_stats.watch_time_minutes,
                "last_watched_at": local_season_watch_stats.last_watched_at,
            }
        else:
            raise HTTPException(status_code=404, detail="Show not found")
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Season not found: {e}")


@router.get("/{series_tmdb_id}/season/{season_number}/{episode_number}")
async def get_episode_detail(
    series_tmdb_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await get_user_tmdb_key(db, effective_user_id)
    if not check_tmdb_key(api_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    metadata_lang = await get_user_metadata_language(db, effective_user_id)

    try:
        import asyncio

        show_result = await db.execute(
            select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
        )
        show = show_result.scalar_one_or_none()

        # Under a non-aired order the URL carries *display* numbers; translate to
        # the canonical (season, episode) everything downstream keys on, and keep
        # the display numbers to overlay on the response.
        order_pref_row = await get_episode_order(db, effective_user_id, series_tmdb_id)
        order_key = normalize_order_key(order_pref_row.episode_order if order_pref_row else None)
        display_season, display_episode = season_number, episode_number
        if not is_aired_order(order_key):
            canonical = await resolve_display_to_canonical(
                db, series_tmdb_id, order_key, season_number, episode_number
            )
            if canonical:
                season_number, episode_number = canonical

        if show:
            try:
                ep_data = await tmdb.get_episode(
                    series_tmdb_id, season_number, episode_number, api_key=api_key, language=metadata_lang
                )
            except Exception:
                if show.tvdb_id:
                    # TMDB doesn't have this season/episode under the numbering
                    # TVDB uses for this show (#162, #186) - the show's own TVDB
                    # match has the authoritative structure for it. But
                    # season_number/episode_number here are TMDB-style (the URL
                    # this endpoint was reached with) - they are NOT valid TVDB
                    # positions in general, so they can't be reused as-is
                    # (see #186 follow-up: doing that returned a DIFFERENT,
                    # wrong episode's metadata instead of a clear error).
                    # Translate via the same EpisodeOrderMapping table
                    # get_tvdb_show already uses for this exact purpose.
                    mapping_result = await db.execute(
                        select(EpisodeOrderMapping).where(
                            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
                            EpisodeOrderMapping.tmdb_season_number == season_number,
                            EpisodeOrderMapping.tmdb_episode_number == episode_number,
                        )
                    )
                    mapping = mapping_result.scalar_one_or_none()
                    if mapping:
                        return await get_tvdb_episode(
                            show.tvdb_id, mapping.tvdb_season_number, mapping.tvdb_episode_number, db, current_user,
                        )
                    # No mapping computed for this episode - don't guess by
                    # reusing the TMDB numbers as TVDB ones; that's how this
                    # regressed from "404" to "wrong episode's data" before.
                    # Raise Scrob's own message instead of falling through to
                    # the bare `raise` below, which would surface TMDB's raw
                    # API error (including its URL) to the client verbatim.
                    raise HTTPException(
                        status_code=404,
                        detail="This episode isn't available under TMDB's numbering, and no TVDB "
                        "episode mapping has been computed for this show yet. Try Refresh Metadata "
                        "on the show page, or switch this show to TVDB numbering.",
                    )
                raise
            show_info = format_show(show)
        else:
            ep_data, show_tmdb = await asyncio.gather(
                tmdb.get_episode(
                    series_tmdb_id, season_number, episode_number, api_key=api_key, language=metadata_lang
                ),
                tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang),
            )
            show_info = {
                "id": None,
                "tmdb_id": series_tmdb_id,
                "title": show_tmdb.get("name"),
                "poster_path": tmdb.poster_url(show_tmdb.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    show_tmdb.get("backdrop_path"), size="w1280"
                ),
            }

        # Check local library for this episode
        local_ep = None
        library_info = None
        if show:
            local_result = await db.execute(
                select(Media)
                .where(Media.media_type == MediaType.episode)
                .where(Media.show_id == show.id)
                .where(Media.season_number == season_number)
                .where(Media.episode_number == episode_number)
            )
            local_ep = local_result.scalars().first()
            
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
                coll_file = coll_res.scalars().first()
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

        credits = ep_data.get("credits", {})
        cast = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in credits.get("cast", [])[:12]
        ]
        crew = tmdb.notable_crew(credits)
        guest_stars = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in ep_data.get("guest_stars", [])[:6]
        ]

        # Store episode translation for library browsing
        if metadata_lang and local_ep:
            try:
                await upsert_media_translation(
                    db, local_ep.id, metadata_lang,
                    ep_data.get("name"),
                    ep_data.get("overview"),
                    None,
                    ep_data.get("still_path"),
                )
                await db.commit()
            except Exception:
                pass

        # Get all episodes in this season for navigation
        season_tmdb = await tmdb.get_season(
            series_tmdb_id, season_number, api_key=api_key, language=metadata_lang
        )
        if not is_aired_order(order_key):
            # Prev/next must walk the *display* season under a non-aired order.
            ordered_group = await _resolve_ordered_season(
                db, series_tmdb_id, order_key, display_season, api_key, metadata_lang
            )
            episodes_nav = [
                {"episode_number": ep.get("episode_number"), "title": ep.get("name")}
                for ep in (ordered_group[0]["episodes"] if ordered_group else [])
            ]
        else:
            episodes_nav = [
                {
                    "episode_number": ep.get("episode_number"),
                    "title": ep.get("name"),
                }
                for ep in season_tmdb.get("episodes", [])
            ]

        ep_tmdb_id = ep_data.get("id")
        ep_state: dict = {"tmdb_id": ep_tmdb_id, "type": "episode"}
        await enrich_with_state(db, effective_user_id, [ep_state])
        watch_time_minutes = (await get_watch_stats(
            db, effective_user_id, tmdb_id=ep_tmdb_id, media_type="episode"
        )).watch_time_minutes

        return {
            "id": local_ep.id if local_ep else None,
            "tmdb_id": ep_tmdb_id,
            "in_library": ep_state.get("in_library", local_ep is not None),
            "watched": ep_state.get("watched", False),
            "in_lists": ep_state.get("in_lists", []),
            "collection_pct": ep_state.get("collection_pct", 100 if local_ep else 0),
            "user_rating": ep_state.get("user_rating"),
            "play_count": ep_state.get("play_count", 0),
            "watch_time_minutes": watch_time_minutes,
            "last_watched_at": ep_state.get("last_watched_at"),
            "episode_order": order_key,
            "episode_number": display_episode,
            "season_number": display_season,
            "canonical_season_number": season_number,
            "canonical_episode_number": episode_number,
            "title": ep_data.get("name"),
            "overview": ep_data.get("overview"),
            "still_path": tmdb.poster_url(ep_data.get("still_path"), size="w780"),
            "air_date": ep_data.get("air_date"),
            "runtime": ep_data.get("runtime"),
            "tmdb_rating": ep_data.get("vote_average"),
            "cast": cast,
            "crew": crew,
            "guest_stars": guest_stars,
            "show": show_info,
            "season": {
                "name": season_tmdb.get("name") or f"Season {display_season}",
                "season_number": display_season,
                "poster_path": tmdb.poster_url(season_tmdb.get("poster_path")),
            },
            "episodes": episodes_nav,
            "library": library_info,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Episode not found: {e}")


def apply_show_metadata(show: ShowModel, data: dict) -> None:
    """Writes TMDB show-detail fields onto a local Show row. Shared by the
    manual 'Refresh Metadata' action below, the daily metadata sweep
    (main.py's _show_metadata_refresher), and Next Up's on-demand self-heal
    (routers/history.py), so all keep exactly the same field mapping.

    Never call this with TMDB data for a show whose tmdb_data snapshot is
    TVDB-sourced (tmdb_data.source == "tvdb") - its season layout is
    TVDB-shaped (#335) and would be clobbered."""
    show.title = data.get("name") or show.title
    show.original_title = data.get("original_name")
    show.overview = data.get("overview")
    show.poster_path = tmdb.poster_url(data.get("poster_path"))
    show.backdrop_path = tmdb.poster_url(data.get("backdrop_path"), size="w1280")
    show.tmdb_rating = data.get("vote_average")
    show.status = data.get("status")
    show.tagline = data.get("tagline")
    show.first_air_date = data.get("first_air_date")
    show.last_air_date = data.get("last_air_date")
    show.tmdb_data = {
        "genres": [g["name"] for g in data.get("genres", [])],
        "external_ids": data.get("external_ids", {}),
        "original_language": data.get("original_language"),
        # Kept so capped_season_episode_counts() can exclude unaired episodes
        # from cache-only callers like Next Up, which have no tmdb_extra (#296).
        "last_episode_to_air": data.get("last_episode_to_air"),
        # Kept so Next Up's missing-episode fallback can tell from the DB alone
        # whether a new episode can have aired since this snapshot was written
        # (routers/history.py's _next_up_needs_live_fetch, #332).
        "next_episode_to_air": data.get("next_episode_to_air"),
        # When this snapshot was written - the daily metadata sweep and Next Up
        # use it to bound how stale the snapshot may get before re-fetching.
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "seasons": [
            {
                "season_number": s["season_number"],
                "poster_path": tmdb.poster_url(s.get("poster_path")),
                "episode_count": s["episode_count"],
                "name": s["name"],
                "air_date": s.get("air_date"),
                "overview": s.get("overview"),
            }
            for s in data.get("seasons", [])
        ],
        "networks": [
            {
                "id": n.get("id"),
                "name": n.get("name"),
                "logo_path": n.get("logo_path"),
                "origin_country": n.get("origin_country"),
            }
            for n in data.get("networks", [])
        ],
    }


@router.post("/{series_tmdb_id}/refresh")
async def refresh_show_metadata(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")

    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found in local library")

    try:
        # cache_ttl=None: this is the user explicitly asking for fresh data -
        # the shared 30-minute TMDB response cache would otherwise silently
        # hand back whatever was last fetched (e.g. from just browsing the
        # show page moments earlier), making "Refresh Metadata" a no-op.
        data = await tmdb.get_show(series_tmdb_id, api_key=api_key, cache_ttl=None)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TMDB fetch failed: {e}")

    apply_show_metadata(show, data)

    # Re-enrich all local episodes linked to this show
    ep_result = await db.execute(
        select(Media)
        .where(Media.media_type == MediaType.episode)
        .where(Media.show_id == show.id)
    )
    episodes = ep_result.scalars().all()

    # Also find orphaned episodes (show_id = null) in this user's collection
    # whose (season_number, episode_number) match TMDB data for this show.
    # This happens when the show's TMDB lookup failed during the original sync,
    # leaving episodes with no show_id even though they belong to this show.
    user_media_ids_sq = select(Collection.media_id).where(Collection.user_id == current_user.id)
    orphan_result = await db.execute(
        select(Media)
        .where(
            Media.media_type == MediaType.episode,
            Media.show_id.is_(None),
            Media.id.in_(user_media_ids_sq),
        )
    )
    orphans = orphan_result.scalars().all()

    semaphore = asyncio.Semaphore(10)
    season_data: dict[int, dict[int, dict]] = {}
    # Seasons whose TMDB fetch succeeded; a season missing from here failed
    # transiently, so its absent episodes are NOT proof of a ghost (#581).
    fetched_tmdb_seasons: set[int] = set()

    # Collect seasons needed: linked episodes + all show seasons (for orphan matching)
    linked_seasons = {ep.season_number for ep in episodes if ep.season_number is not None}
    tmdb_seasons = {s["season_number"] for s in data.get("seasons", [])}
    orphan_seasons = {ep.season_number for ep in orphans if ep.season_number is not None}
    # Only fetch seasons that could contain orphans belonging to this show
    needed_seasons = linked_seasons | (tmdb_seasons & orphan_seasons)

    async def fetch_season(sn: int) -> None:
        async with semaphore:
            try:
                # See the matching comment on the tmdb.get_show call above.
                d = await tmdb.get_season(series_tmdb_id, sn, api_key=api_key, cache_ttl=None)
                season_data[sn] = {ep["episode_number"]: ep for ep in d.get("episodes", [])}
                fetched_tmdb_seasons.add(sn)
            except Exception:
                season_data[sn] = {}

    # Some shows have season/episode numbering that only lines up under TVDB,
    # not TMDB (#162, #186) - episodes this refresh can't find in season_data
    # fall back to the show's TVDB match, when it has one, instead of being
    # silently left with stale/incomplete metadata.
    tvdb_api_key = None
    tvdb_lang = None
    tvdb_season_data: dict[int, dict[int, dict]] = {}
    if show.tvdb_id:
        tvdb_api_key = await get_user_tvdb_key(db, current_user.id)
        if tvdb_api_key:
            tvdb_lang = tvdb_client.tvdb_language(await get_user_metadata_language(db, current_user.id))

    async def fetch_tvdb_season(sn: int) -> None:
        async with semaphore:
            try:
                # See the matching comment on the tmdb.get_show call above.
                raw_eps = await tvdb_client.get_series_episodes(
                    show.tvdb_id, sn, tvdb_api_key, language=tvdb_lang, cache_ttl=None,
                )
                tvdb_season_data[sn] = {e.get("number"): e for e in raw_eps}
            except Exception:
                tvdb_season_data[sn] = {}

    if needed_seasons:
        fetches = [fetch_season(sn) for sn in needed_seasons]
        if tvdb_api_key:
            fetches += [fetch_tvdb_season(sn) for sn in needed_seasons]
        await asyncio.gather(*fetches)

    def apply_episode_data(media: Media, ep: dict) -> None:
        media.show_id = show.id
        media.tmdb_id = ep.get("id") or media.tmdb_id
        media.title = ep.get("name") or media.title
        media.overview = ep.get("overview")
        media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
        media.release_date = ep.get("air_date")
        media.tmdb_rating = ep.get("vote_average")
        media.runtime = ep.get("runtime") or media.runtime  # see #169
        media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

    async def apply_tvdb_episode_data(media: Media, raw_ep: dict) -> None:
        media.show_id = show.id
        await enrich_episode_from_tvdb(media, tvdb_client.format_episode(raw_ep))

    async def apply_best_available(media: Media) -> Media:
        if media.season_number is None:
            return media
        ep = season_data.get(media.season_number, {}).get(media.episode_number)
        if ep:
            return await apply_media_change_safely(
                db, media, lambda media=media, ep=ep: apply_episode_data(media, ep)
            )
        # media.season_number/episode_number are only safe to reuse as TVDB
        # query keys when they're already confirmed TVDB-native (this row was
        # created via the TVDB fallback before). For an episode that was
        # successfully enriched from TMDB, these numbers are TMDB-canonical -
        # a TEMPORARY TMDB failure for its season this run (unrelated to real
        # TVDB/TMDB divergence) would otherwise silently overwrite it with a
        # DIFFERENT, wrong TVDB episode's data instead of just leaving it
        # untouched (see #186 follow-up - this is the same mistake as
        # get_episode_detail's, but persisted instead of just displayed).
        if is_unmapped_tvdb_episode(media):
            tvdb_ep = tvdb_season_data.get(media.season_number, {}).get(media.episode_number)
            if tvdb_ep:
                return await apply_media_change_safely(
                    db, media, lambda media=media, tvdb_ep=tvdb_ep: apply_tvdb_episode_data(media, tvdb_ep)
                )
        return media

    # #581: on a TMDB-canonical show, drop unreferenced TVDB-sourced / bare
    # episode rows TMDB confirms don't exist (ghosts from a TVDB fallback).
    ghost_ids: set[int] = set()
    if show.tmdb_id is not None and show.canonical_source != "tvdb":
        candidates = []
        for media in episodes:
            if media.season_number is None or media.episode_number is None:
                continue
            if not is_ghost_candidate(media):
                continue
            absent = (
                (media.season_number in fetched_tmdb_seasons
                 and media.episode_number not in season_data.get(media.season_number, {}))
                or media.season_number not in tmdb_seasons
            )
            if absent:
                candidates.append(media)
        if candidates:
            # #174: a tvdb:* order (any user) or an episode-order mapping makes
            # raw TVDB numbering meaningful - never prune those rows here.
            tvdb_order_in_use = await db.scalar(
                select(UserShowEpisodeOrder.id).where(
                    UserShowEpisodeOrder.series_tmdb_id == show.tmdb_id,
                    or_(
                        UserShowEpisodeOrder.episode_order.like("tvdb:%"),
                        UserShowEpisodeOrder.episode_order == "tvdb",
                    ),
                ).limit(1)
            )
            if tvdb_order_in_use is not None:
                candidates = []
        if candidates:
            mappings = (await db.execute(
                select(
                    EpisodeOrderMapping.tvdb_id,
                    EpisodeOrderMapping.tvdb_season_number,
                    EpisodeOrderMapping.tvdb_episode_number,
                ).where(EpisodeOrderMapping.series_tmdb_id == show.tmdb_id)
            )).all()
            mapped_ids = {r[0] for r in mappings}
            mapped_positions = {(r[1], r[2]) for r in mappings}
            candidates = [
                m for m in candidates
                if (m.tvdb_id is None or m.tvdb_id not in mapped_ids)
                and (m.season_number, m.episode_number) not in mapped_positions
            ]
        if candidates:
            ghost_ids = await unreferenced_media_ids(db, [m.id for m in candidates])
            if ghost_ids:
                await db.execute(delete(Media).where(Media.id.in_(ghost_ids)))

    episode_ids: list[int] = []
    for media in episodes:
        if media.id in ghost_ids:
            continue
        media = await apply_best_available(media)
        episode_ids.append(media.id)

    # Adopt orphans whose (season, episode) has exactly one candidate in this show's TMDB/TVDB data
    orphan_ids: list[int] = []
    for media in orphans:
        if media.episode_number is not None:
            media = await apply_best_available(media)
        orphan_ids.append(media.id)

    all_media_ids = episode_ids + orphan_ids
    await refresh_technical_data(db, all_media_ids, current_user.id)

    # A show on a TVDB or episode-group order also has a stored mapping and
    # per-order positions, which only cover the episodes that existed when
    # they were built. Refreshing must extend them too, or new episodes keep
    # landing on separate TVDB-numbered rows (#598).
    await refresh_episode_orders_for_show(
        db, show, api_key, await get_user_tvdb_key(db, current_user.id), force_mapping=True,
    )

    await db.commit()
    return {"message": "Metadata refreshed successfully"}


# ── TVDB Show Endpoints ─────────────────────────────────────────────────────


@router.get("/tvdb/{tvdb_id}")
async def get_tvdb_show(
    tvdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw = await tvdb_client.get_series(tvdb_id, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw, language=tvdb_lang)
    cast = tvdb_client.format_cast(raw)

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    tmdb_key_for_show = await get_user_tmdb_key(db, effective_user_id) if series_tmdb_id else None
    show, series_tmdb_id = await _resolve_tvdb_show(db, tvdb_id, show_data, series_tmdb_id, tmdb_key_for_show)

    # Link this Show to its TVDB id (see #101 — mark-as-watched/collect
    # endpoints only ever look shows up by tmdb_id, so without this they can
    # never fall back to TVDB for episodes TMDB doesn't have). Also backfill
    # poster/backdrop/overview from TVDB when TMDB's own entry lacks them —
    # common for a sparsely-listed show. Never overwrite an existing
    # different tvdb_id link (it's unique).
    show_changed = await link_show_ids(db, show, tvdb_id=tvdb_id)
    if not show.poster_path and show_data.get("poster_path"):
        show.poster_path = show_data["poster_path"]
        show_changed = True
    if not show.backdrop_path and show_data.get("backdrop_path"):
        show.backdrop_path = show_data["backdrop_path"]
        show_changed = True
    if not show.overview and show_data.get("overview"):
        show.overview = show_data["overview"]
        show_changed = True
    if show_changed:
        await db.flush()
        await db.commit()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id
        )
    ) if series_tmdb_id else None
    mappings = list(mapping_result.scalars().all()) if mapping_result else []
    tmdb_api_key = await get_user_tmdb_key(db, effective_user_id)
    show_data["seasons"], tmdb_show = await _enrich_tvdb_seasons(
        show_data["seasons"],
        mappings,
        tvdb_api_key=api_key,
        tvdb_language=tvdb_lang,
        series_tmdb_id=series_tmdb_id,
        tmdb_api_key=tmdb_api_key,
        metadata_language=metadata_lang,
    )
    mapping_by_tmdb = {
        (mapping.tmdb_season_number, mapping.tmdb_episode_number): mapping
        for mapping in mappings
    }

    collected_positions: dict[int, set[int]] = {}
    watched_positions: dict[int, set[int]] = {}
    season_ratings: dict[int, float] = {}
    season_list_membership: dict[int, list[int]] = {}
    if show:
        local_eps_result = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
            )
        )
        local_eps = list(local_eps_result.scalars().all())
        local_media_ids = [episode.id for episode in local_eps]
        collected_ids: set[int] = set()
        watched_ids: set[int] = set()
        if local_media_ids:
            collected_result = await db.execute(
                select(Collection.media_id).where(
                    Collection.user_id == effective_user_id,
                    Collection.media_id.in_(local_media_ids),
                )
            )
            collected_ids = {row[0] for row in collected_result.all()}

            active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
            if active_rewatch:
                watched_result = await db.execute(
                    select(RewatchProgress.media_id).where(
                        RewatchProgress.rewatch_id == active_rewatch.id,
                        RewatchProgress.media_id.in_(local_media_ids),
                    )
                )
            else:
                watched_result = await db.execute(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == effective_user_id,
                        WatchEvent.media_id.in_(local_media_ids),
                    )
                )
            watched_ids = {row[0] for row in watched_result.all()}

        for episode in local_eps:
            mapping = mapping_by_tmdb.get(
                (episode.season_number, episode.episode_number)
            )
            if mapping:
                target_season = mapping.tvdb_season_number
                target_episode = mapping.tvdb_episode_number
            else:
                # No mapping for this specific episode — fall back to its own
                # TMDB position rather than dropping it from the counts entirely.
                target_season = episode.season_number
                target_episode = episode.episode_number
            if target_season is None or target_episode is None:
                continue
            if episode.id in collected_ids:
                collected_positions.setdefault(target_season, set()).add(target_episode)
            if episode.id in watched_ids:
                watched_positions.setdefault(target_season, set()).add(target_episode)

        if series_tmdb_id or tvdb_id:
            # A TVDB-only show's series row has no tmdb_id, only its tvdb_id.
            show_media = await find_media(db, MediaType.series, tmdb_id=series_tmdb_id, tvdb_id=tvdb_id)
            if show_media:
                rating_result = await db.execute(
                    select(Rating.season_number, Rating.rating).where(
                        Rating.user_id == effective_user_id,
                        Rating.media_id == show_media.id,
                        Rating.episode_order.in_(("tvdb:official", "tvdb")),  # "tvdb" = pre-#174 spelling
                        Rating.season_number.isnot(None),
                    )
                )
                season_ratings = dict(rating_result.all())

                user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
                user_list_ids = [r[0] for r in user_lists_q.all()]
                if user_list_ids:
                    season_lists_q = await db.execute(
                        select(ListItem.season_number, ListItem.list_id).where(
                            ListItem.media_id == show_media.id,
                            ListItem.season_number.isnot(None),
                            ListItem.list_id.in_(user_list_ids),
                        )
                    )
                    for sn_, list_id in season_lists_q.all():
                        season_list_membership.setdefault(sn_, []).append(list_id)

    season_states: dict = {}
    season_ep_counts = {
        season["season_number"]: season.get("episode_count", 0)
        for season in show_data["seasons"]
    }
    # Count aired episodes only (like the TMDB show page), so a season with
    # future episodes can still reach 100%. Best effort: the episode list is
    # cached, and a failed fetch just keeps the full episode_count.
    try:
        _today_str = date.today().isoformat()
        _aired_by_season: dict[int, int] = {}
        for _raw_ep in await tvdb_client.get_series_episodes(tvdb_id, None, api_key, language=tvdb_lang):
            _aired = _raw_ep.get("aired")
            if _aired and _aired <= _today_str:
                _sn = _raw_ep.get("seasonNumber")
                _aired_by_season[_sn] = _aired_by_season.get(_sn, 0) + 1
        for _sn, _count in _aired_by_season.items():
            if _sn in season_ep_counts:
                season_ep_counts[_sn] = _count
    except Exception:
        pass
    for season_number_value in set(
        list(season_ep_counts)
        + list(collected_positions)
        + list(watched_positions)
    ):
        collected = len(collected_positions.get(season_number_value, set()))
        watched = len(watched_positions.get(season_number_value, set()))
        total = season_ep_counts.get(season_number_value, 0)
        effective_total = total if total > 0 else collected
        season_states[season_number_value] = {
            "in_library": collected > 0,
            "collection_pct": min(100, int((collected / effective_total) * 100)) if effective_total > 0 else 0,
            "watched": watched >= effective_total if effective_total > 0 else False,
            "watch_pct": min(100, int((watched / effective_total) * 100)) if effective_total > 0 else 0,
            "watch_started": watched > 0,
            "user_rating": season_ratings.get(season_number_value),
            "in_lists": season_list_membership.get(season_number_value, []),
        }

    in_library = bool(season_states and any(v["in_library"] for v in season_states.values()))

    # Derive overall watched / collection_pct from season states (skip season 0 specials)
    lib_seasons = [v for sn, v in season_states.items() if sn != 0 and v["in_library"]]
    watched_overall = bool(lib_seasons) and all(v["watched"] for v in lib_seasons)
    total_pct = sum(v["collection_pct"] for sn, v in season_states.items() if sn != 0)
    non_special_seasons = len([sn for sn in season_states if sn != 0])
    collection_pct = int(total_pct / non_special_seasons) if non_special_seasons else 0
    total_watch_pct = sum(v["watch_pct"] for sn, v in season_states.items() if sn != 0)
    watch_pct = int(total_watch_pct / non_special_seasons) if non_special_seasons else 0
    watch_started = any(v["watch_started"] for sn, v in season_states.items() if sn != 0)

    # Sonarr state
    gs = await _get_global_settings(db)
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == effective_user_id))
    settings = settings_q.scalar_one_or_none()
    sonarr_cfg = _effective_sonarr(settings, gs)
    is_monitored = False
    request_enabled = sonarr_cfg is not None
    if sonarr_cfg:
        try:
            import httpx as _httpx
            url = sonarr_cfg.sonarr_url.rstrip("/")
            async with _httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(
                    f"{url}/api/v3/series/lookup",
                    params={"apiKey": sonarr_cfg.sonarr_token, "term": f"tvdb:{tvdb_id}"},
                )
                if res.status_code == 200:
                    for entry in res.json():
                        if entry.get("id"):
                            is_monitored = True
                            break
        except Exception:
            pass

    where_to_watch = (
        await get_where_to_watch(
            db,
            effective_user_id,
            series_tmdb_id,
            MediaType.series,
            show=show,
        )
        if show and series_tmdb_id
        else []
    )

    # Prefer TMDB's networks - they carry the id + logo the /network/{id} link
    # needs, and a TVDB-ordered show still has a TMDB counterpart here whenever
    # tmdb_id_cross is set. TVDB's own networks (originalNetwork/latestNetwork, name only) are
    # just the fallback for a show with no TMDB presence at all.
    if tmdb_show.get("networks"):
        networks = [
            {
                "id": n["id"],
                "name": n["name"],
                "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500") if n.get("logo_path") else None,
                "origin_country": n.get("origin_country"),
            }
            for n in tmdb_show["networks"]
        ]
    else:
        networks = [{"id": None, "name": name, "logo_path": None, "origin_country": None}
                    for name in tvdb_client.network_names(raw)]

    rewatch_info = None
    if show:
        active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
        if active_rewatch:
            progress_ids = await get_rewatch_progress_media_ids(db, active_rewatch.id)
            rewatch_info = {
                "started_at": active_rewatch.started_at.isoformat(),
                "watched": len(progress_ids),
                "total": total_aired_episodes(show),
            }

    # Same pattern as get_tvdb_episode - this was previously hardcoded to [],
    # so a TVDB-ordered show's own page never reflected list membership even
    # though adding/removing worked correctly against series_tmdb_id underneath.
    in_lists: list = []
    if series_tmdb_id:
        show_state: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        await enrich_with_state(db, effective_user_id, [show_state])
        in_lists = show_state.get("in_lists", [])
    else:
        # enrich_with_state is tmdb-keyed; a TVDB-only show's series row is
        # found by tvdb_id instead.
        series_media = await find_media(db, MediaType.series, tvdb_id=tvdb_id)
        if series_media:
            in_lists_result = await db.execute(
                select(ListItem.list_id)
                .join(UserList, UserList.id == ListItem.list_id)
                .where(
                    ListItem.media_id == series_media.id,
                    ListItem.season_number.is_(None),
                    UserList.user_id == effective_user_id,
                )
            )
            in_lists = [r[0] for r in in_lists_result.all()]

    # Whole-show rating (season_number NULL); stored against the series row,
    # which for a TVDB-only show is found by tvdb_id.
    show_user_rating = None
    rated_media = await find_media(db, MediaType.series, tmdb_id=series_tmdb_id, tvdb_id=tvdb_id)
    if rated_media:
        show_rating_result = await db.execute(
            select(Rating.rating).where(
                Rating.user_id == effective_user_id,
                Rating.media_id == rated_media.id,
                Rating.season_number.is_(None),
            )
        )
        show_user_rating = show_rating_result.scalar_one_or_none()

    show_watch_stats = (
        await get_watch_stats(db, effective_user_id, show_id=show.id)
        if show
        else WatchStats(0, 0, None)
    )

    return {
        **show_data,
        "id": show.id if show else None,
        "tmdb_id": series_tmdb_id,
        "type": "series",
        "tagline": None,
        "tmdb_rating": tmdb_show.get("vote_average"),
        "imdb_id": show_data.get("imdb_id"),
        "tmdb_id_cross": series_tmdb_id,
        "episode_order": "tvdb",
        "adult": False,
        "in_library": in_library,
        "watched": watched_overall,
        "rewatch": rewatch_info,
        "dropped": bool(show and settings and show.id in set(settings.dropped_shows or [])),
        "in_lists": in_lists,
        "collection_pct": collection_pct,
        "watch_pct": watch_pct,
        "watch_started": watch_started,
        "is_monitored": is_monitored,
        "request_enabled": request_enabled,
        "request_status": None,
        "user_rating": show_user_rating,
        "play_count": show_watch_stats.plays,
        "watch_time_minutes": show_watch_stats.watch_time_minutes,
        "last_watched_at": show_watch_stats.last_watched_at,
        "season_states": season_states,
        "seasons": {},
        "seasons_meta": show_data["seasons"],
        "cast": cast,
        # TVDB has no series-level crew - Director/Writer only exist on each
        # episode's own extended data (see get_tvdb_episode). Kept as an
        # explicit empty list, not an absent key, so the frontend's "hide
        # the Crew tab when empty" check works the same as everywhere else.
        "crew": [],
        "networks": networks,
        "where_to_watch": where_to_watch,
    }


@router.get("/tvdb/{tvdb_id}/season/{season_number}")
async def get_tvdb_season(
    tvdb_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw_series, raw_episodes = await asyncio.gather(
            tvdb_client.get_series(tvdb_id, api_key),
            tvdb_client.get_series_episodes(tvdb_id, season_number, api_key, language=tvdb_lang),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw_series, language=tvdb_lang)
    eps = [tvdb_client.format_episode(e) for e in raw_episodes]

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    tmdb_key_for_show = await get_user_tmdb_key(db, effective_user_id) if series_tmdb_id else None
    show, series_tmdb_id = await _resolve_tvdb_show(db, tvdb_id, show_data, series_tmdb_id, tmdb_key_for_show)

    # Link this Show to its TVDB id (see #101 — mark-as-watched/collect
    # endpoints only ever look shows up by tmdb_id, so without this they can
    # never fall back to TVDB for episodes TMDB doesn't have). Also backfill
    # poster/backdrop/overview from TVDB when TMDB's own entry lacks them —
    # common for a sparsely-listed show. Never overwrite an existing
    # different tvdb_id link (it's unique).
    show_changed = await link_show_ids(db, show, tvdb_id=tvdb_id)
    if not show.poster_path and show_data.get("poster_path"):
        show.poster_path = show_data["poster_path"]
        show_changed = True
    if not show.backdrop_path and show_data.get("backdrop_path"):
        show.backdrop_path = show_data["backdrop_path"]
        show_changed = True
    if not show.overview and show_data.get("overview"):
        show.overview = show_data["overview"]
        show_changed = True
    if show_changed:
        await db.flush()
        await db.commit()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            EpisodeOrderMapping.tvdb_season_number == season_number,
        )
    ) if series_tmdb_id else None
    mappings = list(mapping_result.scalars().all()) if mapping_result else []
    base_season_meta = next(
        (
            season
            for season in show_data["seasons"]
            if season["season_number"] == season_number
        ),
        {},
    )
    tmdb_api_key = await get_user_tmdb_key(db, effective_user_id)
    enriched_seasons, _ = await _enrich_tvdb_seasons(
        [base_season_meta] if base_season_meta else [],
        mappings,
        tvdb_api_key=api_key,
        tvdb_language=tvdb_lang,
        series_tmdb_id=series_tmdb_id,
        tmdb_api_key=tmdb_api_key,
        metadata_language=metadata_lang,
    )
    season_meta = enriched_seasons[0] if enriched_seasons else base_season_meta
    show_data["seasons"] = [
        season_meta if season["season_number"] == season_number else season
        for season in show_data["seasons"]
    ]
    mapping_by_tvdb_id = {mapping.tvdb_id: mapping for mapping in mappings}
    mapping_by_position = {
        (mapping.tvdb_season_number, mapping.tvdb_episode_number): mapping
        for mapping in mappings
    }

    local_ep_map: dict[tuple[int, int], Media] = {}
    if show:
        ep_result = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
            )
        )
        local_eps = list(ep_result.scalars().all())
        local_ep_map = {
            (episode.season_number, episode.episode_number): episode
            for episode in local_eps
            if episode.season_number is not None and episode.episode_number is not None
        }

    mapped_rows: list[tuple[dict, EpisodeOrderMapping | None, Media | None, bool]] = []
    created_any = False
    for episode in eps:
        unmatched_ep = False
        mapping = mapping_by_tvdb_id.get(episode.get("tvdb_id"))
        if not mapping:
            mapping = mapping_by_position.get(
                (season_number, episode.get("episode_number"))
            )
        if mapping:
            local_episode = local_ep_map.get(
                (mapping.tmdb_season_number, mapping.tmdb_episode_number)
            )
        else:
            # No mapping for this specific TVDB episode — fall back to matching
            # by raw position rather than reporting it as missing from the library.
            local_episode = local_ep_map.get(
                (season_number, episode.get("episode_number"))
            )
            ep_num = episode.get("episode_number")
            if not local_episode and ep_num is not None:
                if show.tmdb_id and tmdb_season_covers(show.tmdb_data, season_number, ep_num):
                    # TMDB plausibly has this episode too, just not matched
                    # yet — don't guess; point at "Refresh Metadata" instead.
                    unmatched_ep = True
                else:
                    # Confidently absent from TMDB (see #101) — create/enrich
                    # now so this listing (and mark-as-watched from it) is
                    # accurate immediately, not just after visiting the
                    # episode's own detail page.
                    local_episode = Media(
                        media_type=MediaType.episode,
                        show_id=show.id,
                        season_number=season_number,
                        episode_number=ep_num,
                    )
                    # tmdb_id isn't known until enrich_episode_from_tvdb resolves
                    # it, so this can't go through create_media_safely up front -
                    # flushed explicitly here instead, inside a savepoint, so a
                    # conflict with a concurrently-created row for this exact
                    # episode is caught right here rather than at the batched
                    # commit below.
                    await enrich_episode_from_tvdb(local_episode, episode)
                    try:
                        async with db.begin_nested():
                            db.add(local_episode)
                            await db.flush()
                    except IntegrityError:
                        existing_result = await db.execute(
                            select(Media)
                            .where(Media.tvdb_id == local_episode.tvdb_id, Media.media_type == MediaType.episode)
                            .order_by(Media.id)
                        )
                        existing = existing_result.scalars().first()
                        if not existing:
                            raise
                        local_episode = existing
                    local_ep_map[(season_number, ep_num)] = local_episode
                    created_any = True
        mapped_rows.append((episode, mapping, local_episode, unmatched_ep))

    if created_any:
        await db.commit()

    local_media_ids = list({
        local_episode.id
        for _, _, local_episode, _ in mapped_rows
        if local_episode
    })
    season_watch_stats = await get_watch_stats(db, effective_user_id, media_ids=local_media_ids)
    watched_ep_ids: set[int] = set()
    last_watched_at: dict[int, str] = {}
    collected_ep_ids: set[int] = set()
    episode_ratings: dict[int, float] = {}
    if local_media_ids:
        active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
        if active_rewatch:
            watched_q = await db.execute(
                select(RewatchProgress.media_id)
                .where(
                    RewatchProgress.rewatch_id == active_rewatch.id,
                    RewatchProgress.media_id.in_(local_media_ids),
                )
                .distinct()
            )
        else:
            watched_q = await db.execute(
                select(WatchEvent.media_id)
                .where(
                    WatchEvent.user_id == effective_user_id,
                    WatchEvent.media_id.in_(local_media_ids),
                )
                .distinct()
            )
        watched_ep_ids = {row[0] for row in watched_q.all()}
        last_watched_at = await _last_watched_by_media(db, effective_user_id, local_media_ids)
        collected_q = await db.execute(
            select(Collection.media_id)
            .where(
                Collection.user_id == effective_user_id,
                Collection.media_id.in_(local_media_ids),
            )
            .distinct()
        )
        collected_ep_ids = {row[0] for row in collected_q.all()}
        episode_ratings_q = await db.execute(
            select(Rating.media_id, Rating.rating).where(
                Rating.user_id == effective_user_id,
                Rating.media_id.in_(local_media_ids),
                Rating.season_number.is_(None),
            )
        )
        episode_ratings = dict(episode_ratings_q.all())

    season_user_rating = None
    season_in_lists: list[int] = []
    if series_tmdb_id or tvdb_id:
        # A TVDB-only show's series row has no tmdb_id, only its tvdb_id.
        show_media = await find_media(db, MediaType.series, tmdb_id=series_tmdb_id, tvdb_id=tvdb_id)
        if show_media:
            season_rating_result = await db.execute(
                select(Rating.rating).where(
                    Rating.user_id == effective_user_id,
                    Rating.media_id == show_media.id,
                    Rating.season_number == season_number,
                    Rating.episode_order.in_(("tvdb:official", "tvdb")),  # "tvdb" = pre-#174 spelling
                )
            )
            season_user_rating = season_rating_result.scalar_one_or_none()

            season_lists_result = await db.execute(
                select(ListItem.list_id)
                .join(UserList, UserList.id == ListItem.list_id)
                .where(
                    ListItem.media_id == show_media.id,
                    ListItem.season_number == season_number,
                    UserList.user_id == effective_user_id,
                )
            )
            season_in_lists = [r[0] for r in season_lists_result.all()]

    # Batched list membership per episode - same pattern as the TMDB-native
    # season endpoint above (episode_in_lists). Previously hardcoded to [] for
    # every episode here, so a TVDB-ordered show's season page never reflected
    # list membership even though adding/removing worked correctly underneath.
    ep_resolved_tmdb_ids = [
        (mapping.tmdb_episode_id if mapping else (local_episode.tmdb_id if local_episode else None))
        for _episode, mapping, local_episode, _unmatched_ep in mapped_rows
    ]
    # Keyed on the local Media id, not tmdb_id - a TVDB-only episode has no
    # tmdb_id at all (migration tvdb1st), and list items reference media.id.
    tvdb_episode_in_lists: dict[int, list[int]] = {}
    _present_local_ids = [local_episode.id for _e, _m, local_episode, _u in mapped_rows if local_episode]
    if _present_local_ids:
        user_lists_q = await db.execute(select(UserList.id).where(UserList.user_id == effective_user_id))
        user_list_ids = [r[0] for r in user_lists_q.all()]
        if user_list_ids:
            ep_lists_q = await db.execute(
                select(ListItem.media_id, ListItem.list_id)
                .where(
                    ListItem.media_id.in_(_present_local_ids),
                    ListItem.list_id.in_(user_list_ids),
                )
                .distinct()
            )
            for ep_media_id, list_id in ep_lists_q.all():
                tvdb_episode_in_lists.setdefault(ep_media_id, []).append(list_id)

    enriched_eps = []
    for (episode, mapping, local_episode, unmatched_ep), ep_tmdb_id in zip(mapped_rows, ep_resolved_tmdb_ids):
        enriched_eps.append({
            **episode,
            "id": local_episode.id if local_episode else None,
            "tmdb_id": ep_tmdb_id,
            "tvdb_id": (local_episode.tvdb_id if local_episode and local_episode.tvdb_id else episode.get("tvdb_id")),
            "show_tmdb_id": series_tmdb_id,
            "tmdb_season_number": mapping.tmdb_season_number if mapping else season_number,
            "tmdb_episode_number": mapping.tmdb_episode_number if mapping else episode.get("episode_number"),
            "unmatched": unmatched_ep,
            "in_library": local_episode.id in collected_ep_ids if local_episode else False,
            "watched": local_episode.id in watched_ep_ids if local_episode else False,
            "last_watched_at": last_watched_at.get(local_episode.id) if local_episode and local_episode.id in watched_ep_ids else None,
            "user_rating": episode_ratings.get(local_episode.id) if local_episode else None,
            "in_lists": tvdb_episode_in_lists.get(local_episode.id, []) if local_episode else [],
        })

    # Percentages count aired episodes only, like the TMDB season endpoint - a
    # season with a few future episodes must still be able to reach 100%.
    today_str = date.today().isoformat()
    aired_eps = sum(1 for e in eps if e.get("air_date") and e["air_date"] <= today_str)
    total_eps = aired_eps if aired_eps > 0 else len(eps)
    season_in_library = bool(collected_ep_ids)
    season_collection_pct = min(100, int((len(collected_ep_ids) / total_eps) * 100)) if total_eps else 0
    season_watched = total_eps > 0 and len(watched_ep_ids) >= total_eps
    season_watch_pct = min(100, int((len(watched_ep_ids) / total_eps) * 100)) if total_eps else 0
    season_watch_started = len(watched_ep_ids) > 0

    return {
        "tvdb_id": tvdb_id,
        "season_number": season_number,
        "name": season_meta.get("name") or f"Season {season_number}",
        "overview": season_meta.get("overview"),
        "tmdb_rating": season_meta.get("tmdb_rating"),
        "poster_path": season_meta.get("poster_path"),
        "backdrop_path": show_data["backdrop_path"],
        "air_date": season_meta.get("air_date"),
        "episodes": enriched_eps,
        "season_in_library": season_in_library,
        "season_watched": season_watched,
        "season_watch_pct": season_watch_pct,
        "season_watch_started": season_watch_started,
        "season_collection_pct": season_collection_pct,
        "season_user_rating": season_user_rating,
        "play_count": season_watch_stats.plays,
        "watch_time_minutes": season_watch_stats.watch_time_minutes,
        "last_watched_at": season_watch_stats.last_watched_at,
        "season_in_lists": season_in_lists,
        "show_in_library": show is not None,
        "show": {
            "id": show.id if show else None,
            "tvdb_id": tvdb_id,
            "tmdb_id": series_tmdb_id,
            "episode_order": "tvdb",
            "title": show_data["title"],
            "poster_path": show_data["poster_path"],
            "backdrop_path": show_data["backdrop_path"],
            "seasons_meta": show_data["seasons"],
        },
    }


@router.get("/tvdb/{tvdb_id}/season/{season_number}/episode/{episode_number}")
async def get_tvdb_episode(
    tvdb_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    if current_user is None:
        await require_anon_nav_allowed(db)
    effective_user_id = current_user.id if current_user else ANON_USER_ID

    api_key = await get_user_tvdb_key(db, effective_user_id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, effective_user_id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw_series, raw_episodes = await asyncio.gather(
            tvdb_client.get_series(tvdb_id, api_key),
            tvdb_client.get_series_episodes(tvdb_id, season_number, api_key, language=tvdb_lang),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw_series, language=tvdb_lang)
    eps = [tvdb_client.format_episode(e) for e in raw_episodes]
    ep_data = next((e for e in eps if e.get("episode_number") == episode_number), None)
    if not ep_data:
        raise HTTPException(status_code=404, detail="Episode not found")

    # Cast/crew live on the episode's own extended data, not the series'
    # (see core/tvdb.py's format_crew docstring) - fetched separately since
    # ep_data['tvdb_id'] is only known once the episode above is resolved.
    # Falls back to the series-level (actors-only) cast on any failure rather
    # than failing the whole page for a secondary section.
    raw_episode: dict = {}
    if ep_data.get("tvdb_id"):
        try:
            raw_episode = await tvdb_client.get_episode(ep_data["tvdb_id"], api_key)
        except Exception:
            raw_episode = {}

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    tmdb_key_for_show = await get_user_tmdb_key(db, effective_user_id) if series_tmdb_id else None
    show, series_tmdb_id = await _resolve_tvdb_show(db, tvdb_id, show_data, series_tmdb_id, tmdb_key_for_show)

    # Link this Show to its TVDB id (found-via-tmdb_id and _find_or_create_show
    # both leave it unset) so mark-as-watched/collect endpoints — which only
    # ever look shows up by tmdb_id — can still fall back to TVDB for episodes
    # TMDB doesn't have (see #101). Also backfill poster/backdrop/overview
    # from TVDB when TMDB's own entry lacks them — common for a sparsely-
    # listed show. Never overwrite an existing different tvdb_id link.
    show_changed = await link_show_ids(db, show, tvdb_id=tvdb_id)
    if not show.poster_path and show_data.get("poster_path"):
        show.poster_path = show_data["poster_path"]
        show_changed = True
    if not show.backdrop_path and show_data.get("backdrop_path"):
        show.backdrop_path = show_data["backdrop_path"]
        show_changed = True
    if not show.overview and show_data.get("overview"):
        show.overview = show_data["overview"]
        show_changed = True
    if show_changed:
        await db.flush()
        await db.commit()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            or_(
                EpisodeOrderMapping.tvdb_id == ep_data.get("tvdb_id"),
                and_(
                    EpisodeOrderMapping.tvdb_season_number == season_number,
                    EpisodeOrderMapping.tvdb_episode_number == episode_number,
                ),
            ),
        )
    ) if series_tmdb_id else None
    mapping = mapping_result.scalars().first() if mapping_result else None

    # No computed mapping — figure out whether this episode is confidently
    # absent from TMDB (safe to enrich straight from TVDB and track locally)
    # or merely unmapped-but-maybe-present (ambiguous; don't guess numbers).
    unmatched = False
    if mapping:
        canonical_season = mapping.tmdb_season_number
        canonical_episode = mapping.tmdb_episode_number
    else:
        if show.tmdb_id and tmdb_season_covers(show.tmdb_data, season_number, episode_number):
            # TMDB plausibly has this episode too, just not matched yet — don't
            # guess; the frontend points the user at the "refresh"/match action.
            # (show.tmdb_id gates this: without it there's no real TMDB show to
            # check against — show.tmdb_data may just be cached TVDB season
            # data from the bare-show-creation branch above, which would
            # trivially "cover" every TVDB episode and defeat this check.)
            canonical_season = season_number
            canonical_episode = episode_number
            unmatched = True
        else:
            # Confidently absent from TMDB (issue #101's exact scenario) —
            # create/enrich a local Media row keyed by the raw TVDB numbers so
            # it can be watched/rated/collected like any other episode.
            new_ep_q = await db.execute(
                select(Media).where(
                    Media.show_id == show.id,
                    Media.media_type == MediaType.episode,
                    Media.season_number == season_number,
                    Media.episode_number == episode_number,
                )
            )
            new_ep = new_ep_q.scalars().first()
            if not new_ep:
                new_ep = Media(
                    media_type=MediaType.episode,
                    show_id=show.id,
                    season_number=season_number,
                    episode_number=episode_number,
                )
                # tmdb_id isn't known until enrich_episode_from_tvdb resolves
                # it, so this can't go through create_media_safely up front -
                # flushed explicitly here instead, inside a savepoint, so a
                # conflict with a concurrently-created row for this exact
                # episode is caught right here instead of crashing db.commit().
                await enrich_episode_from_tvdb(new_ep, ep_data)
                try:
                    async with db.begin_nested():
                        db.add(new_ep)
                        await db.flush()
                except IntegrityError:
                    existing_result = await db.execute(
                        select(Media)
                        .where(Media.tvdb_id == new_ep.tvdb_id, Media.media_type == MediaType.episode)
                        .order_by(Media.id)
                    )
                    existing = existing_result.scalars().first()
                    if not existing:
                        raise
                    new_ep = existing
                await db.commit()
            canonical_season = season_number
            canonical_episode = episode_number

    in_library = False
    watched = False
    user_rating = None
    local_ep_id = None
    local_ep = None
    library_info = None
    play_count = 0
    watch_time_minutes = 0

    if show and not unmatched:
        local_ep_q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == canonical_season,
                Media.episode_number == canonical_episode,
            )
        )
        local_ep = local_ep_q.scalars().first()
        if local_ep:
            local_ep_id = local_ep.id
            coll_q = await db.execute(
                select(func.count()).select_from(Collection).where(
                    Collection.media_id == local_ep.id,
                    Collection.user_id == effective_user_id,
                )
            )
            in_library = coll_q.scalar_one() > 0
            active_rewatch = await get_active_rewatch(db, effective_user_id, show.id)
            if active_rewatch:
                watched_q = await db.execute(
                    select(func.count()).select_from(RewatchProgress).where(
                        RewatchProgress.media_id == local_ep.id,
                        RewatchProgress.rewatch_id == active_rewatch.id,
                    )
                )
            else:
                watched_q = await db.execute(
                    select(func.count()).select_from(WatchEvent).where(
                        WatchEvent.media_id == local_ep.id,
                        WatchEvent.user_id == effective_user_id,
                    )
                )
            play_count = watched_q.scalar_one()
            watched = play_count > 0
            watch_time_minutes = (await get_watch_stats(
                db, effective_user_id, media_ids=[local_ep.id]
            )).watch_time_minutes
            rating_q = await db.execute(
                select(Rating.rating).where(
                    Rating.media_id == local_ep.id,
                    Rating.user_id == effective_user_id,
                    Rating.season_number.is_(None),
                )
            )
            user_rating = rating_q.scalar_one_or_none()

            if in_library:
                coll_file_q = await db.execute(
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(
                        Collection.media_id == local_ep.id,
                        Collection.user_id == effective_user_id,
                    )
                    # Rows from sources with no file details (Nuvio, Stremio) carry no
                    # quality at all, so keep them behind real files or the badge blanks out.
                    .order_by(CollectionFile.resolution.is_(None).asc(), CollectionFile.added_at.desc())
                )
                coll_file = coll_file_q.scalars().first()
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

    # Series-level extended data only ever lists actors (peopleType), never
    # crew - keep using it for cast. Crew (Director/Writer) only exists on
    # the episode's own extended data (raw_episode, fetched above), which in
    # turn never lists series-regular actors - each is the only source for
    # its own field, not an either/or fallback.
    cast = tvdb_client.format_cast(raw_series)
    crew = tvdb_client.format_crew(raw_episode) if raw_episode else []
    season_meta = next((s for s in show_data["seasons"] if s["season_number"] == season_number), {})

    resolved_tmdb_id = mapping.tmdb_episode_id if mapping else (
        local_ep.tmdb_id if local_ep else None
    )
    # Same pattern as get_episode_detail's TMDB-native sibling - this was
    # previously hardcoded to [], so a TVDB-ordered show's episode page never
    # reflected list membership even though adding/removing worked correctly
    # against the resolved tmdb_id underneath.
    in_lists: list = []
    if resolved_tmdb_id:
        ep_state: dict = {"tmdb_id": resolved_tmdb_id, "type": "episode"}
        await enrich_with_state(db, effective_user_id, [ep_state])
        in_lists = ep_state.get("in_lists", [])
    elif local_ep_id:
        # TVDB-only episode: no tmdb_id to enrich by, but list items reference
        # the local media id so membership is a direct lookup.
        user_list_rows = await db.execute(
            select(ListItem.list_id)
            .join(UserList, UserList.id == ListItem.list_id)
            .where(ListItem.media_id == local_ep_id, UserList.user_id == effective_user_id)
            .distinct()
        )
        in_lists = [r[0] for r in user_list_rows.all()]

    return {
        **ep_data,
        "id": local_ep_id,
        "tmdb_id": resolved_tmdb_id,
        "tvdb_id": (local_ep.tvdb_id if local_ep and local_ep.tvdb_id else ep_data.get("tvdb_id")),
        "show_tmdb_id": series_tmdb_id,
        "tmdb_season_number": canonical_season,
        "tmdb_episode_number": canonical_episode,
        "unmatched": unmatched,
        "in_library": in_library,
        "watched": watched,
        "user_rating": user_rating,
        "play_count": play_count,
        "watch_time_minutes": watch_time_minutes,
        "in_lists": in_lists,
        "library": library_info,
        "cast": cast,
        "crew": crew,
        "episodes": [{"episode_number": e["episode_number"], "name": e["name"]} for e in eps],
        "show": {
            "id": show.id if show else None,
            "tvdb_id": tvdb_id,
            "tmdb_id": series_tmdb_id,
            "episode_order": "tvdb",
            "title": show_data["title"],
            "poster_path": show_data["poster_path"],
            "backdrop_path": show_data["backdrop_path"],
        },
        "season": {
            "name": season_meta.get("name") or f"Season {season_number}",
            "season_number": season_number,
            "poster_path": season_meta.get("poster_path"),
        },
    }


@router.post("/tvdb/{tvdb_id}/refresh")
async def refresh_tvdb_show_metadata(
    tvdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    show_result = await db.execute(select(ShowModel).where(ShowModel.tvdb_id == tvdb_id))
    show = show_result.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found in local library")

    try:
        # cache_ttl=None: this is the user explicitly asking for fresh data -
        # see the matching comment on refresh_show_metadata's tmdb.get_show call.
        raw = await tvdb_client.get_series(tvdb_id, api_key, cache_ttl=None)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    metadata_lang = await get_user_metadata_language(db, current_user.id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    if show.tmdb_id:
        tmdb_api_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_api_key):
            raise HTTPException(status_code=400, detail="TMDB API key not configured")
        try:
            mapping = await ensure_episode_order_mapping(
                db,
                show.tmdb_id,
                tmdb_api_key,
                api_key,
                force=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Episode mapping failed: {exc}")
        # The mapping was just rebuilt; bring the stored order positions and
        # any TVDB-numbered episode rows in line with it (#598).
        await refresh_episode_orders_for_show(
            db, show, tmdb_api_key, api_key, force_mapping=False,
        )
        await db.commit()
        return {
            "message": "Episode mapping refreshed successfully",
            "mapping": mapping,
        }

    show_fmt = tvdb_client.format_series(raw, language=tvdb_lang)
    show.title = show_fmt["title"] or show.title
    show.original_title = show_fmt.get("original_title")
    show.overview = show_fmt.get("overview")
    show.poster_path = show_fmt.get("poster_path")
    show.backdrop_path = show_fmt.get("backdrop_path")
    show.status = show_fmt.get("status")
    show.first_air_date = show_fmt.get("first_air_date")
    show.last_air_date = show_fmt.get("last_air_date")
    show.tmdb_data = {
        **(show.tmdb_data or {}),
        "seasons": show_fmt.get("seasons", []),
        "genres": show_fmt.get("genres", []),
        "source": "tvdb",
    }
    await db.commit()
    return {"message": "Metadata refreshed successfully"}
