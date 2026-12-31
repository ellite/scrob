import asyncio
import contextlib
import logging
import time
from datetime import timedelta
from urllib.parse import urlencode
import httpx
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from core.config import settings
from core.timeutil import utcnow
from db import AsyncSessionLocal
from models.tmdb_cache import TmdbCache

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_BASE_V4 = "https://api.themoviedb.org/4"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

# Errors that are worth retrying (transient). 404/4xx are permanent — don't retry.
# ReadError/WriteError cover a kept-alive connection that went stale (reset by
# TMDB's edge or a NAT/proxy in between): the retry opens a fresh one.
_RETRYABLE = (
    httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError,
    httpx.ReadError, httpx.WriteError,
)

DEFAULT_CACHE_TTL = 1800  # 30 minutes — TMDB metadata/discovery results don't need to be fresher than this
# How long past its TTL a cached response is still served (while it refreshes
# in the background) instead of making the caller wait; same as CREDITS_TTL.
_MAX_STALE = 7 * 24 * 3600

# Crew jobs surfaced in a title's "Crew" tab - a curated allowlist, not a
# department filter: TMDB's "Production" department alone pulls in Casting,
# Production Coordinator, Assistant Director tiers, etc., which is far more
# than a viewer means by "who directed/wrote/produced this".
NOTABLE_CREW_JOBS = {"Director", "Writer", "Screenplay", "Story", "Teleplay", "Producer", "Executive Producer", "Co-Producer"}

# Request-path budget. Kept deliberately tight: these calls sit inside
# page-render fan-outs (home page enrich_with_state, Next Up, etc.), so a wide
# retry window turns "TMDB is unreachable" into a multi-minute hang and a proxy
# 504 instead of a quick fall-back to locally-stored data. The circuit breaker
# below then makes every call after the first failure return instantly.
_HTTP_TIMEOUT = 8.0
_MAX_RETRIES = 1
_BACKOFF_BASE = 1  # seconds; sleep is _BACKOFF_BASE * 2**attempt between tries

# Circuit breaker: after _BREAKER_THRESHOLD consecutive retryable failures,
# short-circuit every _get for _BREAKER_COOLDOWN seconds. _fail_count is not
# reset when the cooldown lapses, so the first probe request that fails again
# re-opens the breaker immediately; a single success resets everything.
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN = 45.0
_breaker_fail_count = 0
_breaker_open_until = 0.0


class TMDBUnavailable(Exception):
    """Raised by _get while the circuit breaker is open (TMDB looks down).
    Callers that already tolerate a missing TMDB response - the metadata
    enrichers, trending rows, etc. - catch this like any other fetch error."""


def _breaker_blocked() -> bool:
    return _breaker_open_until > time.monotonic()


def _breaker_record_success() -> None:
    global _breaker_fail_count, _breaker_open_until
    _breaker_fail_count = 0
    _breaker_open_until = 0.0


def _breaker_record_failure() -> None:
    global _breaker_fail_count, _breaker_open_until
    _breaker_fail_count += 1
    if _breaker_fail_count >= _BREAKER_THRESHOLD:
        _breaker_open_until = time.monotonic() + _BREAKER_COOLDOWN


class _TTLCache:
    """Minimal bounded in-process cache: entries outlive their TTL so _get can
    serve them stale; least recently used evicted on overflow. No shared/multi-worker
    guarantees — fine here since scrob runs a single uvicorn process; this just
    avoids re-hitting TMDB for identical requests within the TTL window, which is
    what was actually making every click slow for users far from TMDB's servers."""

    def __init__(self, maxsize: int = 2000):
        self._store: dict[tuple, tuple[float, dict]] = {}
        self._maxsize = maxsize

    def get(self, key: tuple) -> tuple[float, dict] | None:
        entry = self._store.pop(key, None)
        if entry is not None:
            self._store[key] = entry
        return entry

    def set(self, key: tuple, value: dict, ttl: float) -> None:
        self._store.pop(key, None)
        if len(self._store) >= self._maxsize:
            self._store.pop(next(iter(self._store)))
        self._store[key] = (time.monotonic() + ttl, value)


_cache = _TTLCache()

# One pooled client for the whole process, opened and closed by main.lifespan:
# a client per call rebuilt its TLS context (blocking the event loop) and paid
# DNS + TCP + TLS on every request. httpx only evicts idle connections lazily
# (on the next request), so idle connections TMDB's edge has already closed sit
# half-closed in CLOSE_WAIT until then. Cap max_keepalive_connections (an
# explicit Limits() leaves it unbounded) and keep keepalive_expiry short (#588).
# No connection cap, as before: a pool wait would
# count against _HTTP_TIMEOUT and could trip the breaker.
# http2: over HTTP/1.1 each concurrent request needs its own connection, so a
# fan-out of N requests after the pool went idle opened N connections and did
# N DNS lookups. HTTP/2 multiplexes the whole burst over one connection.
_client: httpx.AsyncClient | None = None


def init_client() -> None:
    global _client
    _client = httpx.AsyncClient(
        http2=True,
        timeout=httpx.Timeout(_HTTP_TIMEOUT),
        limits=httpx.Limits(
            max_connections=None, max_keepalive_connections=5, keepalive_expiry=30.0
        ),
    )


async def close_client() -> None:
    global _client
    # Cleared first: a call racing shutdown falls back instead of using a closed client.
    client, _client = _client, None
    if client is not None:
        await client.aclose()


def get_headers(api_key: str = None) -> dict:
    key = api_key or getattr(settings, 'tmdb_api_key', None)
    if not key:
        return {}
    return {
        "Authorization": f"Bearer {key}",
        "accept": "application/json",
    }


async def _get(
    url: str,
    *,
    headers: dict = None,
    params: dict = None,
    max_retries: int = _MAX_RETRIES,
    cache_ttl: float | None = DEFAULT_CACHE_TTL,
) -> dict:
    """Shared GET helper with retry + exponential backoff for transient failures.

    cache_ttl: seconds to cache the response for, keyed by (url, params) — the
    api_key in `headers` is auth-only and doesn't change TMDB's response content,
    so it's deliberately excluded from the cache key to share hits across users/
    jobs. Pass cache_ttl=None to bypass caching (e.g. validate_api_key, where the
    response genuinely depends on which key was used).

    An entry past its TTL is returned at once and refreshed in the background;
    only one more than _MAX_STALE past it makes the caller wait. A failed
    refresh keeps the old entry, so it keeps serving while TMDB is down. An
    in-memory miss tries the persisted copy in tmdb_cache before TMDB.

    On a miss, raises TMDBUnavailable immediately (no HTTP attempt) while the
    circuit breaker is open — see the _breaker_* helpers above.
    """
    if cache_ttl is None:
        return await _fetch(url, headers, params, max_retries)
    key = (url, tuple(sorted((params or {}).items())))
    entry = _cache.get(key)
    if entry is None and _persists(url) and key not in _inflight:
        # Coalesce cold reads just like TMDB fetches. A cancelled reader must
        # not cancel the lookup for everyone else.
        read = _db_reads.get(key)
        if read is None:
            read = asyncio.create_task(_db_load(key, cache_ttl))
            _db_reads[key] = read
            read.add_done_callback(lambda _: _db_reads.pop(key, None))
        await asyncio.shield(read)
        entry = _cache.get(key)
    if entry is not None:
        expires_at, value = entry
        now = time.monotonic()
        if now < expires_at:
            return value
        if now < expires_at + _MAX_STALE:
            _refresh(key, url, headers, params, max_retries, cache_ttl)
            return value
    return await asyncio.shield(_refresh(key, url, headers, params, max_retries, cache_ttl))


_inflight: dict[tuple, asyncio.Task] = {}


def _refresh(key: tuple, url: str, headers: dict, params: dict, max_retries: int, ttl: float) -> asyncio.Task:
    """The one in-flight fetch for `key`, started if there is none. Concurrent
    callers share it, and as its own task it survives a cancelled caller."""
    task = _inflight.get(key)
    if task is None:
        task = asyncio.create_task(_fetch(url, headers, params, max_retries))
        _inflight[key] = task

        def done(t: asyncio.Task) -> None:
            _inflight.pop(key, None)
            # t.exception() also marks a background failure as retrieved (no asyncio warning).
            if not t.cancelled() and t.exception() is None:
                _cache.set(key, t.result(), ttl)
                if _persists(url) and len(_db_writes) < _MAX_PENDING_WRITES:
                    write = asyncio.create_task(_db_save(key, t.result()))
                    _db_writes.add(write)
                    write.add_done_callback(_db_writes.discard)

        task.add_done_callback(done)
    return task


# Leave connections for normal requests and bound the backlog if Postgres stalls.
_DB_TIMEOUT = 0.25
_db_slots = asyncio.Semaphore(8)
_MAX_PENDING_WRITES = 256
_db_reads: dict[tuple, asyncio.Task] = {}
_db_writes: set[asyncio.Task] = set()
_log = logging.getLogger(__name__)


def _persists(url: str) -> bool:
    # Search keys contain user-entered text.
    return settings.tmdb_cache_persist and "/search/" not in url


def _db_key(key: tuple) -> str:
    return f"{key[0]}?{urlencode(key[1])}"


async def _db_load(key: tuple, ttl: float) -> None:
    async def read():
        async with _db_slots, AsyncSessionLocal() as db:
            return await db.get(TmdbCache, _db_key(key))

    try:
        row = await asyncio.wait_for(read(), _DB_TIMEOUT)
    except Exception:
        _log.debug("TMDB cache read failed", exc_info=True)
        return
    if row is not None and _cache.get(key) is None:
        # Preserve the original expiry across restarts.
        remaining = ttl - (utcnow() - row.fetched_at).total_seconds()
        if remaining > -_MAX_STALE:
            _cache.set(key, row.value, remaining)


async def _db_save(key: tuple, value: dict) -> None:
    fetched_at = utcnow()
    try:
        async with _db_slots, AsyncSessionLocal() as db:
            stmt = insert(TmdbCache).values(key=_db_key(key), value=value, fetched_at=fetched_at)
            await db.execute(stmt.on_conflict_do_update(
                index_elements=[TmdbCache.key],
                set_={"value": stmt.excluded.value, "fetched_at": stmt.excluded.fetched_at},
                where=TmdbCache.fetched_at < stmt.excluded.fetched_at,
            ))
            await db.commit()
    except Exception:
        _log.debug("TMDB cache write failed", exc_info=True)


async def prune_cache(db) -> None:
    if settings.tmdb_cache_persist:
        cutoff = utcnow() - timedelta(seconds=DEFAULT_CACHE_TTL + _MAX_STALE)
        await db.execute(delete(TmdbCache).where(TmdbCache.fetched_at < cutoff))
        await db.commit()


async def _fetch(url: str, headers: dict, params: dict, max_retries: int) -> dict:
    if _breaker_blocked():
        raise TMDBUnavailable("TMDB circuit breaker open")

    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            # No shared client outside the app lifespan (unit tests, scripts).
            async with (contextlib.nullcontext(_client) if _client is not None
                        else httpx.AsyncClient(timeout=httpx.Timeout(_HTTP_TIMEOUT))) as client:
                r = await client.get(url, headers=headers or {}, params=params)
                if r.status_code == 429:
                    wait = int(r.headers.get("Retry-After", 2 ** (attempt + 1)))
                    last_exc = httpx.HTTPStatusError(
                        "429 Too Many Requests", request=r.request, response=r
                    )
                    await asyncio.sleep(wait)
                    continue
                r.raise_for_status()
                data = r.json()
                _breaker_record_success()
                return data
        except _RETRYABLE as e:
            last_exc = e
            if attempt < max_retries:
                await asyncio.sleep(_BACKOFF_BASE * 2 ** attempt)  # 1s, 2s, ...
        except httpx.HTTPStatusError:
            raise  # 4xx/5xx — don't retry, surface immediately
    # Only a genuine connectivity/timeout failure trips the breaker; a 429 just
    # means TMDB is up and throttling us.
    if isinstance(last_exc, _RETRYABLE):
        _breaker_record_failure()
    raise last_exc


async def validate_api_key(api_key: str) -> bool:
    if not api_key:
        return False
    try:
        await _get(f"{TMDB_BASE}/authentication", headers=get_headers(api_key), cache_ttl=None)
        return True
    except Exception:
        return False


async def get_movie(tmdb_id: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    params: dict = {"append_to_response": "credits,release_dates,recommendations,external_ids,keywords"}
    if language:
        params["language"] = language
    return await _get(
        f"{TMDB_BASE}/movie/{tmdb_id}",
        headers=get_headers(api_key),
        params=params,
        cache_ttl=cache_ttl,
    )


def extract_credits_stingers(data: dict) -> tuple[bool, bool]:
    """Returns (has_mid_credits_scene, has_post_credits_scene) from a movie
    response's appended keywords (#319) - TMDB tags these via community-added
    keywords rather than a dedicated field, and only does so for movies."""
    names = {k.get("name", "") for k in (data.get("keywords") or {}).get("keywords", [])}
    return "duringcreditsstinger" in names, "aftercreditsstinger" in names


async def get_show(tmdb_id: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    params: dict = {"append_to_response": "credits,content_ratings,recommendations,external_ids"}
    if language:
        params["language"] = language
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}",
        headers=get_headers(api_key),
        params=params,
        cache_ttl=cache_ttl,
    )


async def get_season(tmdb_id: int, season_number: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    params: dict = {}
    if language:
        params["language"] = language
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}",
        headers=get_headers(api_key),
        params=params or None,
        cache_ttl=cache_ttl,
    )


async def get_episode(tmdb_id: int, season_number: int, episode_number: int, api_key: str = None, language: str | None = None, cache_ttl: float | None = DEFAULT_CACHE_TTL) -> dict:
    # external_ids rides along so enrichment can persist the TVDB episode id
    # (and IMDb id) on the Media row without a second per-episode call.
    params: dict = {"append_to_response": "credits,external_ids"}
    if language:
        params["language"] = language
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}",
        headers=get_headers(api_key),
        params=params,
        cache_ttl=cache_ttl,
    )


async def get_episode_external_ids(
    tmdb_id: int,
    season_number: int,
    episode_number: int,
    api_key: str = None,
) -> dict:
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/season/{season_number}/episode/{episode_number}/external_ids",
        headers=get_headers(api_key),
    )


# TMDB episode-group type ids -> a human label (see #174). 1 is the show's
# regular aired order and is offered separately, so it's excluded by callers.
EPISODE_GROUP_TYPE_LABELS = {
    1: "Original Air Date",
    2: "Absolute Order",
    3: "DVD Order",
    4: "Digital Order",
    5: "Story Arc",
    6: "Production Order",
    7: "TV Order",
}


async def get_episode_groups(
    tmdb_id: int, api_key: str = None, cache_ttl: float | None = DEFAULT_CACHE_TTL
) -> dict:
    """`GET /tv/{id}/episode_groups` - the alternate orderings TMDB has for a
    show. Returns `{"results": [{id, name, type, episode_count, group_count, ...}]}`."""
    return await _get(
        f"{TMDB_BASE}/tv/{tmdb_id}/episode_groups",
        headers=get_headers(api_key),
        cache_ttl=cache_ttl,
    )


async def get_episode_group(
    group_id: str, api_key: str = None, cache_ttl: float | None = DEFAULT_CACHE_TTL
) -> dict:
    """`GET /tv/episode_group/{id}` - one ordering's full structure:
    `{id, name, type, groups: [{order, name, episodes: [{id, season_number,
    episode_number, order, ...}]}]}`. Each episode's season_number/episode_number
    are the canonical TMDB values; `order` is its 0-based slot in the group."""
    return await _get(
        f"{TMDB_BASE}/tv/episode_group/{group_id}",
        headers=get_headers(api_key),
        cache_ttl=cache_ttl,
    )


async def get_trending_movies(time_window: str = "day", page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/trending/movie/{time_window}", headers=get_headers(api_key), params=params)


async def get_trending_shows(time_window: str = "day", page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/trending/tv/{time_window}", headers=get_headers(api_key), params=params)


async def get_show_light(tmdb_id: int, api_key: str = None, language: str | None = None) -> dict:
    """Fetch base show details (includes last_episode_to_air / next_episode_to_air)."""
    params: dict = {}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/tv/{tmdb_id}", headers=get_headers(api_key), params=params or None)


async def get_movie_light(tmdb_id: int, api_key: str = None, language: str | None = None) -> dict:
    """Fetch base movie details without append_to_response (cheaper, used for translation backfill)."""
    params: dict = {}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/movie/{tmdb_id}", headers=get_headers(api_key), params=params or None)


async def get_on_air_today(page: int = 1, api_key: str = None, timezone: str = "UTC") -> dict:
    return await _get(f"{TMDB_BASE}/tv/airing_today", headers=get_headers(api_key), params={"page": page, "timezone": timezone})


async def get_popular_movies(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/movie/popular", headers=get_headers(api_key), params=params)


async def get_top_rated_movies(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/movie/top_rated", headers=get_headers(api_key), params=params)


async def get_popular_shows(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/tv/popular", headers=get_headers(api_key), params=params)


async def get_top_rated_shows(page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/tv/top_rated", headers=get_headers(api_key), params=params)


async def search_multi(q: str, page: int = 1, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"query": q, "include_adult": "false", "page": page}
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/search/multi", headers=get_headers(api_key), params=params)


async def search_movies(q: str, page: int = 1, year: int | None = None, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"query": q, "include_adult": "false", "page": page}
    if year:
        params["primary_release_year"] = year
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/search/movie", headers=get_headers(api_key), params=params)


async def search_shows(q: str, page: int = 1, year: int | None = None, api_key: str = None, language: str | None = None) -> dict:
    params: dict = {"query": q, "include_adult": "false", "page": page}
    if year:
        params["first_air_date_year"] = year
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/search/tv", headers=get_headers(api_key), params=params)


async def search_collection(q: str, page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/search/collection", headers=get_headers(api_key), params={"query": q, "include_adult": "false", "page": page})


async def search_people(q: str, page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/search/person", headers=get_headers(api_key), params={"query": q, "include_adult": "false", "page": page})


async def search_company(q: str, page: int = 1, api_key: str = None) -> dict:
    """Search production companies / studios by name. TMDB has no equivalent
    network-search endpoint (see core/networks.py for how networks are found)."""
    return await _get(f"{TMDB_BASE}/search/company", headers=get_headers(api_key), params={"query": q, "page": page})


def poster_url(path: str, size: str = "w500") -> str | None:
    if not path:
        return None
    return f"{TMDB_IMAGE_BASE}/{size}{path}"


def notable_crew(credits: dict, limit: int = 12, profile_size: str = "w500") -> list[dict]:
    """Director/writer/producer crew for a title's "Crew" tab, deduped by
    person id - a writer-director (e.g. Richard Kelly on Donnie Darko) is one
    entry with a combined job label, not two rows for the same person."""
    by_id: dict[int, dict] = {}
    order: list[int] = []
    for c in credits.get("crew", []):
        job = c.get("job")
        if job not in NOTABLE_CREW_JOBS:
            continue
        pid = c.get("id")
        if pid is None:
            continue
        if pid not in by_id:
            by_id[pid] = {
                "tmdb_id": pid,
                "name": c.get("name"),
                "jobs": [job],
                "profile_path": poster_url(c.get("profile_path"), size=profile_size),
            }
            order.append(pid)
        elif job not in by_id[pid]["jobs"]:
            by_id[pid]["jobs"].append(job)

    result = []
    for pid in order[:limit]:
        entry = by_id[pid]
        result.append({
            "tmdb_id": entry["tmdb_id"],
            "name": entry["name"],
            "job": ", ".join(entry["jobs"]),
            "profile_path": entry["profile_path"],
        })
    return result


async def get_person(person_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/person/{person_id}", headers=get_headers(api_key), params={"append_to_response": "combined_credits"})


async def get_movie_credits(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/credits", headers=get_headers(api_key))


async def get_genre_list(api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/genre/movie/list", headers=get_headers(api_key))


async def get_now_playing(page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/now_playing", headers=get_headers(api_key), params={"page": page})


async def get_upcoming_movies(page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/upcoming", headers=get_headers(api_key), params={"page": page})


async def get_on_air_this_week(page: int = 1, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/tv/on_the_air", headers=get_headers(api_key), params={"page": page})


async def get_movie_recommendations(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/recommendations", headers=get_headers(api_key))


async def get_show_recommendations(show_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/tv/{show_id}/recommendations", headers=get_headers(api_key))


async def discover_movies(
    page: int = 1,
    genre_id: int | None = None,
    genre_ids: list[int] | None = None,  # OR'd via TMDB's "|" syntax; takes priority over genre_id if both given
    without_genre_ids: list[int] | None = None,  # genres to leave out; any match excludes ("|" = OR)
    year: int | None = None,
    min_rating: float | None = None,
    vote_count_min: int | None = None,
    vote_count_max: int | None = None,
    sort_by: str = "popularity.desc",
    watch_provider_id: int | None = None,
    watch_region: str = "US",
    with_original_language: str | None = None,
    with_companies: int | None = None,
    api_key: str = None,
    language: str | None = None,
) -> dict:
    params: dict = {
        "page": page,
        "sort_by": sort_by,
        "include_adult": "false",
        "vote_count.gte": vote_count_min if vote_count_min is not None else 50,
    }
    if genre_ids:
        params["with_genres"] = "|".join(str(g) for g in genre_ids)
    elif genre_id:
        params["with_genres"] = genre_id
    if without_genre_ids:
        params["without_genres"] = "|".join(str(g) for g in without_genre_ids)
    if year:
        params["primary_release_year"] = year
    if min_rating:
        params["vote_average.gte"] = min_rating
    if vote_count_max is not None:
        params["vote_count.lte"] = vote_count_max
    if watch_provider_id is not None:
        params["with_watch_providers"] = watch_provider_id
        params["watch_region"] = watch_region
    if with_original_language:
        params["with_original_language"] = with_original_language
    if with_companies is not None:
        params["with_companies"] = with_companies
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/discover/movie", headers=get_headers(api_key), params=params)


async def discover_shows(
    page: int = 1,
    genre_id: int | None = None,
    genre_ids: list[int] | None = None,  # OR'd via TMDB's "|" syntax; takes priority over genre_id if both given
    without_genre_ids: list[int] | None = None,  # genres to leave out; any match excludes ("|" = OR)
    year: int | None = None,
    min_rating: float | None = None,
    vote_count_min: int | None = None,
    vote_count_max: int | None = None,
    sort_by: str = "popularity.desc",
    status: int | None = None,
    watch_provider_id: int | None = None,
    watch_region: str = "US",
    with_original_language: str | None = None,
    with_networks: int | None = None,
    with_companies: int | None = None,
    api_key: str = None,
    language: str | None = None,
) -> dict:
    params: dict = {
        "page": page,
        "sort_by": sort_by,
        "include_adult": "false",
        "vote_count.gte": vote_count_min if vote_count_min is not None else 50,
    }
    if genre_ids:
        params["with_genres"] = "|".join(str(g) for g in genre_ids)
    elif genre_id:
        params["with_genres"] = genre_id
    if without_genre_ids:
        params["without_genres"] = "|".join(str(g) for g in without_genre_ids)
    if year:
        params["first_air_date_year"] = year
    if min_rating:
        params["vote_average.gte"] = min_rating
    if vote_count_max is not None:
        params["vote_count.lte"] = vote_count_max
    if status is not None:
        params["with_status"] = status
    if watch_provider_id is not None:
        params["with_watch_providers"] = watch_provider_id
        params["watch_region"] = watch_region
    if with_original_language:
        params["with_original_language"] = with_original_language
    if with_networks is not None:
        params["with_networks"] = with_networks
    if with_companies is not None:
        params["with_companies"] = with_companies
    if language:
        params["language"] = language
    return await _get(f"{TMDB_BASE}/discover/tv", headers=get_headers(api_key), params=params)


async def get_collection(collection_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/collection/{collection_id}", headers=get_headers(api_key))


async def get_list(list_id: int, api_key: str = None, page: int = 1) -> dict:
    """TMDB v4 "List" details - GET /4/list/{list_id} (#442). Unlike v3's
    single-page, movie-only /3/list/{list_id}, v4 supports mixed movie/tv
    lists (each result item carries media_type) and paginates at 20 items
    per page - the response's total_pages tells the caller whether to loop.

    v4 also transparently serves legacy v3-created lists (verified against
    a real v3 list, id 1, via both endpoints) - the id space is shared, so
    this one function covers every TMDB list a user might paste a link to.
    Requires the same v4 read-access-token this app already stores as its
    "TMDB API key" (get_headers's Bearer auth already is v4-style)."""
    return await _get(f"{TMDB_BASE_V4}/list/{list_id}", headers=get_headers(api_key), params={"page": page})


async def get_network(network_id: int, api_key: str = None) -> dict:
    """TV network details (name, logo_path, origin_country, homepage)."""
    return await _get(f"{TMDB_BASE}/network/{network_id}", headers=get_headers(api_key))


async def get_company(company_id: int, api_key: str = None) -> dict:
    """Production company details (name, logo_path, origin_country, homepage)."""
    return await _get(f"{TMDB_BASE}/company/{company_id}", headers=get_headers(api_key))


async def get_movie_videos(tmdb_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{tmdb_id}/videos", headers=get_headers(api_key))


async def get_videos(kind: str, tmdb_id: int, api_key: str = None, language: str | None = None) -> dict:
    """Videos for a movie ("movie") or show ("tv"). With `language`, TMDB returns
    only videos tagged with that language - no English fallback."""
    params = {"language": language} if language else None
    return await _get(f"{TMDB_BASE}/{kind}/{tmdb_id}/videos", headers=get_headers(api_key), params=params)


def pick_trailer(videos: list[dict], language: str | None = None) -> dict | None:
    """Best YouTube trailer: official first, then any. With `language` (e.g.
    "pt-BR"), only videos tagged with that language qualify, so a localized
    request never quietly returns the English trailer (#413)."""
    lang = language.split("-")[0].lower() if language else None
    trailers = [
        v for v in videos
        if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("key")
        and (not lang or (v.get("iso_639_1") or "").lower() == lang)
    ]
    return next((v for v in trailers if v.get("official")), trailers[0] if trailers else None)


async def find_by_external_id(external_id: str, source: str, api_key: str = None) -> dict:
    """Find a movie or TV show by an external ID (imdb_id, tvdb_id, etc.)."""
    return await _get(f"{TMDB_BASE}/find/{external_id}", headers=get_headers(api_key), params={"external_source": source})


async def get_external_ids(tmdb_id: int, type: str, api_key: str = None) -> dict:
    """Fetch external IDs (IMDB, TVDB, etc.) for a movie or TV show."""
    path = "movie" if type == "movie" else "tv"
    return await _get(f"{TMDB_BASE}/{path}/{tmdb_id}/external_ids", headers=get_headers(api_key))


async def get_movie_watch_providers(movie_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/movie/{movie_id}/watch/providers", headers=get_headers(api_key))


async def get_show_watch_providers(show_id: int, api_key: str = None) -> dict:
    return await _get(f"{TMDB_BASE}/tv/{show_id}/watch/providers", headers=get_headers(api_key))
