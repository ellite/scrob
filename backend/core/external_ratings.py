"""Third-party ratings (IMDb, Rotten Tomatoes, Metacritic, ...) via MDBList.

MDBList's per-title endpoint (``GET /tmdb/{movie|show}/{id}``) returns every
source in one ``ratings`` array, so one call fills one ``external_ratings``
row for all sources. Rows are shared across users and refreshed at most once
per FRESH_FOR; a failed refresh keeps serving the old values.

Quota: the free MDBList tier allows 1000 requests/day. Titles MDBList doesn't
know are cached as empty (no retry until FRESH_FOR passes), concurrent requests
for the same title share one call, and after a daily-limit 429 every fetch is
skipped for an hour.

``bulk_ratings`` serves the same rows to API clients that ask for many titles
at once (e.g. a whole cinema programme). It shares the store, the in-flight
map and the pause with page views, and is deliberately frugal with the quota:
a row counts as current for BULK_FRESH_FOR, at most BULK_FETCH_LIMIT titles
are fetched per call (missing first, then oldest), everything else is reported
as ``pending`` and picked up by later calls.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from datetime import datetime, timedelta
from core.timeutil import utcnow
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core import mdblist as mdblist_client
from models.external_rating import ExternalRating
from models.global_settings import GlobalSettings
from models.users import UserSettings

logger = logging.getLogger(__name__)

# Scrob source key -> MDBList ``source`` names (first match wins).
SOURCES: dict[str, tuple[str, ...]] = {
    "imdb": ("imdb",),
    "tomatometer": ("tomatoes",),
    "popcornmeter": ("popcorn", "tomatoesaudience"),
    "metacritic": ("metacritic",),
    "letterboxd": ("letterboxd",),
    "trakt": ("trakt",),
}
MEDIA_TYPES = {"movie": "movie", "tv": "show", "series": "show", "show": "show"}

FRESH_FOR = timedelta(hours=24)
KEEP_FOR = timedelta(days=30)        # how far back the page bootstrap map looks
FETCH_WAIT_SECONDS = 4.0             # a page never waits longer than this for MDBList
DAILY_LIMIT_PAUSE_SECONDS = 3600
RATE_LIMIT_PAUSE_SECONDS = 60

BULK_MAX_IDS = 200
BULK_FETCH_LIMIT = 25                # MDBList calls one bulk request may start
BULK_CONCURRENCY = 4                 # MDBList calls open at once, across all bulk requests
BULK_FRESH_FOR = timedelta(days=7)   # a daily client run would otherwise refetch everything every day
BULK_WAIT_SECONDS = 8.0
BULK_RETRY_AFTER_SECONDS = 3600      # a title whose bulk fetch failed is skipped this long

_paused_until = 0.0
_inflight: dict[tuple[str, int], asyncio.Task] = {}
# (media_type, tmdb_id) -> monotonic time of the last failed bulk fetch.
_bulk_failed_at: dict[tuple[str, int], float] = {}
_bulk_gate_sem: asyncio.Semaphore | None = None
_bulk_gate_loop: asyncio.AbstractEventLoop | None = None
# Set by _fetch_and_store when MDBList rejected the key itself (401/403); read
# by the bulk fetch running in the same task.
_key_rejected: contextvars.ContextVar[bool] = contextvars.ContextVar("external_ratings_key_rejected", default=False)

_URL_BASES = {
    "tomatometer": "https://www.rottentomatoes.com",
    "popcornmeter": "https://www.rottentomatoes.com",
}
# Exact hostnames a source's badge may link to; anything else is dropped.
_URL_HOSTS: dict[str, frozenset[str]] = {
    "imdb": frozenset({"imdb.com", "www.imdb.com"}),
    "tomatometer": frozenset({"rottentomatoes.com", "www.rottentomatoes.com"}),
    "popcornmeter": frozenset({"rottentomatoes.com", "www.rottentomatoes.com"}),
    "metacritic": frozenset({"metacritic.com", "www.metacritic.com"}),
    "letterboxd": frozenset({"letterboxd.com", "www.letterboxd.com", "boxd.it"}),
    "trakt": frozenset({"trakt.tv", "www.trakt.tv"}),
}


def _url(source: str, raw: Any) -> str | None:
    """A safe link for ``source`` or None: https only, exact allowlisted host, no credentials."""
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7F or c == "\\" for c in raw):
        return None
    base = _URL_BASES.get(source)
    if raw.startswith("/") and not raw.startswith("//"):
        return base + raw if base else None
    hosts = _URL_HOSTS.get(source)
    if not hosts:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return None
    if port not in (None, 443) or (parts.hostname or "") not in hosts or "@" in parts.netloc:
        return None
    return raw


def sanitize(ratings: Any) -> dict[str, dict[str, Any]]:
    """Re-validate the link of every cached entry (rows written before validation may hold anything)."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(ratings, dict):
        return out
    for source, entry in ratings.items():
        if source in SOURCES and isinstance(entry, dict):
            out[source] = {**entry, "url": _url(source, entry.get("url"))}
    return out


def parse(data: Any) -> dict[str, dict[str, Any]]:
    """MDBList item response -> {source: {"value", "votes", "url"}}; sources without a value are left out."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(data, dict):
        return out
    by_name = {r.get("source"): r for r in data.get("ratings") or [] if isinstance(r, dict)}
    for key, names in SOURCES.items():
        for name in names:
            entry = by_name.get(name)
            if not entry or entry.get("value") is None:
                continue
            try:
                value = float(entry["value"])
            except (TypeError, ValueError):
                continue
            votes = entry.get("votes")
            out[key] = {
                "value": value,
                "votes": int(votes) if isinstance(votes, (int, float)) else None,
                "url": _url(key, entry.get("url")),
            }
            break
    return out


async def resolve_api_key(db: AsyncSession, user_id: int) -> str | None:
    """The user's own MDBList key, else the admin's global one."""
    user_key = (await db.execute(
        select(UserSettings.mdblist_api_key).where(UserSettings.user_id == user_id)
    )).scalar_one_or_none()
    if user_key:
        return user_key
    return (await db.execute(
        select(GlobalSettings.mdblist_api_key).where(GlobalSettings.id == 1)
    )).scalar_one_or_none()


async def _load(db: AsyncSession, media_type: str, tmdb_id: int) -> ExternalRating | None:
    return (await db.execute(
        select(ExternalRating).where(ExternalRating.media_type == media_type, ExternalRating.tmdb_id == tmdb_id)
    )).scalar_one_or_none()


async def _fetch_and_store(api_key: str, media_type: str, tmdb_id: int) -> dict[str, dict[str, Any]] | None:
    """One MDBList call + upsert. Runs in its own session so it can outlive the request that started it."""
    global _paused_until
    try:
        data = await mdblist_client._request_json(
            "GET", f"/tmdb/{media_type}/{tmdb_id}", api_key,
            ignore_statuses={404}, rate_limit_retries=0,
        )
    except mdblist_client.MDBListDailyLimitError:
        _paused_until = time.monotonic() + DAILY_LIMIT_PAUSE_SECONDS
        logger.info("MDBList daily limit reached; external ratings paused for an hour")
        return None
    except mdblist_client.MDBListAPIError as exc:
        if "(429)" in str(exc):
            _paused_until = time.monotonic() + RATE_LIMIT_PAUSE_SECONDS
        if "(401)" in str(exc) or "(403)" in str(exc):
            _key_rejected.set(True)
        logger.debug("External ratings fetch failed for %s/%s: %s", media_type, tmdb_id, exc)
        return None

    ratings = parse(data)
    from db import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        stmt = insert(ExternalRating).values(
            media_type=media_type, tmdb_id=tmdb_id, ratings=ratings, fetched_at=utcnow(),
        ).on_conflict_do_update(
            constraint="uq_external_ratings_title",
            set_={"ratings": ratings, "fetched_at": utcnow()},
        )
        await session.execute(stmt)
        await session.commit()
    return ratings


def _paused() -> bool:
    return time.monotonic() < _paused_until


def _bulk_gate() -> asyncio.Semaphore:
    """One limit for all bulk fetches of the process, not per request: repeated
    calls while MDBList hangs must not pile up more and more open requests."""
    global _bulk_gate_sem, _bulk_gate_loop
    loop = asyncio.get_running_loop()
    if _bulk_gate_sem is None or _bulk_gate_loop is not loop:
        _bulk_gate_sem, _bulk_gate_loop = asyncio.Semaphore(BULK_CONCURRENCY), loop
    return _bulk_gate_sem


async def _gated_fetch(api_key: str, media_type: str, tmdb_id: int, bulk: bool):
    if not bulk:
        return await _fetch_and_store(api_key, media_type, tmdb_id)
    async with _bulk_gate():
        # A 429 earlier in the same bulk batch sets the pause; the rest of the
        # batch must not keep hitting MDBList.
        if _paused():
            return None
        # Noted here, where the fetch ends, so a fetch that outlives the bulk
        # request (MDBList timeout is 60 s) still counts.
        _key_rejected.set(False)
        try:
            result = await _fetch_and_store(api_key, media_type, tmdb_id)
        except Exception:
            _bulk_failed_at[(media_type, tmdb_id)] = time.monotonic()
            raise
        # A pause is no failure of the title, and neither is MDBList rejecting
        # one user's key: the memory is shared by everyone.
        if result is None and not _paused() and not _key_rejected.get():
            _bulk_failed_at[(media_type, tmdb_id)] = time.monotonic()
        return result


def _log_failure(task: asyncio.Task) -> None:
    # A fetch can outlive the request that started it; log its error instead
    # of asyncio's "exception was never retrieved".
    if not task.cancelled() and task.exception() is not None:
        logger.warning("External ratings fetch failed: %s", type(task.exception()).__name__)


def _start_fetch(api_key: str, media_type: str, tmdb_id: int, bulk: bool = False) -> asyncio.Task:
    """Join the fetch already running for this title, else start one (page views and bulk calls share it)."""
    key = (media_type, tmdb_id)
    task = _inflight.get(key)
    if task is None:
        task = asyncio.get_running_loop().create_task(_gated_fetch(api_key, media_type, tmdb_id, bulk))
        _inflight[key] = task
        task.add_done_callback(lambda _t, k=key: _inflight.pop(k, None))
        task.add_done_callback(_log_failure)
    return task


async def get_ratings(
    db: AsyncSession, api_key: str | None, media_type: str, tmdb_id: int,
) -> dict[str, dict[str, Any]]:
    """All cached sources for a title, refreshing from MDBList when stale.

    Never waits more than FETCH_WAIT_SECONDS for MDBList: on timeout the old
    values (or {}) are returned and the fetch finishes in the background.
    """
    row = await _load(db, media_type, tmdb_id)
    cached = sanitize(row.ratings) if row else {}
    if row and utcnow() - row.fetched_at < FRESH_FOR:
        return cached
    if not api_key or _paused():
        return cached

    task = _start_fetch(api_key, media_type, tmdb_id)
    try:
        fresh = await asyncio.wait_for(asyncio.shield(task), FETCH_WAIT_SECONDS)
    except asyncio.TimeoutError:
        return cached
    return cached if fresh is None else sanitize(fresh)


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat() + "Z"


async def bulk_ratings(
    db: AsyncSession, api_key: str | None, media_type: str, tmdb_ids: list[int],
) -> dict[str, Any]:
    """Every source for many titles, plus which titles are still to come.

    Returns::

        {"titles": {"550": {"ratings": {...}, "fetched_at": "2026-12-02T10:00:00Z"}},
         "pending": [603], "has_api_key": True}

    ``titles`` holds every title with a stored row (``ratings`` may be {} when
    MDBList knows no value). ``pending`` lists titles that are missing or older
    than BULK_FRESH_FOR and were not refreshed by this call (beyond the limit,
    still running, failed lately, or paused); without an MDBList key nothing
    can be fetched, so it stays empty.
    """
    ids = sorted(set(tmdb_ids))
    # Plain values, no ORM objects: the transaction is ended below, before the
    # wait, and nothing may lazy-load from it afterwards.
    stored: dict[int, datetime] = {}
    titles: dict[str, dict[str, Any]] = {}
    if ids:
        for tmdb_id, ratings, fetched_at in (await db.execute(
            select(ExternalRating.tmdb_id, ExternalRating.ratings, ExternalRating.fetched_at).where(
                ExternalRating.media_type == media_type, ExternalRating.tmdb_id.in_(ids),
            )
        )).all():
            stored[tmdb_id] = fetched_at
            titles[str(tmdb_id)] = {"ratings": sanitize(ratings), "fetched_at": _iso(fetched_at)}

    now = utcnow()
    due = [i for i in ids if i not in stored or now - stored[i] >= BULK_FRESH_FOR]
    if not api_key:
        return {"titles": titles, "pending": [], "has_api_key": False}

    # A title whose fetch failed lately waits BULK_RETRY_AFTER_SECONDS;
    # otherwise a few titles that always fail (MDBList 5xx, timeouts) would
    # take the front of every call and starve all the others.
    clock = time.monotonic()
    for key in [k for k, at in _bulk_failed_at.items() if clock - at >= BULK_RETRY_AFTER_SECONDS]:
        del _bulk_failed_at[key]
    ready = [i for i in due if (media_type, i) not in _bulk_failed_at]
    if not ready:
        return {"titles": titles, "pending": due, "has_api_key": True}

    # Missing titles first (nothing to show yet), then the oldest rows.
    ready.sort(key=lambda i: (i in stored, stored.get(i, now), i))
    batch = ready[:BULK_FETCH_LIMIT]
    pending = set(due) - set(batch)

    # Waiting on MDBList must not hold a pooled connection: end the read-only
    # transaction first (fetches write through their own sessions).
    await db.rollback()

    tasks = {tmdb_id: _start_fetch(api_key, media_type, tmdb_id, bulk=True) for tmdb_id in batch}
    done, _ = await asyncio.wait(set(tasks.values()), timeout=BULK_WAIT_SECONDS)
    fetched_at = _iso(utcnow())
    for tmdb_id, task in tasks.items():
        fresh = None
        if task in done and not task.cancelled() and task.exception() is None:
            fresh = task.result()
        if fresh is None:
            # Still running, failed, or skipped by a pause: the old row (if
            # any) stays in ``titles`` and the title is asked for again later.
            pending.add(tmdb_id)
        else:
            # {} is a real answer (MDBList knows no rating), stored like any other.
            titles[str(tmdb_id)] = {"ratings": sanitize(fresh), "fetched_at": fetched_at}
    return {"titles": titles, "pending": sorted(pending), "has_api_key": True}


async def cached_map(db: AsyncSession, source: str) -> tuple[dict[str, float], list[str], list[str]]:
    """Every cached value of one source from the last KEEP_FOR, for the page bootstrap.

    Returns (values, stale, missing) with keys like "m123" (movie) / "s45" (show):
    values  - {"m123": 94.0}
    stale   - older than FRESH_FOR: shown, but refreshed by the browser when visible
    missing - fetched, but MDBList has no value for this source (badge falls back to TMDB)
    """
    now = utcnow()
    rows = (await db.execute(
        select(ExternalRating.media_type, ExternalRating.tmdb_id, ExternalRating.ratings, ExternalRating.fetched_at)
        .where(ExternalRating.fetched_at >= now - KEEP_FOR)
    )).all()
    values: dict[str, float] = {}
    stale: list[str] = []
    missing: list[str] = []
    for media_type, tmdb_id, ratings, fetched_at in rows:
        short = ("m" if media_type == "movie" else "s") + str(tmdb_id)
        entry = (ratings or {}).get(source)
        if entry and entry.get("value") is not None:
            values[short] = entry["value"]
        else:
            missing.append(short)
        if now - fetched_at >= FRESH_FOR:
            stale.append(short)
    return values, stale, missing
