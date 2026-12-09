"""Trakt.tv API client.

Uses the Device Authentication flow — no redirect URI needed.
Trakt uses TMDB IDs natively, so no external ID mapping is required.

Rate limits: 1000 requests per 5 minutes per user.
"""

import asyncio
import base64
import hashlib
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

import httpx

from core.rating_scale import to_whole_rating

logger = logging.getLogger(__name__)

TRAKT_BASE = "https://api.trakt.tv"
# Sign-in (device code, token refresh, revoke) runs on auth.trakt.tv. Trakt
# enforces this from 2027-02-01; logins via api.trakt.tv may then fail
# (trakt/trakt-api discussion #1031). Data calls stay on TRAKT_BASE.
TRAKT_AUTH_BASE = "https://auth.trakt.tv"
TIMEOUT = 30.0
PAGE_SIZE = 250

def _iso_utc(value: datetime) -> str:
    """Format a datetime as ISO-8601 UTC with millisecond precision.

    WatchEvent timestamps are stored as naive UTC values. Millisecond precision
    matches Trakt's history responses and keeps local/remote idempotency keys stable.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _history_watched_at(value: Optional[datetime]) -> str:
    """Serialize a Trakt history date, preserving an explicitly unknown date."""
    return _iso_utc(value) if value is not None else "unknown"


async def _get_all_pages(
    client: httpx.AsyncClient,
    path: str,
    headers: dict,
    extra_params: dict[str, str] | None = None,
) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        params = dict(extra_params or {})
        params.update({"page": page, "limit": PAGE_SIZE})
        response = await client.get(
            f"{TRAKT_BASE}{path}",
            headers=headers,
            params=params,
        )
        response.raise_for_status()
        page_items = response.json()
        if not isinstance(page_items, list):
            raise TypeError(f"Trakt {path} returned a non-list response")
        items.extend(page_items)

        if not page_items:
            return items
        try:
            page_count = int(response.headers.get("X-Pagination-Page-Count", page))
        except (TypeError, ValueError):
            page_count = page
        if page >= page_count:
            return items
        page += 1


def _headers(client_id: str, access_token: Optional[str] = None) -> dict:
    h = {
        "Content-Type": "application/json",
        "trakt-api-version": "2",
        "trakt-api-key": client_id,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


# ── Device Authentication ─────────────────────────────────────────────────────
#
# Trakt deprecated the client secret on 2026-10-01 and new API apps don't get
# one (#457). The secret is optional on every /oauth body, so it is only sent
# when the user has one. Apps without one use PKCE: a random verifier, whose
# S256 challenge goes with the device code request and the verifier itself
# with the device token request.


def _with_secret(body: dict, client_secret: Optional[str]) -> dict:
    if client_secret:
        body["client_secret"] = client_secret
    return body


def new_pkce_verifier() -> str:
    """43-128 chars from the unreserved set, per RFC 7636 / Trakt's PKCE guide."""
    return secrets.token_urlsafe(64)[:96]


def pkce_challenge(verifier: str) -> str:
    """S256 challenge: base64url(SHA-256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def start_device_auth(client_id: str, code_verifier: Optional[str] = None) -> dict:
    """Start the device authentication flow.

    Returns: {device_code, user_code, verification_url, expires_in, interval}
    """
    body: dict = {"client_id": client_id}
    if code_verifier:
        body["code_challenge"] = pkce_challenge(code_verifier)
        body["code_challenge_method"] = "S256"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_AUTH_BASE}/oauth/device/code",
            json=body,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()


async def poll_device_token(
    client_id: str, client_secret: Optional[str], device_code: str, code_verifier: Optional[str] = None,
) -> Optional[dict]:
    """Poll for the device token.

    Returns token dict on success, None if still pending (authorization_pending / slow_down).
    Raises httpx.HTTPStatusError on permanent failure (expired / denied).
    """
    body = _with_secret({"code": device_code, "client_id": client_id}, client_secret)
    if code_verifier:
        body["code_verifier"] = code_verifier
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_AUTH_BASE}/oauth/device/token",
            json=body,
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in (400, 429):
            # 400 = authorization_pending / slow_down — keep polling
            return None
        resp.raise_for_status()
        return None


async def refresh_access_token(client_id: str, client_secret: Optional[str], refresh_token: str) -> dict:
    """Exchange a refresh token for a new access token. Trakt rotates refresh
    tokens: the one sent here is spent, so callers must store the new one."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_AUTH_BASE}/oauth/token",
            json=_with_secret({
                "refresh_token": refresh_token,
                "client_id": client_id,
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                "grant_type": "refresh_token",
            }, client_secret),
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()


async def revoke_token(client_id: str, client_secret: Optional[str], access_token: str) -> None:
    """Revoke an access token (disconnect)."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            await client.post(
                f"{TRAKT_AUTH_BASE}/oauth/revoke",
                json=_with_secret({
                    "token": access_token,
                    "client_id": client_id,
                }, client_secret),
                headers={"Content-Type": "application/json"},
            )
    except Exception as exc:
        logger.warning("Failed to revoke Trakt token: %s", exc)


async def validate_token(client_id: str, access_token: str) -> bool:
    """Return True if the token is valid."""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            resp = await client.get(
                f"{TRAKT_BASE}/users/me",
                headers=_headers(client_id, access_token),
            )
            return resp.status_code == 200
    except Exception:
        return False


# ── User Data Fetching ────────────────────────────────────────────────────────

async def get_history_movies(
    client_id: str,
    access_token: str,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> list[dict]:
    """Fetch individual movie plays, optionally bounded by a UTC time window."""
    params = {
        key: _iso_utc(value)
        for key, value in (("start_at", start_at), ("end_at", end_at))
        if value is not None
    }
    async with httpx.AsyncClient(timeout=60.0) as client:
        return await _get_all_pages(
            client,
            "/sync/history/movies",
            _headers(client_id, access_token),
            params,
        )


async def get_history_episodes(
    client_id: str,
    access_token: str,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> list[dict]:
    """Fetch individual episode plays, optionally bounded by a UTC time window."""
    params = {
        key: _iso_utc(value)
        for key, value in (("start_at", start_at), ("end_at", end_at))
        if value is not None
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        return await _get_all_pages(
            client,
            "/sync/history/episodes",
            _headers(client_id, access_token),
            params,
        )


async def get_ratings(client_id: str, access_token: str) -> dict:
    """Fetch every page of movie, show, season, and episode ratings."""

    async def _fetch(path: str) -> list[dict]:
        async with httpx.AsyncClient(timeout=60.0) as client:
            return await _get_all_pages(
                client,
                path,
                _headers(client_id, access_token),
            )

    movies, shows, seasons, episodes = await asyncio.gather(
        _fetch("/sync/ratings/movies"),
        _fetch("/sync/ratings/shows"),
        _fetch("/sync/ratings/seasons"),
        _fetch("/sync/ratings/episodes"),
    )
    return {"movies": movies, "shows": shows, "seasons": seasons, "episodes": episodes}


async def get_collection(client_id: str, access_token: str) -> dict:
    """Fetch the user's Trakt collection (movies + shows with nested seasons/
    episodes). Used to dedup the outbound collection push so a steady-state run
    re-sends nothing (#327)."""
    async def _fetch(path: str) -> list[dict]:
        async with httpx.AsyncClient(timeout=120.0) as client:
            return await _get_all_pages(client, path, _headers(client_id, access_token))

    movies, shows = await asyncio.gather(
        _fetch("/sync/collection/movies"),
        _fetch("/sync/collection/shows"),
    )
    return {"movies": movies, "shows": shows}


# ── Outbound Push ─────────────────────────────────────────────────────────────

async def add_to_history_batch(
    client_id: str,
    access_token: str,
    movies: list[tuple[int, Optional[datetime]]],
    episodes: list[tuple[int, int, int, Optional[datetime]]],
) -> None:
    """Add multiple movies and/or episodes to Trakt history in a single API call.

    ``watched_at=None`` is serialized as Trakt's ``unknown`` sentinel so the
    item is marked watched without inventing a watch date.
    """
    if not movies and not episodes:
        return
    body: dict = {}
    if movies:
        body["movies"] = [
            {"ids": {"tmdb": tmdb_id}, "watched_at": _history_watched_at(watched_at)}
            for tmdb_id, watched_at in movies
        ]
    if episodes:
        shows_map: dict[int, dict[int, list[tuple[int, Optional[datetime]]]]] = {}
        for show_tmdb_id, season, ep_num, watched_at in episodes:
            shows_map.setdefault(show_tmdb_id, {}).setdefault(season, []).append((ep_num, watched_at))
        body["shows"] = [
            {
                "ids": {"tmdb": show_tmdb_id},
                "seasons": [
                    {
                        "number": season,
                        "episodes": [
                            {"number": n, "watched_at": _history_watched_at(watched_at)}
                            for n, watched_at in eps
                        ],
                    }
                    for season, eps in seasons.items()
                ],
            }
            for show_tmdb_id, seasons in shows_map.items()
        ]
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/history",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()



async def add_to_collection_batch(
    client_id: str,
    access_token: str,
    movies: list[int],
    episodes: list[tuple[int, int, int]],
) -> None:
    """Add multiple movies and/or episodes to Trakt collection in a single API call.

    episodes: list of (show_tmdb_id, season_number, episode_number)
    """
    if not movies and not episodes:
        return
    body: dict = {}
    if movies:
        body["movies"] = [{"ids": {"tmdb": tmdb_id}} for tmdb_id in movies]
    if episodes:
        shows_map: dict[int, dict[int, list[int]]] = {}
        for show_tmdb_id, season, ep_num in episodes:
            shows_map.setdefault(show_tmdb_id, {}).setdefault(season, []).append(ep_num)
        body["shows"] = [
            {
                "ids": {"tmdb": show_tmdb_id},
                "seasons": [
                    {"number": season, "episodes": [{"number": n} for n in eps]}
                    for season, eps in seasons.items()
                ],
            }
            for show_tmdb_id, seasons in shows_map.items()
        ]
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/collection",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_from_collection_batch(
    client_id: str,
    access_token: str,
    movies: list[int],
    episodes: list[tuple[int, int, int]],
) -> None:
    """Remove multiple movies and/or episodes from Trakt collection in a single API call.

    episodes: list of (show_tmdb_id, season_number, episode_number)
    """
    if not movies and not episodes:
        return
    body: dict = {}
    if movies:
        body["movies"] = [{"ids": {"tmdb": tmdb_id}} for tmdb_id in movies]
    if episodes:
        shows_map: dict[int, dict[int, list[int]]] = {}
        for show_tmdb_id, season, ep_num in episodes:
            shows_map.setdefault(show_tmdb_id, {}).setdefault(season, []).append(ep_num)
        body["shows"] = [
            {
                "ids": {"tmdb": show_tmdb_id},
                "seasons": [
                    {"number": season, "episodes": [{"number": n} for n in eps]}
                    for season, eps in seasons.items()
                ],
            }
            for show_tmdb_id, seasons in shows_map.items()
        ]
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/collection/remove",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def set_ratings_batch(
    client_id: str,
    access_token: str,
    movie_ratings: list[tuple[int, float]],
    show_ratings: list[tuple[int, float]],
    season_ratings: list[tuple[int, float]] | None = None,
) -> None:
    """Set movie, show, and season ratings in a single API call.

    Each tuple contains the TMDB identifier for that media object and its rating.
    A season TMDB identifier is distinct from its parent show's TMDB identifier.
    """
    season_ratings = season_ratings or []
    if not movie_ratings and not show_ratings and not season_ratings:
        return
    body: dict = {}
    if movie_ratings:
        body["movies"] = [
            {"rating": to_whole_rating(rating), "ids": {"tmdb": tmdb_id}}
            for tmdb_id, rating in movie_ratings
        ]
    if show_ratings:
        body["shows"] = [
            {"rating": to_whole_rating(rating), "ids": {"tmdb": tmdb_id}}
            for tmdb_id, rating in show_ratings
        ]
    if season_ratings:
        body["seasons"] = [
            {"rating": to_whole_rating(rating), "ids": {"tmdb": tmdb_id}}
            for tmdb_id, rating in season_ratings
        ]
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_ratings_batch(
    client_id: str,
    access_token: str,
    movie_tmdb_ids: list[int],
    show_tmdb_ids: list[int],
    season_tmdb_ids: list[int],
) -> None:
    """Remove movie, show, and season ratings in one API call."""
    if not movie_tmdb_ids and not show_tmdb_ids and not season_tmdb_ids:
        return
    body: dict = {}
    if movie_tmdb_ids:
        body["movies"] = [{"ids": {"tmdb": tmdb_id}} for tmdb_id in movie_tmdb_ids]
    if show_tmdb_ids:
        body["shows"] = [{"ids": {"tmdb": tmdb_id}} for tmdb_id in show_tmdb_ids]
    if season_tmdb_ids:
        body["seasons"] = [{"ids": {"tmdb": tmdb_id}} for tmdb_id in season_tmdb_ids]
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings/remove",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def add_movie_to_history(
    client_id: str,
    access_token: str,
    tmdb_id: int,
    watched_at: Optional[datetime] = None,
) -> None:
    """Mark a movie as watched on Trakt, optionally without a known date."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/history",
            json={"movies": [{"ids": {"tmdb": tmdb_id}, "watched_at": _history_watched_at(watched_at)}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_movie_from_history(client_id: str, access_token: str, tmdb_id: int) -> None:
    """Mark a movie as unwatched on Trakt."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/history/remove",
            json={"movies": [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def add_episode_to_history(
    client_id: str,
    access_token: str,
    show_tmdb_id: int,
    season_number: int,
    episode_number: int,
    watched_at: Optional[datetime] = None,
) -> None:
    """Mark an episode as watched on Trakt, optionally without a known date."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/history",
            json={
                "shows": [{
                    "ids": {"tmdb": show_tmdb_id},
                    "seasons": [{
                        "number": season_number,
                        "episodes": [{
                            "number": episode_number,
                            "watched_at": _history_watched_at(watched_at),
                        }],
                    }],
                }]
            },
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_episode_from_history(
    client_id: str,
    access_token: str,
    show_tmdb_id: int,
    season_number: int,
    episode_number: int,
) -> None:
    """Mark an episode as unwatched on Trakt."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/history/remove",
            json={
                "shows": [{
                    "ids": {"tmdb": show_tmdb_id},
                    "seasons": [{
                        "number": season_number,
                        "episodes": [{"number": episode_number}],
                    }],
                }]
            },
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def set_movie_rating(
    client_id: str, access_token: str, tmdb_id: int, rating: float
) -> None:
    """Rate a movie on Trakt (1–10 scale)."""
    trakt_rating = to_whole_rating(rating)
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings",
            json={"movies": [{"rating": trakt_rating, "ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_movie_rating(client_id: str, access_token: str, tmdb_id: int) -> None:
    """Remove a movie rating on Trakt."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings/remove",
            json={"movies": [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def get_user_lists(client_id: str, access_token: str) -> list[dict]:
    """Fetch the authenticated user's personal lists.

    Returns list of: {name, description, slug, item_count, ...}
    """
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(
            f"{TRAKT_BASE}/users/me/lists",
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()
        return resp.json()


async def get_list_items(client_id: str, access_token: str, list_slug: str) -> list[dict]:
    """Fetch items in a user's personal list.

    Returns list of: {type, movie: {title, ids: {tmdb}}, show: {title, ids: {tmdb}}}
    """
    async with httpx.AsyncClient(timeout=60.0) as client:
        # Trakt marks this endpoint "pagination optional", but large lists come
        # back capped at one page (~100 items) unless page/limit are requested
        # explicitly - a single unpaginated GET silently truncates (see #193).
        return await _get_all_pages(
            client,
            f"/users/me/lists/{list_slug}/items",
            _headers(client_id, access_token),
        )


async def get_watchlist(client_id: str, access_token: str) -> list[dict]:
    """Fetch the user's watchlist (movies + shows combined).

    Returns list of: {type, movie: {title, ids: {tmdb}}, show: {title, ids: {tmdb}}}
    """
    async def _fetch(kind: str) -> list:
        async with httpx.AsyncClient(timeout=60.0) as client:
            # See the matching comment in get_list_items (#193) - same silent
            # truncation risk for a watchlist over ~100 items.
            return await _get_all_pages(
                client,
                f"/sync/watchlist/{kind}",
                _headers(client_id, access_token),
            )

    movies, shows = await asyncio.gather(_fetch("movies"), _fetch("shows"))
    return movies + shows


async def add_to_watchlist(client_id: str, access_token: str, media_type: str, tmdb_id: int) -> None:
    """Add a movie or show to the user's watchlist. media_type must be 'movies' or 'shows'."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/watchlist",
            json={media_type: [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_from_watchlist(client_id: str, access_token: str, media_type: str, tmdb_id: int) -> None:
    """Remove a movie or show from the user's watchlist. media_type must be 'movies' or 'shows'."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/watchlist/remove",
            json={media_type: [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def update_watchlist(
    client_id: str, access_token: str, items: dict[str, list[dict]], *, remove: bool = False,
) -> dict:
    """Add (or remove) many movies/shows in one call - items is
    {"movies": [{"ids": {"tmdb": 1}}], "shows": [...]}. Returns Trakt's
    response, whose "not_found" lists the items it couldn't match."""
    path = "/sync/watchlist/remove" if remove else "/sync/watchlist"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(f"{TRAKT_BASE}{path}", json=items, headers=_headers(client_id, access_token))
        resp.raise_for_status()
        return resp.json() if resp.content else {}


async def add_to_list(client_id: str, access_token: str, list_slug: str, media_type: str, tmdb_id: int) -> None:
    """Add a movie or show to a Trakt list.

    media_type must be 'movies' or 'shows'.
    """
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/users/me/lists/{list_slug}/items",
            json={media_type: [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_from_list(client_id: str, access_token: str, list_slug: str, media_type: str, tmdb_id: int) -> None:
    """Remove a movie or show from a Trakt list.

    media_type must be 'movies' or 'shows'.
    """
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/users/me/lists/{list_slug}/items/remove",
            json={media_type: [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )


async def add_season_to_list(client_id: str, access_token: str, list_slug: str, season_tmdb_id: int) -> None:
    """Add a season to a Trakt list, keyed by the season's own TMDB id (distinct
    from its parent show's TMDB id) - same body shape set_ratings_batch uses."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/users/me/lists/{list_slug}/items",
            json={"seasons": [{"ids": {"tmdb": season_tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_season_from_list(client_id: str, access_token: str, list_slug: str, season_tmdb_id: int) -> None:
    """Remove a season from a Trakt list, keyed by the season's own TMDB id."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/users/me/lists/{list_slug}/items/remove",
            json={"seasons": [{"ids": {"tmdb": season_tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )


async def set_show_rating(
    client_id: str, access_token: str, tmdb_id: int, rating: float
) -> None:
    """Rate a show on Trakt."""
    trakt_rating = to_whole_rating(rating)
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings",
            json={"shows": [{"rating": trakt_rating, "ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()

async def set_season_rating(
    client_id: str,
    access_token: str,
    season_tmdb_id: int,
    rating: float,
) -> None:
    """Rate a season on Trakt using its TMDB season identifier."""
    trakt_rating = to_whole_rating(rating)
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings",
            json={"seasons": [{"rating": trakt_rating, "ids": {"tmdb": season_tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_season_rating(
    client_id: str,
    access_token: str,
    season_tmdb_id: int,
) -> None:
    """Remove a season rating from Trakt."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings/remove",
            json={"seasons": [{"ids": {"tmdb": season_tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()



async def remove_show_rating(client_id: str, access_token: str, tmdb_id: int) -> None:
    """Remove a show rating on Trakt."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/sync/ratings/remove",
            json={"shows": [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def get_dropped_shows(client_id: str, access_token: str) -> list[dict]:
    """Fetch the user's dropped shows via the hidden-items API.

    Returns list of: {hidden_at, type: "show", show: {title, ids: {tmdb}}}
    """
    async with httpx.AsyncClient(timeout=60.0) as client:
        return await _get_all_pages(client, "/users/hidden/dropped", _headers(client_id, access_token))


async def add_to_hidden(client_id: str, access_token: str, section: str, tmdb_id: int) -> None:
    """Hide a show for a section of the hidden-items API ('dropped' is
    shows-only - the same mechanism behind Trakt's own "Drop Show" button)."""
    await add_to_hidden_batch(client_id, access_token, section, [tmdb_id])


async def add_to_hidden_batch(client_id: str, access_token: str, section: str, tmdb_ids: list[int]) -> None:
    """add_to_hidden for multiple shows in one request (used by the scheduled
    push to reconcile dropped state - see #329)."""
    if not tmdb_ids:
        return
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/users/hidden/{section}",
            json={"shows": [{"ids": {"tmdb": tmdb_id}} for tmdb_id in tmdb_ids]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def remove_from_hidden(client_id: str, access_token: str, section: str, tmdb_id: int) -> None:
    """Unhide a show from a section of the hidden-items API."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/users/hidden/{section}/remove",
            json={"shows": [{"ids": {"tmdb": tmdb_id}}]},
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def scrobble_movie(
    client_id: str,
    access_token: str,
    action: str,
    tmdb_id: int,
    progress: float,
    title: Optional[str] = None,
    year: Optional[int] = None,
) -> None:
    """Scrobble a movie to Trakt. action is 'start', 'pause', or 'stop'."""
    body: dict = {
        "movie": {"ids": {"tmdb": tmdb_id}},
        "progress": round(min(100.0, max(0.0, progress)), 1),
    }
    if title:
        body["movie"]["title"] = title
    if year:
        body["movie"]["year"] = year
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/scrobble/{action}",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


async def scrobble_episode(
    client_id: str,
    access_token: str,
    action: str,
    season_number: int,
    episode_number: int,
    progress: float,
    show_tmdb_id: Optional[int] = None,
    show_title: Optional[str] = None,
    episode_tmdb_id: Optional[int] = None,
) -> None:
    """Scrobble an episode to Trakt. action is 'start', 'pause', or 'stop'."""
    episode_ids: dict = {}
    if episode_tmdb_id:
        episode_ids["tmdb"] = episode_tmdb_id
    body: dict = {
        "episode": {
            "season": season_number,
            "number": episode_number,
            **({"ids": episode_ids} if episode_ids else {}),
        },
        "progress": round(min(100.0, max(0.0, progress)), 1),
    }
    show_payload: dict = {}
    if show_tmdb_id:
        show_payload["ids"] = {"tmdb": show_tmdb_id}
    if show_title:
        show_payload["title"] = show_title
    if show_payload:
        body["show"] = show_payload
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{TRAKT_BASE}/scrobble/{action}",
            json=body,
            headers=_headers(client_id, access_token),
        )
        resp.raise_for_status()


# ── Public comments (Trakt's own community comments, not the user's) ──────────

_COMMENT_SORTS = {"newest", "oldest", "likes", "replies", "highest", "lowest", "plays"}


async def resolve_trakt_id(client_id: str, id_type: str, id_value, media_type: str) -> Optional[str]:
    """Resolve an external id (tmdb or tvdb) to a Trakt slug for media_type
    ('movie' or 'show'). Returns None if Trakt has no match.

    The comments endpoints below take a Trakt-slug, Trakt-id, or IMDB-id in
    their :id path segment - never a raw TMDB/TVDB id - so this is required
    before any comments call for an item Scrob only knows by tmdb_id/tvdb_id.
    """
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(
            f"{TRAKT_BASE}/search/{id_type}/{id_value}",
            params={"type": media_type},
            headers=_headers(client_id),
        )
        resp.raise_for_status()
        results = resp.json()
    for result in results:
        item = result.get(media_type)
        if item:
            slug = item.get("ids", {}).get("slug")
            if slug:
                return slug
    return None


async def _get_comments(client_id: str, path: str, sort: str, page: int, limit: int) -> list[dict]:
    sort = sort if sort in _COMMENT_SORTS else "likes"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.get(
            f"{TRAKT_BASE}{path}/comments/{sort}",
            params={"page": page, "limit": limit},
            headers=_headers(client_id),
        )
        resp.raise_for_status()
        return resp.json()


async def get_movie_comments(client_id: str, movie_id: str, sort: str = "likes", page: int = 1, limit: int = 10) -> list[dict]:
    """movie_id is a Trakt slug/id or IMDB id - see resolve_trakt_id."""
    return await _get_comments(client_id, f"/movies/{movie_id}", sort, page, limit)


async def get_show_comments(client_id: str, show_id: str, sort: str = "likes", page: int = 1, limit: int = 10) -> list[dict]:
    """show_id is a Trakt slug/id or IMDB id - see resolve_trakt_id."""
    return await _get_comments(client_id, f"/shows/{show_id}", sort, page, limit)


async def get_season_comments(client_id: str, show_id: str, season_number: int, sort: str = "likes", page: int = 1, limit: int = 10) -> list[dict]:
    return await _get_comments(client_id, f"/shows/{show_id}/seasons/{season_number}", sort, page, limit)


async def get_episode_comments(
    client_id: str, show_id: str, season_number: int, episode_number: int, sort: str = "likes", page: int = 1, limit: int = 10
) -> list[dict]:
    return await _get_comments(client_id, f"/shows/{show_id}/seasons/{season_number}/episodes/{episode_number}", sort, page, limit)
