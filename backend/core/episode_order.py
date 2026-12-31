import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import date

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core import tmdb, tvdb
from models.base import MediaType
from models.collection import Collection, CollectionFile
from models.comments import Comment
from models.episode_order import EpisodeOrderMapping, UserShowEpisodeOrder, ShowEpisodePosition
from models.show import Show as ShowModel
from models.events import WatchEvent
from models.lists import ListItem
from models.media import Media
from models.playback_progress import PlaybackProgress
from models.global_settings import GlobalSettings
from models.ratings import Rating
from models.rewatch import RewatchProgress
from models.show import Show
from models.users import UserSettings

logger = logging.getLogger(__name__)


_VALID_ORDERS = {"tmdb", "tvdb"}


def _normalise_title(value: str | None) -> str:
    text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _date_distance(left: str | None, right: str | None) -> int | None:
    if not left or not right:
        return None
    try:
        return abs((date.fromisoformat(left) - date.fromisoformat(right)).days)
    except ValueError:
        return None


_MIN_PREFIX_MATCH_LENGTH = 4


def _titles_match(tmdb_title: str, tvdb_title: str, air_date_distance: int | None) -> bool:
    """Whether a TMDB and a TVDB episode title (both already normalised) name
    the same episode, given how far apart their air dates are.

    Distinctive equal titles can bridge broadcast-date drift; the caller
    accepts only a single candidate. Generic titles and suffix matches still
    need the existing date guard to avoid confusing unrelated episodes.
    """
    if not tmdb_title or not tvdb_title:
        return False
    generic = tmdb_title in {"pilot", "special", "specials", "episode", "part"} or bool(
        re.fullmatch(r"(?:episode|ep|part|chapter|special)(?:[0-9]+|[ivxlcdm]+)", tmdb_title)
    )
    if tmdb_title == tvdb_title and not generic:
        return True
    if air_date_distance is not None and air_date_distance > 1:
        return False
    if tmdb_title == tvdb_title:
        return True
    if air_date_distance is None:
        return False
    shorter, longer = sorted((tmdb_title, tvdb_title), key=len)
    return len(shorter) >= _MIN_PREFIX_MATCH_LENGTH and longer.endswith(shorter)


# ── Order keys (#174) ────────────────────────────────────────────────────────
#
# An "order key" identifies one ordering of a show's episodes:
#   "tmdb:aired"          the default aired order; identity, never materialised
#   "tvdb:official"       TVDB aired order (was the legacy "tvdb")
#   "tvdb:dvd" | "tvdb:absolute" | "tvdb:alternate" | "tvdb:regional"
#   "tvdb:type:<id>"      a numbered custom / streaming TVDB season type
#   "tmdb:group:<id>"     a TMDB episode group (DVD, Story Arc, Production, ...)

ORDER_AIRED = "tmdb:aired"
_TVDB_NAMED_TYPES = {"official", "dvd", "absolute", "alternate", "regional"}


def normalize_order_key(value: str | None) -> str:
    """Map any stored/legacy value onto a canonical order key. `None`, `""`,
    `"tmdb"` and `"tmdb:aired"` all mean aired order; the pre-#174 `"tvdb"`
    means `"tvdb:official"`."""
    if not value or value in ("tmdb", "tmdb:aired"):
        return ORDER_AIRED
    if value == "tvdb":
        return "tvdb:official"
    return value


def season_rating_order_values(key: str | None) -> list[str]:
    """Non-NULL `Rating.episode_order` values a season rating made under `key`
    may be stored with. Aired order is stored as NULL, which callers match with
    IS NULL, so it yields an empty list. The pre-#174 `"tvdb"` spelling still
    exists in old rows and means `"tvdb:official"`."""
    normalized = normalize_order_key(key)
    if normalized == ORDER_AIRED:
        return []
    if normalized == "tvdb:official":
        return ["tvdb:official", "tvdb"]
    return [normalized]


def is_aired_order(key: str | None) -> bool:
    return normalize_order_key(key) == ORDER_AIRED


def _tvdb_season_type(order_key: str) -> str:
    """The TVDB `season-type` path segment for a `tvdb:*` order key."""
    rest = order_key.split(":", 1)[1]
    if rest.startswith("type:"):
        return rest.split(":", 1)[1]
    return rest


async def resolve_order_key(db: AsyncSession, user_id: int, series_tmdb_id: int) -> str:
    """The user's chosen order key for a show, or `"tmdb:aired"`."""
    row = await get_episode_order(db, user_id, series_tmdb_id)
    return normalize_order_key(row.episode_order if row else None)


async def get_order_keys_for_series(
    db: AsyncSession, user_id: int, series_tmdb_ids: list[int]
) -> dict[int, str]:
    """Batched `resolve_order_key` for many shows - only non-aired shows appear
    in the result (aired needs no remap). For `enrich_with_state`."""
    if not series_tmdb_ids:
        return {}
    rows = (await db.execute(
        select(UserShowEpisodeOrder).where(
            UserShowEpisodeOrder.user_id == user_id,
            UserShowEpisodeOrder.series_tmdb_id.in_(series_tmdb_ids),
        )
    )).scalars().all()
    out: dict[int, str] = {}
    for r in rows:
        key = normalize_order_key(r.episode_order)
        if not is_aired_order(key):
            out[r.series_tmdb_id] = key
    return out


async def get_positions_for_series(
    db: AsyncSession, pairs: list[tuple[int, str]]
) -> dict[tuple[int, str], dict[tuple[int, int], ShowEpisodePosition]]:
    """For each `(series_tmdb_id, order_key)` pair, a
    `{(canonical_season, canonical_episode): position}` map - the shape
    `_attach_episode_order_fields` needs to turn canonical numbers into display
    numbers. Aired-order pairs are dropped."""
    wanted = {(sid, normalize_order_key(k)) for sid, k in pairs if not is_aired_order(k)}
    if not wanted:
        return {}
    rows = (await db.execute(
        select(ShowEpisodePosition).where(
            ShowEpisodePosition.series_tmdb_id.in_({s for s, _ in wanted}),
            ShowEpisodePosition.order_key.in_({k for _, k in wanted}),
        )
    )).scalars().all()
    out: dict[tuple[int, str], dict[tuple[int, int], ShowEpisodePosition]] = {}
    for r in rows:
        pair = (r.series_tmdb_id, r.order_key)
        if pair not in wanted:
            continue
        out.setdefault(pair, {})[(r.tmdb_season_number, r.tmdb_episode_number)] = r
    return out


async def get_position_maps(
    db: AsyncSession, series_tmdb_id: int, order_key: str
) -> tuple[
    dict[tuple[int, int], ShowEpisodePosition],
    dict[tuple[int, int], ShowEpisodePosition],
]:
    """`(by_canonical, by_display)` position maps for one show+order - the
    single-show read used by the show/season/episode endpoints. Empty for aired
    order."""
    key = normalize_order_key(order_key)
    if is_aired_order(key):
        return {}, {}
    rows = (await db.execute(
        select(ShowEpisodePosition).where(
            ShowEpisodePosition.series_tmdb_id == series_tmdb_id,
            ShowEpisodePosition.order_key == key,
        )
    )).scalars().all()
    by_canonical = {(r.tmdb_season_number, r.tmdb_episode_number): r for r in rows}
    by_display = {(r.display_season, r.display_episode): r for r in rows}
    return by_canonical, by_display


async def canonical_pairs_for_display_season(
    db: AsyncSession, series_tmdb_id: int, order_key: str | None, display_season: int,
    through_episode: int | None = None,
) -> set[tuple[int, int]]:
    """The canonical (season, episode) pairs a non-aired order groups into the
    given *display* season - what a bulk season action (collect/watch a season)
    needs to translate its target. Empty for aired order or an order whose
    positions haven't been built yet. With through_episode, only the pairs up
    to and including that display episode."""
    key = normalize_order_key(order_key)
    if is_aired_order(key):
        return set()
    stmt = select(
        ShowEpisodePosition.tmdb_season_number,
        ShowEpisodePosition.tmdb_episode_number,
    ).where(
        ShowEpisodePosition.series_tmdb_id == series_tmdb_id,
        ShowEpisodePosition.order_key == key,
        ShowEpisodePosition.display_season == display_season,
    )
    if through_episode is not None:
        stmt = stmt.where(ShowEpisodePosition.display_episode <= through_episode)
    rows = (await db.execute(stmt)).all()
    return {(s, e) for s, e in rows}


async def resolve_display_to_canonical(
    db: AsyncSession, series_tmdb_id: int, order_key: str | None,
    display_season: int, display_episode: int,
) -> tuple[int, int] | None:
    """Translate a `(display_season, display_episode)` the user acted on in a
    non-aired view back to the canonical `(tmdb_season, tmdb_episode)` before a
    write touches Media. Aired order is the identity; an unknown position
    returns None (caller decides whether to fall through to raw numbers)."""
    key = normalize_order_key(order_key)
    if is_aired_order(key):
        return (display_season, display_episode)
    r = (await db.execute(
        select(ShowEpisodePosition).where(
            ShowEpisodePosition.series_tmdb_id == series_tmdb_id,
            ShowEpisodePosition.order_key == key,
            ShowEpisodePosition.display_season == display_season,
            ShowEpisodePosition.display_episode == display_episode,
        )
    )).scalar_one_or_none()
    return (r.tmdb_season_number, r.tmdb_episode_number) if r else None


async def list_available_orders(
    db: AsyncSession,
    series_tmdb_id: int,
    show: ShowModel | None,
    tmdb_api_key: str | None,
    tvdb_api_key: str | None,
) -> list[dict]:
    """Every ordering offered for this show: always aired order, plus any TMDB
    episode groups and TVDB season types the providers expose. Never raises -
    a provider failing just trims its section."""
    orders: list[dict] = [{"key": ORDER_AIRED, "label": "Aired Order", "provider": "tmdb"}]

    if tmdb_api_key:
        try:
            data = await tmdb.get_episode_groups(series_tmdb_id, api_key=tmdb_api_key)
            for g in data.get("results") or []:
                if not g.get("id") or (g.get("episode_count") or 0) == 0 or g.get("type") == 1:
                    continue
                label = g.get("name") or tmdb.EPISODE_GROUP_TYPE_LABELS.get(g.get("type"), "Alternate Order")
                orders.append({"key": f"tmdb:group:{g['id']}", "label": label, "provider": "tmdb"})
        except Exception:
            logger.exception("episode-orders: TMDB episode groups failed for %s", series_tmdb_id)

    tvdb_id = getattr(show, "tvdb_id", None) if show else None
    if not tvdb_id and tmdb_api_key:
        try:
            sd = await tmdb.get_show(series_tmdb_id, api_key=tmdb_api_key)
            tvdb_id = (sd.get("external_ids") or {}).get("tvdb_id")
        except Exception:
            tvdb_id = None
    if tvdb_id and tvdb_api_key:
        try:
            raw = await tvdb.get_series(int(tvdb_id), tvdb_api_key)
            seen: set[str] = set()
            for s in raw.get("seasons") or []:
                t = s.get("type") or {}
                slug = t.get("type")
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                if slug == "official":
                    key, label = "tvdb:official", "Aired Order"
                elif slug in _TVDB_NAMED_TYPES:
                    key, label = f"tvdb:{slug}", (t.get("name") or f"TVDB {slug.title()}")
                else:
                    key, label = f"tvdb:type:{t.get('id')}", (t.get("name") or "TVDB Custom Order")
                orders.append({"key": key, "label": label, "provider": "tvdb"})
        except Exception:
            logger.exception("episode-orders: TVDB season types failed for %s", tvdb_id)

    deduped: dict[str, dict] = {}
    for o in orders:
        deduped.setdefault(o["key"], o)
    return list(deduped.values())


async def _order_positions_from_tmdb_group(
    series_tmdb_id: int, order_key: str, tmdb_api_key: str, cache_ttl: float | None,
) -> list[ShowEpisodePosition]:
    group_id = order_key.split(":", 2)[2]
    data = await tmdb.get_episode_group(group_id, api_key=tmdb_api_key, cache_ttl=cache_ttl)
    rows: list[ShowEpisodePosition] = []
    seen_display: set[tuple[int, int]] = set()
    seen_canonical: set[int] = set()
    for display_season, g in enumerate(
        sorted(data.get("groups") or [], key=lambda x: x.get("order", 0)), start=1
    ):
        episodes = sorted(g.get("episodes") or [], key=lambda x: x.get("order", 0))
        for display_episode, ep in enumerate(episodes, start=1):
            eid, s, e = ep.get("id"), ep.get("season_number"), ep.get("episode_number")
            if eid is None or s is None or e is None:
                continue
            if int(eid) in seen_canonical or (display_season, display_episode) in seen_display:
                continue
            seen_canonical.add(int(eid))
            seen_display.add((display_season, display_episode))
            rows.append(ShowEpisodePosition(
                series_tmdb_id=series_tmdb_id, order_key=order_key,
                display_season=display_season, display_episode=display_episode,
                tmdb_episode_id=int(eid),
                tmdb_season_number=int(s), tmdb_episode_number=int(e),
            ))
    return rows


async def _order_positions_from_tvdb_type(
    db: AsyncSession, series_tmdb_id: int, order_key: str, show_tvdb_id: int,
    tmdb_api_key: str, tvdb_api_key: str, cache_ttl: float | None,
    *, force: bool = False,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> list[ShowEpisodePosition]:
    # Every tvdb:* order needs the tvdb-episode-id <-> canonical bridge.
    await ensure_episode_order_mapping(
        db, series_tmdb_id, tmdb_api_key, tvdb_api_key,
        force=force, on_progress=on_progress,
    )
    bridge = {
        m.tvdb_id: m
        for m in (await db.execute(
            select(EpisodeOrderMapping).where(EpisodeOrderMapping.series_tmdb_id == series_tmdb_id)
        )).scalars().all()
    }
    if not bridge:
        raise ValueError("No TMDB<->TVDB episode mapping could be built for this show")

    if order_key == "tvdb:official":
        rows: list[ShowEpisodePosition] = []
        seen_display: set[tuple[int, int]] = set()
        for m in bridge.values():
            key = (m.tvdb_season_number, m.tvdb_episode_number)
            if key in seen_display:
                continue
            seen_display.add(key)
            rows.append(ShowEpisodePosition(
                series_tmdb_id=series_tmdb_id, order_key=order_key,
                display_season=m.tvdb_season_number, display_episode=m.tvdb_episode_number,
                tmdb_episode_id=m.tmdb_episode_id,
                tmdb_season_number=m.tmdb_season_number, tmdb_episode_number=m.tmdb_episode_number,
            ))
        return rows

    season_type = _tvdb_season_type(order_key)
    episodes = await tvdb.get_series_episodes(
        int(show_tvdb_id), None, tvdb_api_key, season_type=season_type, cache_ttl=cache_ttl
    )
    rows = []
    seen_display = set()
    seen_canonical: set[int] = set()
    for ep in episodes:
        tvdb_ep_id = ep.get("id")
        m = bridge.get(int(tvdb_ep_id)) if tvdb_ep_id is not None else None
        if not m:
            continue
        ds = ep.get("seasonNumber")
        de = ep.get("number")
        ds = int(ds) if ds is not None else 1
        if de is None:
            continue
        de = int(de)
        if (ds, de) in seen_display or m.tmdb_episode_id in seen_canonical:
            continue
        seen_display.add((ds, de))
        seen_canonical.add(m.tmdb_episode_id)
        rows.append(ShowEpisodePosition(
            series_tmdb_id=series_tmdb_id, order_key=order_key,
            display_season=ds, display_episode=de,
            tmdb_episode_id=m.tmdb_episode_id,
            tmdb_season_number=m.tmdb_season_number, tmdb_episode_number=m.tmdb_episode_number,
        ))
    return rows


async def build_order_positions(
    db: AsyncSession,
    series_tmdb_id: int,
    order_key: str,
    *,
    show: ShowModel | None = None,
    tmdb_api_key: str | None = None,
    tvdb_api_key: str | None = None,
    force: bool = False,
    rebuild_positions: bool = False,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> dict:
    """(Re)build `show_episode_positions` for one show+order. Delete + reinsert.
    Aired order is a no-op (identity). Raises ValueError if the ordering can't
    be resolved.

    force recomputes everything from fresh provider data, including the
    TMDB<->TVDB mapping. rebuild_positions only ignores the stored positions
    and rebuilds them from the current mapping, which is cheap: use it after
    the mapping has grown (#598)."""
    key = normalize_order_key(order_key)
    if is_aired_order(key):
        return {"order_key": ORDER_AIRED, "positions": 0}

    existing = (await db.execute(
        select(ShowEpisodePosition.id).where(
            ShowEpisodePosition.series_tmdb_id == series_tmdb_id,
            ShowEpisodePosition.order_key == key,
        ).limit(1)
    )).first()
    if existing and not (force or rebuild_positions):
        count = (await db.execute(
            select(func.count(ShowEpisodePosition.id)).where(
                ShowEpisodePosition.series_tmdb_id == series_tmdb_id,
                ShowEpisodePosition.order_key == key,
            )
        )).scalar_one()
        return {"order_key": key, "positions": count, "cached": True}

    cache_ttl = None if force else tmdb.DEFAULT_CACHE_TTL

    if show is None:
        show = (await db.execute(
            select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
        )).scalar_one_or_none()

    if key.startswith("tmdb:group:"):
        if not tmdb_api_key:
            raise ValueError("TMDB API key required")
        rows = await _order_positions_from_tmdb_group(series_tmdb_id, key, tmdb_api_key, cache_ttl)
    elif key.startswith("tvdb:"):
        if not (tmdb_api_key and tvdb_api_key):
            raise ValueError("TMDB and TVDB API keys required")
        show_tvdb_id = show.tvdb_id if show is not None else None
        if not show_tvdb_id:
            # ensure_episode_order_mapping resolves the tvdb id from TMDB itself,
            # but the non-official types also need the show's TVDB id for the
            # type fetch. The id is used directly; it is only persisted on the
            # Show row when no other row already holds it (shows.tvdb_id is
            # unique - a TVDB-only twin of this show may own it, and a blind
            # assignment then blows up the whole request on autoflush).
            sd = await tmdb.get_show(series_tmdb_id, api_key=tmdb_api_key, cache_ttl=cache_ttl)
            resolved = (sd.get("external_ids") or {}).get("tvdb_id")
            if not resolved:
                raise ValueError("TMDB does not expose a TVDB id for this show")
            show_tvdb_id = int(resolved)
            if show is not None:
                from core.identity import link_show_ids
                with db.no_autoflush:
                    await link_show_ids(db, show, tvdb_id=show_tvdb_id)
        rows = await _order_positions_from_tvdb_type(
            db, series_tmdb_id, key, show_tvdb_id, tmdb_api_key, tvdb_api_key, cache_ttl,
            force=force, on_progress=on_progress,
        )
    else:
        raise ValueError(f"Unsupported episode order: {order_key}")

    if not rows:
        raise ValueError("This ordering has no resolvable episodes for this show")

    await db.execute(
        delete(ShowEpisodePosition).where(
            ShowEpisodePosition.series_tmdb_id == series_tmdb_id,
            ShowEpisodePosition.order_key == key,
        )
    )
    db.add_all(rows)
    await db.flush()
    return {"order_key": key, "positions": len(rows)}


async def refresh_episode_orders_for_show(
    db: AsyncSession,
    show: ShowModel,
    tmdb_api_key: str | None,
    tvdb_api_key: str | None,
    *,
    force_mapping: bool,
) -> dict:
    """Bring a show's non-aired episode orders up to date with its episode list.

    The TMDB<->TVDB mapping and each order's positions are built once and then
    served from the database, so for a show that is still airing they stop at
    whatever episode was current when they were built. A later episode then
    has no TMDB position: its scrobble lands on a separate TVDB-numbered row,
    and the show page's TVDB orders end early (#598).

    force_mapping first maps any episode the mapping lacks, from fresh
    provider data (the user's Refresh action). Without it only the positions
    are rebuilt from the mapping as it stands, which is cheap. Either way, episodes tracked under
    TVDB numbering are merged into their TMDB rows afterwards. Each step runs
    in its own savepoint and a failure is logged, not raised: this is an
    add-on to a refresh, never a reason to fail it.
    """
    series_tmdb_id = show.tmdb_id
    summary: dict = {"mapping": None, "orders": {}}
    if not series_tmdb_id:
        return summary

    order_keys = list((await db.execute(
        select(ShowEpisodePosition.order_key)
        .where(ShowEpisodePosition.series_tmdb_id == series_tmdb_id)
        .distinct()
    )).scalars().all())
    has_mapping = (await db.execute(
        select(EpisodeOrderMapping.id)
        .where(EpisodeOrderMapping.series_tmdb_id == series_tmdb_id)
        .limit(1)
    )).first() is not None
    tvdb_in_use = has_mapping or any(k.startswith("tvdb:") for k in order_keys)
    can_map = bool(tmdb_api_key and tvdb_api_key)

    if force_mapping and tvdb_in_use and can_map and show.tvdb_id:
        try:
            async with db.begin_nested():
                added = await extend_episode_order_mapping(db, show, tmdb_api_key, tvdb_api_key)
            summary["mapping"] = {"added": len(added)}
        except Exception:
            logger.exception("Could not extend the TVDB episode mapping for show tmdb_id=%s", series_tmdb_id)

    for key in order_keys:
        if key.startswith("tvdb:") and not can_map:
            continue
        if key.startswith("tmdb:group:") and not tmdb_api_key:
            continue
        try:
            async with db.begin_nested():
                result = await build_order_positions(
                    db, series_tmdb_id, key, show=show,
                    tmdb_api_key=tmdb_api_key, tvdb_api_key=tvdb_api_key,
                    rebuild_positions=True,
                )
            summary["orders"][key] = result.get("positions")
        except Exception:
            logger.exception("Could not rebuild episode order %s for show tmdb_id=%s", key, series_tmdb_id)

    if tvdb_in_use and show.tvdb_id:
        try:
            async with db.begin_nested():
                await reconcile_divergent_episode_media(db, show)
        except Exception:
            logger.exception("Could not merge TVDB-numbered episodes for show tmdb_id=%s", series_tmdb_id)

    return summary


async def get_episode_order(
    db: AsyncSession,
    user_id: int,
    series_tmdb_id: int,
) -> UserShowEpisodeOrder | None:
    result = await db.execute(
        select(UserShowEpisodeOrder).where(
            UserShowEpisodeOrder.user_id == user_id,
            UserShowEpisodeOrder.series_tmdb_id == series_tmdb_id,
        )
    )
    return result.scalar_one_or_none()


async def get_default_episode_order(db: AsyncSession, user_id: int) -> str:
    """The order key new shows start on for this user: their own default, else
    the server-wide one an admin set, else aired order. Same override chain as
    the TVDB API key (see routers/shows.py:get_user_tvdb_key).

    Only a fallback for shows the user made no choice for - an explicit
    per-show UserShowEpisodeOrder row always wins over it."""
    result = await db.execute(
        select(UserSettings.default_episode_order).where(UserSettings.user_id == user_id)
    )
    own = result.scalar_one_or_none()
    if own:
        return normalize_order_key(own)
    gs_result = await db.execute(
        select(GlobalSettings.default_episode_order).where(GlobalSettings.id == 1)
    )
    return normalize_order_key(gs_result.scalar_one_or_none())


def validate_default_episode_order(value: str) -> str:
    """Like validate_episode_order, but for the server-wide/per-user default,
    which has to mean something for *every* show. Only aired order and TVDB's
    official order do: a `tmdb:group:<id>` key names one specific show's
    episode group, and the other TVDB season types (dvd, absolute, ...) exist
    for some shows and not others, so as a default they would be stored and
    then fail per show at position-building time."""
    key = validate_episode_order(value)
    if key not in (ORDER_AIRED, "tvdb:official"):
        raise ValueError(
            f"Unsupported default episode order: {value} - a default has to be "
            f"{ORDER_AIRED} or tvdb:official, the two orders every show has"
        )
    return key


async def series_tmdb_ids_for_media(db: AsyncSession, media_ids: set[int]) -> list[int]:
    """The series TMDB ids behind a set of Media ids - how the post-sync hook
    turns "these items are new" into "these shows are new"."""
    if not media_ids:
        return []
    out: set[int] = set()
    ids = list(media_ids)
    step = 10_000  # stay well under the 32767 bind-parameter limit
    for i in range(0, len(ids), step):
        rows = await db.execute(
            select(Show.tmdb_id)
            .join(Media, Media.show_id == Show.id)
            .where(Media.id.in_(ids[i : i + step]), Show.tmdb_id.isnot(None))
            .distinct()
        )
        out.update(row[0] for row in rows.all())
    return sorted(out)


async def user_series_tmdb_ids(db: AsyncSession, user_id: int) -> list[int]:
    """Every show the user collected or watched, by series TMDB id - the set the
    global default applies to. Watch history is included because a show can be
    tracked (Trakt/Simkl import, manual log) without any local file."""
    collected = (
        select(Show.tmdb_id)
        .join(Media, Media.show_id == Show.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Show.tmdb_id.isnot(None))
    )
    watched = (
        select(Show.tmdb_id)
        .join(Media, Media.show_id == Show.id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Show.tmdb_id.isnot(None))
    )
    result = await db.execute(collected.union(watched))
    return [row[0] for row in result.all()]


async def series_tmdb_ids_with_preference(db: AsyncSession, user_id: int) -> set[int]:
    """Shows the user already made an explicit episode-order choice for."""
    result = await db.execute(
        select(UserShowEpisodeOrder.series_tmdb_id).where(
            UserShowEpisodeOrder.user_id == user_id
        )
    )
    return {row[0] for row in result.all()}


async def get_mappings_for_tvdb_season(
    db: AsyncSession,
    series_tmdb_id: int,
    tvdb_season_number: int,
) -> list[EpisodeOrderMapping]:
    result = await db.execute(
        select(EpisodeOrderMapping)
        .where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            EpisodeOrderMapping.tvdb_season_number == tvdb_season_number,
        )
        .order_by(EpisodeOrderMapping.tvdb_episode_number)
    )
    return list(result.scalars().all())


async def get_mapping_by_tvdb_position(
    db: AsyncSession,
    series_tmdb_id: int,
    tvdb_season_number: int,
    tvdb_episode_number: int,
) -> EpisodeOrderMapping | None:
    result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            EpisodeOrderMapping.tvdb_season_number == tvdb_season_number,
            EpisodeOrderMapping.tvdb_episode_number == tvdb_episode_number,
        )
    )
    return result.scalar_one_or_none()


async def load_tvdb_episode_id_positions(
    db: AsyncSession,
    series_tmdb_ids: list[int],
    tvdb_episode_ids: list[int],
) -> dict[tuple[int, int], tuple[int, int]]:
    """(series_tmdb_id, TVDB episode id) -> the canonical (tmdb_season,
    tmdb_episode) of that episode, for every mapping where the two numbering
    schemes disagree (#447).

    Keyed on the episode's own TVDB id rather than on season/episode numbers:
    a Jellyfin/Emby item carries its episode id in ProviderIds, so the match
    is provable whatever numbering the server's metadata provider uses, where
    translating raw numbers would have to assume they are TVDB's."""
    if not series_tmdb_ids or not tvdb_episode_ids:
        return {}
    out: dict[tuple[int, int], tuple[int, int]] = {}
    step = 10_000  # stay well under the 32767 bind-parameter limit
    for i in range(0, len(tvdb_episode_ids), step):
        chunk = tvdb_episode_ids[i : i + step]
        rows = (await db.execute(
            select(EpisodeOrderMapping).where(
                EpisodeOrderMapping.series_tmdb_id.in_(series_tmdb_ids),
                EpisodeOrderMapping.tvdb_id.in_(chunk),
                (EpisodeOrderMapping.tmdb_season_number != EpisodeOrderMapping.tvdb_season_number)
                | (EpisodeOrderMapping.tmdb_episode_number != EpisodeOrderMapping.tvdb_episode_number),
            )
        )).scalars().all()
        for m in rows:
            out[(m.series_tmdb_id, m.tvdb_id)] = (m.tmdb_season_number, m.tmdb_episode_number)
    return out


async def get_episode_orders_for_series(
    db: AsyncSession,
    user_id: int,
    series_tmdb_ids: list[int],
) -> dict[int, UserShowEpisodeOrder]:
    """Batched form of get_episode_order - one query for many shows at once
    (see enrich_with_state, which needs this for every show on a page at
    once). A series_tmdb_id missing from the returned dict has no row, same
    "tmdb" default meaning as get_episode_order returning None."""
    if not series_tmdb_ids:
        return {}
    result = await db.execute(
        select(UserShowEpisodeOrder).where(
            UserShowEpisodeOrder.user_id == user_id,
            UserShowEpisodeOrder.series_tmdb_id.in_(series_tmdb_ids),
        )
    )
    return {row.series_tmdb_id: row for row in result.scalars().all()}


async def get_tmdb_to_tvdb_positions(
    db: AsyncSession,
    series_tmdb_ids: list[int],
) -> dict[tuple[int, int, int], EpisodeOrderMapping]:
    """Batched forward lookup (TMDB season/episode -> TVDB position) across
    many shows at once - the counterpart to get_mapping_by_tvdb_position's
    reverse lookup. Keyed by (series_tmdb_id, tmdb_season_number,
    tmdb_episode_number), which is unique per this table's own constraint.
    Callers should pass only the shows actually known to have a "tvdb"
    episode_order preference (see get_episode_orders_for_series) - passing
    every show on a page would turn this into a full-table fetch for no
    reason, since shows without that preference never need translated
    positions."""
    if not series_tmdb_ids:
        return {}
    result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id.in_(series_tmdb_ids)
        )
    )
    return {
        (m.series_tmdb_id, m.tmdb_season_number, m.tmdb_episode_number): m
        for m in result.scalars().all()
    }


async def to_simkl_positions(
    db: AsyncSession,
    positions: list[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    """Translate (show_tmdb_id, season, episode) triples, which are TMDB
    coordinates, into the TVDB ones Simkl indexes episodes by (#453).

    Simkl resolves a show's episodes through TVDB's season layout, so an
    episode TMDB numbers S2E91 is S2E33 to it and the TMDB coordinates are
    rejected as not found. Scrob already stores that TMDB -> TVDB mapping for
    shows whose episodes it has matched; an episode with no stored mapping is
    returned unchanged, so shows where the two providers agree (or that were
    never mapped) behave exactly as before. Output has the same length and
    order as the input."""
    if not positions:
        return []
    by_key = await get_tmdb_to_tvdb_positions(db, sorted({show_id for show_id, _, _ in positions}))
    translated: list[tuple[int, int, int]] = []
    for show_id, season, episode in positions:
        mapping = by_key.get((show_id, season, episode))
        translated.append(
            (show_id, mapping.tvdb_season_number, mapping.tvdb_episode_number) if mapping else (show_id, season, episode)
        )
    return translated


async def _match_tmdb_to_tvdb_episodes(
    tmdb_episodes: list[dict],
    tvdb_episodes: list[dict],
    series_tmdb_id: int,
    tmdb_api_key: str,
    *,
    used_tvdb_ids: set[int] | None = None,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> list[EpisodeOrderMapping]:
    """Matches TMDB episodes to TVDB episodes by external id, falling back to
    unique normalised distinctive title, or title + air-date within 1 day. Returns new EpisodeOrderMapping
    instances (not yet added to any session) - shared by the full-show
    (ensure_episode_order_mapping) and incremental (ensure_episode_order_mapping_for_season)
    computations, which differ only in which episodes they pass in and how
    they persist the result.

    `used_tvdb_ids` seeds the "already spoken for" set so a caller matching
    only a subset of episodes (the incremental path) doesn't re-match a TVDB
    episode that's already mapped to a different TMDB episode elsewhere in
    the show.
    """
    tvdb_by_id = {
        int(episode["id"]): episode
        for episode in tvdb_episodes
        if episode.get("id") is not None
    }

    # Neither side has anything to match against — fail immediately instead of
    # burning API calls on a per-episode loop that's guaranteed to find nothing.
    if not tmdb_episodes or not tvdb_episodes:
        raise ValueError("No TMDB episodes could be matched to TVDB")

    async def _would_match(episode: dict) -> bool:
        ids = await tmdb.get_episode_external_ids(
            series_tmdb_id,
            int(episode["season_number"]),
            int(episode["episode_number"]),
            api_key=tmdb_api_key,
        )
        external_tvdb_id = ids.get("tvdb_id")
        if external_tvdb_id and tvdb_by_id.get(int(external_tvdb_id)):
            return True
        title = _normalise_title(episode.get("name"))
        if not title:
            return False
        return any(
            _titles_match(
                title, _normalise_title(candidate.get("name")),
                _date_distance(episode.get("air_date"), candidate.get("aired")),
            )
            for candidate in tvdb_episodes
        )

    # A show-wide numbering/title mismatch (the usual cause of a total match
    # failure) shows up regardless of which episode is checked — probe a small
    # sample spread across the whole series (not just season 1, which is the
    # most likely place for one-off numbering quirks) so a doomed mapping fails
    # in a handful of requests instead of after fetching external IDs for every
    # episode.
    PROBE_SIZE = 10
    if len(tmdb_episodes) > PROBE_SIZE:
        sample_indices = sorted({(i * len(tmdb_episodes)) // PROBE_SIZE for i in range(PROBE_SIZE)})
        probe_matches = await asyncio.gather(*(_would_match(tmdb_episodes[i]) for i in sample_indices))
        if not any(probe_matches):
            raise ValueError("No TMDB episodes could be matched to TVDB")

    total_episodes = len(tmdb_episodes)
    if on_progress:
        await on_progress(0, total_episodes)

    semaphore = asyncio.Semaphore(5)
    progress_lock = asyncio.Lock()
    completed = 0

    async def load_external_ids(episode: dict) -> tuple[dict, dict]:
        nonlocal completed
        async with semaphore:
            ids = await tmdb.get_episode_external_ids(
                series_tmdb_id,
                int(episode["season_number"]),
                int(episode["episode_number"]),
                api_key=tmdb_api_key,
            )
        if on_progress:
            async with progress_lock:
                completed += 1
                snapshot = completed
            if snapshot % 10 == 0 or snapshot == total_episodes:
                await on_progress(snapshot, total_episodes)
        return episode, ids

    external_rows = await asyncio.gather(
        *(load_external_ids(episode) for episode in tmdb_episodes)
    )

    used_tvdb_ids = set(used_tvdb_ids or ())
    mappings: list[EpisodeOrderMapping] = []

    for episode, external_ids in external_rows:
        external_tvdb_id = external_ids.get("tvdb_id")
        match = None
        method = "external_id"
        # A TVDB episode can only back one mapping row (uq_episode_order_mapping_tvdb_id).
        # TMDB occasionally points two of its episodes at the same TVDB
        # episode (a special duplicated into a regular season, say) - the
        # first one keeps it, the second falls through to title/date
        # matching like any other unmatched episode. Without this the whole
        # batch failed to INSERT, so nothing was ever persisted (#412).
        if external_tvdb_id and int(external_tvdb_id) not in used_tvdb_ids:
            match = tvdb_by_id.get(int(external_tvdb_id))
        if match is None:
            title = _normalise_title(episode.get("name"))
            candidates = [
                candidate
                for candidate in tvdb_episodes
                if candidate.get("id") not in used_tvdb_ids
                and _titles_match(
                    title, _normalise_title(candidate.get("name")),
                    _date_distance(episode.get("air_date"), candidate.get("aired")),
                )
            ]
            if len(candidates) == 1:
                match = candidates[0]
                method = "title_date"

        if match is None or match.get("seasonNumber") is None or match.get("number") is None:
            continue

        mapped_tvdb_id = int(match["id"])
        used_tvdb_ids.add(mapped_tvdb_id)
        mappings.append(
            EpisodeOrderMapping(
                series_tmdb_id=series_tmdb_id,
                tmdb_season_number=int(episode["season_number"]),
                tmdb_episode_number=int(episode["episode_number"]),
                tmdb_episode_id=int(episode["id"]),
                tvdb_id=mapped_tvdb_id,
                tvdb_season_number=int(match["seasonNumber"]),
                tvdb_episode_number=int(match["number"]),
                match_method=method,
            )
        )

    return mappings


async def _get_tvdb_id_for_show(
    series_tmdb_id: int,
    tmdb_api_key: str,
    cache_ttl: float | None,
) -> tuple[int, dict]:
    """(tvdb_id, show_data) - always a fresh-enough (per cache_ttl) TMDB
    lookup, even on the ensure_episode_order_mapping short-circuit path, so
    a corrected/updated TVDB cross-reference on TMDB's side is picked up
    without needing a full mapping recompute."""
    show_data = await tmdb.get_show(series_tmdb_id, api_key=tmdb_api_key, cache_ttl=cache_ttl)
    tvdb_id = (show_data.get("external_ids") or {}).get("tvdb_id")
    if not tvdb_id:
        raise ValueError("TMDB does not expose a TVDB identifier for this show")
    return int(tvdb_id), show_data


# TVDB returns each episode's original-language title unless a language is
# requested, while TMDB titles here are English - so an anime's Japanese TVDB
# titles never matched and the switch failed with "No TMDB episodes could be
# matched to TVDB" (#351). Matching compares titles, so both sides must be
# English regardless of the user's display language.
_MATCH_LANGUAGE = "eng"


async def _fetch_show_episodes(
    series_tmdb_id: int,
    tvdb_id: int,
    show_data: dict,
    tmdb_api_key: str,
    tvdb_api_key: str,
    cache_ttl: float | None,
) -> tuple[list[dict], list[dict]]:
    """(tmdb_episodes, tvdb_episodes) for every season on both sides - the
    shared fetch phase for the full-show and incremental mapping
    computations. Bounded by season count (a handful of calls), not episode
    count - the expensive part (per-episode external-id lookups) happens
    separately in _match_tmdb_to_tvdb_episodes."""
    tmdb_season_numbers = sorted(
        {
            int(season["season_number"])
            for season in show_data.get("seasons") or []
            if season.get("season_number") is not None
        }
    )
    tvdb_series = await tvdb.get_series(tvdb_id, tvdb_api_key, cache_ttl=cache_ttl)
    tvdb_season_numbers = sorted(
        {
            int(season.get("number"))
            for season in tvdb_series.get("seasons") or []
            if season.get("number") is not None
            and (season.get("type") or {}).get("type") in (None, "official")
        }
    )
    if not tvdb_season_numbers:
        tvdb_season_numbers = sorted(
            {
                int(episode.get("seasonNumber"))
                for episode in tvdb_series.get("episodes") or []
                if episode.get("seasonNumber") is not None
            }
        )

    tmdb_seasons, tvdb_seasons = await asyncio.gather(
        asyncio.gather(
            *(
                tmdb.get_season(series_tmdb_id, number, api_key=tmdb_api_key, cache_ttl=cache_ttl)
                for number in tmdb_season_numbers
            )
        ),
        asyncio.gather(
            *(
                tvdb.get_series_episodes(
                    tvdb_id, number, tvdb_api_key, language=_MATCH_LANGUAGE, cache_ttl=cache_ttl
                )
                for number in tvdb_season_numbers
            )
        ),
    )

    tmdb_episodes = [
        episode
        for season in tmdb_seasons
        for episode in season.get("episodes") or []
        if episode.get("season_number") is not None and episode.get("episode_number") is not None
    ]
    tvdb_episodes = [episode for season in tvdb_seasons for episode in season]
    return tmdb_episodes, tvdb_episodes


async def ensure_episode_order_mapping(
    db: AsyncSession,
    series_tmdb_id: int,
    tmdb_api_key: str,
    tvdb_api_key: str,
    *,
    force: bool = False,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> dict:
    existing_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id
        )
    )
    existing = list(existing_result.scalars().all())
    # force=True means the caller explicitly asked to recompute (a "Refresh
    # Metadata" action) - bypass the shared TMDB/TVDB response caches so that
    # isn't a silent no-op if this show was fetched moments earlier. Both
    # caches use the same TTL/None-bypass convention, so this one cache_ttl
    # value is reused for every tmdb.* and tvdb.* call below.
    cache_ttl = None if force else tmdb.DEFAULT_CACHE_TTL
    tvdb_id, show_data = await _get_tvdb_id_for_show(series_tmdb_id, tmdb_api_key, cache_ttl)

    if existing and not force:
        return {
            "tvdb_id": tvdb_id,
            "matched": len(existing),
            "tmdb_episodes": len(existing),
            "unmatched": 0,
        }

    tmdb_episodes, tvdb_episodes = await _fetch_show_episodes(
        series_tmdb_id, tvdb_id, show_data, tmdb_api_key, tvdb_api_key, cache_ttl
    )

    mappings = await _match_tmdb_to_tvdb_episodes(
        tmdb_episodes, tvdb_episodes, series_tmdb_id, tmdb_api_key, on_progress=on_progress
    )
    if not mappings:
        raise ValueError("No TMDB episodes could be matched to TVDB")

    await db.execute(
        delete(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id
        )
    )
    db.add_all(mappings)
    await db.flush()

    return {
        "tvdb_id": tvdb_id,
        "matched": len(mappings),
        "tmdb_episodes": len(tmdb_episodes),
        "unmatched": len(tmdb_episodes) - len(mappings),
    }


# Guards for the on-demand webhook path below (#412). A show with no
# mapping rows yet costs one TMDB external-id lookup per episode to resolve -
# a 4 000-episode daily show is ~4 400 requests - and Jellyfin reports
# playback progress every second, so without these every progress tick
# started that computation over again, concurrently, each one holding its
# request's DB connection until the pool ran dry and took the whole app down.
#
# One computation per show at a time (the lock), and at most one attempt per
# show per _SEASON_MAPPING_ATTEMPT_TTL whatever its outcome (the deadline
# map): every other webhook in that window returns [] immediately, which the
# caller already treats as "no translation, use the raw numbers" - the same
# behaviour as before #162 for that one event. Both are per-process, which is
# exactly the scope of the problem (one uvicorn worker, one connection pool).
_SEASON_MAPPING_ATTEMPT_TTL = tmdb.DEFAULT_CACHE_TTL
_season_mapping_locks: dict[int, asyncio.Lock] = {}
_season_mapping_attempts: dict[int, float] = {}


def _reset_season_mapping_guards() -> None:
    """Test hook - forget in-flight locks and recent attempts."""
    _season_mapping_locks.clear()
    _season_mapping_attempts.clear()


async def ensure_episode_order_mapping_for_season(
    db: AsyncSession,
    show,
    season_number: int,
    tmdb_api_key: str | None,
    tvdb_api_key: str | None,
    episode_number: int | None = None,
) -> list[EpisodeOrderMapping]:
    """Incremental, additive counterpart to ensure_episode_order_mapping - for
    on-demand resolution during webhook ingest (#162), where a full
    delete-and-recompute is too heavy to run synchronously on every scrobble.

    `season_number` is the TVDB-native season a webhook just reported -
    resolving it requires searching across every TMDB season (TVDB/TMDB
    season boundaries can differ entirely for the same show, e.g. anime), so
    this still fetches every season's episode list on both sides (cheap -
    bounded by season count, and covered by the same response cache
    ensure_episode_order_mapping uses). What it skips is the expensive part:
    per-episode external-id lookups are only done for episodes that don't
    already have a mapping row, and existing rows for other seasons are left
    untouched (INSERT, not delete-and-reinsert).

    Returns only the newly-inserted mapping rows (possibly empty if nothing
    new could be matched - a real TVDB-only episode, not a bug).

    Also empty, without touching TMDB/TVDB at all, while another request is
    already computing this show's mapping or one was attempted within the
    last _SEASON_MAPPING_ATTEMPT_TTL - see the guards above (#412). Waiting
    on the lock instead would park this request, DB connection and all, for
    as long as the computation takes, which is the pool exhaustion this
    guards against.

    episode_number names the TVDB episode the caller could not resolve. With
    it, a season that is already partly mapped is still searched: on a show
    that is still airing, that is how a new episode gets its mapping (#598).
    """
    if not show.tvdb_id or not tmdb_api_key or not tvdb_api_key:
        return []

    deadline = _season_mapping_attempts.get(show.tmdb_id)
    if deadline is not None and time.monotonic() < deadline:
        return []
    lock = _season_mapping_locks.setdefault(show.tmdb_id, asyncio.Lock())
    if lock.locked():
        return []
    async with lock:
        return await _ensure_episode_order_mapping_for_season_locked(
            db, show, season_number, tmdb_api_key, tvdb_api_key, episode_number
        )


async def _ensure_episode_order_mapping_for_season_locked(
    db: AsyncSession,
    show,
    season_number: int,
    tmdb_api_key: str,
    tvdb_api_key: str,
    episode_number: int | None = None,
) -> list[EpisodeOrderMapping]:
    existing_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == show.tmdb_id
        )
    )
    existing = list(existing_result.scalars().all())

    season_touched = any(m.tvdb_season_number == season_number for m in existing)
    episode_mapped = episode_number is not None and any(
        m.tvdb_season_number == season_number and m.tvdb_episode_number == episode_number
        for m in existing
    )
    if episode_mapped or (season_touched and episode_number is None):
        # Already have a mapping for this position (or, when the caller named
        # no episode, at least one touching this TVDB season) - the caller
        # re-checks its specific position after this returns. An unmapped
        # episode in a partly mapped season is a newly aired one (#598) and
        # carries on below: only TMDB episodes without a row are matched.
        return []

    # From here on this is a real attempt, however it ends - remember it so
    # the next _SEASON_MAPPING_ATTEMPT_TTL of webhooks for this show don't
    # repeat it. The cheap early return above is deliberately not counted:
    # a webhook for another, still-unmapped season must still get its turn.
    _season_mapping_attempts[show.tmdb_id] = time.monotonic() + _SEASON_MAPPING_ATTEMPT_TTL

    return await _add_missing_mappings(
        db, show, tmdb_api_key, tvdb_api_key, existing, tmdb.DEFAULT_CACHE_TTL
    )


async def extend_episode_order_mapping(
    db: AsyncSession,
    show,
    tmdb_api_key: str,
    tvdb_api_key: str,
    *,
    cache_ttl: float | None = None,
) -> list[EpisodeOrderMapping]:
    """Map the TMDB episodes that have no mapping row yet, keeping every
    existing row. This is what a show that is still airing needs (#598), and
    unlike ensure_episode_order_mapping(force=True) it only looks up the new
    episodes, not all of them. Fresh provider data by default."""
    if not show.tvdb_id or not show.tmdb_id:
        return []
    existing = list((await db.execute(
        select(EpisodeOrderMapping).where(EpisodeOrderMapping.series_tmdb_id == show.tmdb_id)
    )).scalars().all())
    return await _add_missing_mappings(db, show, tmdb_api_key, tvdb_api_key, existing, cache_ttl)


async def _add_missing_mappings(
    db: AsyncSession,
    show,
    tmdb_api_key: str,
    tvdb_api_key: str,
    existing: list[EpisodeOrderMapping],
    cache_ttl: float | None,
) -> list[EpisodeOrderMapping]:
    already_mapped_tmdb = {(m.tmdb_season_number, m.tmdb_episode_number) for m in existing}
    already_used_tvdb_ids = {m.tvdb_id for m in existing}

    try:
        show_data = await tmdb.get_show(show.tmdb_id, api_key=tmdb_api_key, cache_ttl=cache_ttl)
        tmdb_episodes, tvdb_episodes = await _fetch_show_episodes(
            show.tmdb_id, show.tvdb_id, show_data, tmdb_api_key, tvdb_api_key, cache_ttl
        )
    except Exception:
        return []

    unmapped_tmdb_episodes = [
        ep for ep in tmdb_episodes
        if (int(ep["season_number"]), int(ep["episode_number"])) not in already_mapped_tmdb
    ]
    if not unmapped_tmdb_episodes:
        return []

    try:
        mappings = await _match_tmdb_to_tvdb_episodes(
            unmapped_tmdb_episodes, tvdb_episodes, show.tmdb_id, tmdb_api_key,
            used_tvdb_ids=already_used_tvdb_ids,
        )
    except ValueError:
        return []
    if not mappings:
        return []

    try:
        # add_all() inside the savepoint, same discipline as
        # create_media_safely: on conflict the SAVEPOINT rolls back only this
        # INSERT and the session stays usable, so the webhook that called us
        # carries on with its own work instead of failing with a 500.
        async with db.begin_nested():
            db.add_all(mappings)
            await db.flush()
    except IntegrityError:
        # Another worker/process got its rows in first (the in-process lock
        # can't see across workers), or the batch still clashes with an
        # existing row - either way whatever is in the table is what the
        # caller's next lookup will find.
        logger.warning(
            "Episode order mapping for show tmdb_id=%s conflicted with existing rows, keeping those",
            show.tmdb_id,
        )
        return []
    return mappings


async def reconcile_divergent_episode_media(
    db: AsyncSession,
    show,
    season_number: int | None = None,
) -> dict:
    """#162: for a show whose TVDB and TMDB season structures diverge,
    episodes tracked via Jellyfin/Emby before this show's mapping was
    resolved can end up as a separate Media row keyed by the TVDB-native
    (season, episode) position, instead of the canonical TMDB-native row
    Trakt import and every other tracking path use for the same real
    episode. Once a mapping exists, both positions are known - find any such
    pair and merge the divergent row's data into the canonical one.

    `season_number` scopes this to mappings touching one TVDB season (the
    cheap path, called right after ensure_episode_order_mapping_for_season
    resolves a single season during webhook ingest); omitted, it sweeps
    every mapping for the show (called after a full ensure_episode_order_mapping
    recompute - switching a show to TVDB ordering, or "Refresh Metadata").

    Merge failures for one pair are logged and skipped rather than raised -
    this always runs as a side effect of something else (a mapping job, a
    webhook), which must not fail over a reconciliation problem.
    """
    query = select(EpisodeOrderMapping).where(EpisodeOrderMapping.series_tmdb_id == show.tmdb_id)
    if season_number is not None:
        query = query.where(EpisodeOrderMapping.tvdb_season_number == season_number)
    mappings = (await db.execute(query)).scalars().all()

    stats = {"merged": 0, "relocated": 0, "checked": 0}

    for mapping in mappings:
        if (
            mapping.tmdb_season_number == mapping.tvdb_season_number
            and mapping.tmdb_episode_number == mapping.tvdb_episode_number
        ):
            continue  # same position on both sides - nothing could have diverged
        stats["checked"] += 1

        canonical = (await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == mapping.tmdb_season_number,
                Media.episode_number == mapping.tmdb_episode_number,
            )
        )).scalars().first()
        divergent = (await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == mapping.tvdb_season_number,
                Media.episode_number == mapping.tvdb_episode_number,
            )
        )).scalars().first()

        if not divergent or (canonical is not None and canonical.id == divergent.id):
            continue

        # Safety check: a Media row sitting at the raw TVDB position isn't
        # automatically the mis-tracked artifact of this mapped episode -
        # TVDB and TMDB can assign genuinely different, unrelated episodes to
        # the same numeric slot. Only merge if `divergent` is provably that
        # artifact: its TVDB episode id is the exact id this mapping's
        # tvdb_id was built from. Rows now keep that id in Media.tvdb_id
        # (#447); rows from before the dual-identity change stored it in
        # tmdb_id instead, so fall back to that only when tvdb_id is unset.
        # Without this check, a real, correctly tracked TMDB episode that
        # just happens to share the same raw (season, episode) numbers as
        # this mapping's TVDB position would get its watch history/ratings/etc.
        # silently merged into a completely different episode.
        divergent_tvdb_id = divergent.tvdb_id if divergent.tvdb_id is not None else divergent.tmdb_id
        if divergent_tvdb_id != mapping.tvdb_id:
            continue

        if canonical is None:
            # Nothing tracked at the TMDB position yet - common when every
            # play of a newly aired episode came from a TVDB-numbered source
            # (#598). Move the row there instead of merging, as long as no
            # other row already holds this episode's TMDB id.
            try:
                async with db.begin_nested():
                    if await _relocate_divergent_episode(db, divergent, mapping):
                        stats["relocated"] += 1
            except Exception:
                logger.exception(
                    "Failed to move divergent episode media (show=%s divergent=%s)",
                    show.id, divergent.id,
                )
            continue

        try:
            async with db.begin_nested():
                await _merge_episode_media(db, canonical, divergent)
            stats["merged"] += 1
        except Exception:
            logger.exception(
                "Failed to merge divergent episode media (show=%s canonical=%s divergent=%s)",
                show.id, canonical.id, divergent.id,
            )

    return stats


async def _relocate_divergent_episode(db: AsyncSession, divergent: Media, mapping) -> bool:
    """Renumber a TVDB-positioned episode row to its TMDB position and give it
    the TMDB episode id. False (and untouched) when that id belongs to some
    other row, which would make this a merge, not a move."""
    tmdb_episode_id = mapping.tmdb_episode_id
    if tmdb_episode_id is not None and divergent.tmdb_id != tmdb_episode_id:
        holder = (await db.execute(
            select(Media.id).where(
                Media.tmdb_id == tmdb_episode_id,
                Media.media_type == MediaType.episode,
                Media.id != divergent.id,
            ).limit(1)
        )).first()
        if holder is not None:
            return False
    if divergent.tvdb_id is None and divergent.tmdb_id == mapping.tvdb_id:
        # Pre-#447 row: its TVDB id lives in tmdb_id. Move it where it belongs.
        divergent.tvdb_id = mapping.tvdb_id
    divergent.season_number = mapping.tmdb_season_number
    divergent.episode_number = mapping.tmdb_episode_number
    if tmdb_episode_id is not None:
        divergent.tmdb_id = tmdb_episode_id
    await db.flush()
    return True


async def rekey_episode_comments(
    db: AsyncSession,
    old: tuple[int | None, int | None, int | None],
    new: tuple[int | None, int | None, int | None],
) -> None:
    """Moves an episode's comments between two (show_id, season, episode) positions.

    Comments are keyed by the SHOW's tmdb_id (or tvdb_id for a TVDB-only show),
    never the episode's. The episode pages store them as media_type "series"
    with both numbers set, imports as "episode".
    """
    if old == new or None in old or None in new:
        return
    old_show, new_show = await db.get(Show, old[0]), await db.get(Show, new[0])
    if old_show is None or new_show is None:
        return
    shows = []
    if old_show.tmdb_id is not None:
        shows.append(Comment.tmdb_id == old_show.tmdb_id)
    if old_show.tvdb_id is not None:
        shows.append(Comment.tvdb_id == old_show.tvdb_id)
    if not shows or (new_show.tmdb_id is None and new_show.tvdb_id is None):
        return
    await db.execute(
        update(Comment).where(
            Comment.media_type.in_(("episode", "series")),
            or_(*shows),
            Comment.season_number == old[1],
            Comment.episode_number == old[2],
        ).values(
            # Exactly one of the two is set on a comment.
            tmdb_id=new_show.tmdb_id,
            tvdb_id=None if new_show.tmdb_id is not None else new_show.tvdb_id,
            season_number=new[1],
            episode_number=new[2],
        )
    )


async def _merge_episode_media(
    db: AsyncSession,
    canonical: Media,
    divergent: Media,
    *,
    keep_divergent_files: bool = False,
    rekey_comments: bool = True,
) -> None:
    """Moves every reference to `divergent` onto `canonical`, deduplicating
    against rows canonical already has where a table's uniqueness would
    otherwise be violated, then deletes the now-empty divergent row.

    With `keep_divergent_files=True`, a Collection clash moves divergent's
    CollectionFile rows onto canonical's collection entry instead of dropping
    them - for when the two rows are genuinely distinct physical files the
    user wants to keep (e.g. a colour and a black-and-white cut of the same
    show, matched to one episode)."""
    # WatchEvent: no uniqueness on media_id - every play is real and distinct,
    # re-point them all directly.
    await db.execute(update(WatchEvent).where(WatchEvent.media_id == divergent.id).values(media_id=canonical.id))

    # RewatchProgress: unique per (rewatch_id, media_id) - move rows that
    # don't collide, drop the rest (canonical's own progress for that
    # rewatch cycle already covers it).
    for row in (await db.execute(select(RewatchProgress).where(RewatchProgress.media_id == divergent.id))).scalars().all():
        clash = (await db.execute(
            select(RewatchProgress).where(RewatchProgress.rewatch_id == row.rewatch_id, RewatchProgress.media_id == canonical.id)
        )).scalars().first()
        if clash:
            await db.delete(row)
        else:
            row.media_id = canonical.id

    # PlaybackProgress: unique per (user_id, media_id) - keep canonical's
    # progress if it already has one for that user, otherwise adopt divergent's.
    for row in (await db.execute(select(PlaybackProgress).where(PlaybackProgress.media_id == divergent.id))).scalars().all():
        clash = (await db.execute(
            select(PlaybackProgress).where(PlaybackProgress.user_id == row.user_id, PlaybackProgress.media_id == canonical.id)
        )).scalars().first()
        if clash:
            await db.delete(row)
        else:
            row.media_id = canonical.id

    # Rating: no hard DB constraint here, but the app never expects more than
    # one rating per (user, media) for a plain episode - same adopt-if-missing
    # rule as PlaybackProgress.
    for row in (await db.execute(select(Rating).where(Rating.media_id == divergent.id))).scalars().all():
        clash = (await db.execute(
            select(Rating).where(Rating.user_id == row.user_id, Rating.media_id == canonical.id)
        )).scalars().first()
        if clash:
            await db.delete(row)
        else:
            row.media_id = canonical.id

    # ListItem: episode entries never set season_number, so uniqueness is
    # effectively per (list_id, media_id) - dedupe the same way.
    for row in (await db.execute(select(ListItem).where(ListItem.media_id == divergent.id))).scalars().all():
        clash = (await db.execute(
            select(ListItem).where(ListItem.list_id == row.list_id, ListItem.media_id == canonical.id)
        )).scalars().first()
        if clash:
            await db.delete(row)
        else:
            row.media_id = canonical.id

    # Collection (+ its CollectionFile children, moved along with it): unique
    # per (user_id, media_id) - keep canonical's collection entry if the user
    # already has one, otherwise move divergent's whole entry over.
    for row in (await db.execute(select(Collection).where(Collection.media_id == divergent.id))).scalars().all():
        clash = (await db.execute(
            select(Collection).where(Collection.user_id == row.user_id, Collection.media_id == canonical.id)
        )).scalars().first()
        if clash:
            if keep_divergent_files:
                have = set((await db.execute(
                    select(CollectionFile.source, CollectionFile.source_id)
                    .where(CollectionFile.collection_id == clash.id)
                )).all())
                for cf in (await db.execute(
                    select(CollectionFile).where(CollectionFile.collection_id == row.id)
                )).scalars().all():
                    if (cf.source, cf.source_id) in have:
                        await db.delete(cf)
                    else:
                        cf.collection_id = clash.id
                        have.add((cf.source, cf.source_id))
                await db.flush()
            await db.delete(row)  # cascades to any CollectionFile rows left on it
        else:
            row.media_id = canonical.id

    # Comment: not Media-FK'd at all, keyed by show and position.
    if rekey_comments:
        await rekey_episode_comments(
            db,
            (divergent.show_id, divergent.season_number, divergent.episode_number),
            (canonical.show_id, canonical.season_number, canonical.episode_number),
        )

    await db.flush()
    await db.delete(divergent)


_ORDER_KEY_RE = re.compile(
    r"^(tmdb:aired|tvdb:official|tvdb:dvd|tvdb:absolute|tvdb:alternate"
    r"|tvdb:regional|tvdb:type:\d+|tmdb:group:[A-Za-z0-9]+)$"
)


def validate_episode_order(value: str) -> str:
    """Normalise + syntax-check an order key. Whether the key actually exists
    for a given show is decided later by build_order_positions."""
    key = normalize_order_key(value)
    if not _ORDER_KEY_RE.match(key):
        raise ValueError(f"Unsupported episode order: {value}")
    return key
