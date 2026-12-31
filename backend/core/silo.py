import asyncio
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator, Optional
from urllib.parse import quote

import httpx
from dateutil import parser

from core.jellyfin import get_jellyfin_tmdb_id, get_jellyfin_tvdb_id

TIMEOUT = httpx.Timeout(120.0)
PUSH_TIMEOUT = httpx.Timeout(15.0)
CHECK_TIMEOUT = httpx.Timeout(10.0)
PAGE_SIZE = 200
BATCH_SIZE = 100
MAX_ATTEMPTS = 5
MAX_RETRY_WAIT = 60.0
REQUIRED_SCOPES = "catalog:read, watch:read, watch:write and libraries:read"

PLAY_SOURCES = frozenset({"playback", "import", "legacy"})

_LIBRARY_TYPES = {"movies": "movies", "series": "tvshows", "mixed": "mixed"}
_CATALOG_TYPES = {"Movie": "movie", "Series": "series"}
_VIDEO_CODECS = {"H.265": "HEVC", "H.264": "H264", "MPEG-4": "MPEG4", "MPEG-2": "MPEG2VIDEO", "VC-1": "VC1"}
_AUDIO_CHANNELS = {"MONO": "1", "STEREO": "2.0"}


class SiloAPIError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class SiloWatchData:
    plays: dict[str, list[datetime]] = field(default_factory=lambda: defaultdict(list))
    marks: dict[str, list[datetime]] = field(default_factory=lambda: defaultdict(list))
    ratings: dict[str, int] = field(default_factory=dict)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parser.isoparse(value)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def to_silo_rating(rating: float) -> int:
    return min(10, max(1, math.floor(rating + 0.5)))


def _headers(token: str, profile_id: str | None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if profile_id:
        headers["X-Profile-Id"] = profile_id
    return headers


def _segment(value: str) -> str:
    return quote(str(value), safe=":")


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    try:
        wait = float(response.headers["Retry-After"])
    except (KeyError, ValueError):
        wait = 2.0 ** attempt
    return min(MAX_RETRY_WAIT, max(0.5, wait))


def _error_message(response: httpx.Response) -> str:
    if 300 <= response.status_code < 400:
        return "The server answered with a redirect. Use the address Silo itself is served on."
    try:
        problem = response.json()
    except ValueError:
        problem = None
    detail = (problem.get("detail") or problem.get("title")) if isinstance(problem, dict) else None
    if response.status_code == 401:
        return "Silo rejected the API key"
    if response.status_code == 403:
        return f"Silo refused access: {detail or 'permission denied'}. The API key needs {REQUIRED_SCOPES}."
    return f"Silo answered {response.status_code}" + (f": {detail}" if detail else "")


async def _request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    token: str,
    profile_id: str | None,
    path: str,
    params: dict | None = None,
    json: dict | None = None,
):
    endpoint = f"{url.rstrip('/')}/api/v2/{path}"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        final = attempt == MAX_ATTEMPTS
        try:
            response = await client.request(
                method, endpoint, headers=_headers(token, profile_id), params=params, json=json
            )
        except httpx.TimeoutException as exc:
            if final or method != "GET":
                raise SiloAPIError("Silo did not answer in time") from exc
            await asyncio.sleep(2 * attempt)
            continue
        except httpx.HTTPError as exc:
            raise SiloAPIError(f"Could not reach Silo: {exc}") from exc
        if response.status_code == 429 and not final:
            await asyncio.sleep(_retry_wait(response, attempt))
            continue
        break

    if not response.is_success:
        raise SiloAPIError(_error_message(response), response.status_code)
    if response.status_code == 204:
        return None
    try:
        return response.json()
    except ValueError as exc:
        raise SiloAPIError("This address does not serve the Silo API") from exc


def _client(timeout: httpx.Timeout = TIMEOUT) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)


async def _pages(
    client: httpx.AsyncClient, url: str, token: str, profile_id: str | None, path: str, params: dict | None = None
) -> AsyncIterator[dict]:
    query = {**(params or {}), "limit": PAGE_SIZE}
    seen_cursors: set[str] = set()
    while True:
        data = await _request(client, "GET", url, token, profile_id, path, params=query)
        for item in data.get("items") or []:
            yield item
        page = data.get("page") or {}
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            return
        if cursor in seen_cursors:
            raise SiloAPIError("Silo repeated a page while listing items")
        seen_cursors.add(cursor)
        query["cursor"] = cursor


async def get_profiles(url: str, token: str) -> list[dict]:
    async with _client(CHECK_TIMEOUT) as client:
        data = await _request(client, "GET", url, token, None, "profiles")
    return [
        {"id": str(p["id"]), "name": p.get("name") or str(p["id"]), "is_primary": bool(p.get("is_primary"))}
        for p in data.get("items") or []
    ]


def choose_profile(profiles: list[dict], profile_id: str | None) -> dict:
    if profile_id:
        match = next((p for p in profiles if p["id"] == profile_id), None)
        if not match:
            raise SiloAPIError("This API key cannot use the selected Silo profile")
        return match
    if len(profiles) == 1:
        return profiles[0]
    raise SiloAPIError("Select a Silo profile" if profiles else "This API key has no Silo profile")


async def validate_connection(url: str, token: str, profile_id: str | None = None) -> tuple[dict, list[dict]]:
    profiles = await get_profiles(url, token)
    profile = choose_profile(profiles, profile_id)
    async with _client(CHECK_TIMEOUT) as client:
        for path, params in (
            ("user/libraries", None),
            ("catalog", {"type": "movie", "limit": 1, "skip_total": "true"}),
            ("progress", {"limit": 1}),
        ):
            await _request(client, "GET", url, token, profile["id"], path, params=params)
        # Older servers lack this lookup, and pushes would fail without saying so.
        try:
            await _get_cards(client, url, token, profile["id"], ["scrob-version-check"])
        except SiloAPIError as exc:
            if exc.status not in (404, 405):
                raise
            raise SiloAPIError("This Silo version is too old for Scrob. Update Silo and try again.", exc.status) from exc
    return profile, profiles


async def get_libraries(url: str, token: str, profile_id: str) -> list[dict]:
    async with _client() as client:
        data = await _request(client, "GET", url, token, profile_id, "user/libraries")
    return [
        {"Id": str(lib["id"]), "Name": lib.get("name") or str(lib["id"]), "CollectionType": _LIBRARY_TYPES[lib["type"]]}
        for lib in data.get("items") or []
        if lib.get("type") in _LIBRARY_TYPES
    ]


async def get_watch_data(url: str, token: str, profile_id: str, *, history: bool, ratings: bool) -> SiloWatchData:
    data = SiloWatchData()
    async with _client() as client:
        if history:
            async for item in _pages(client, url, token, profile_id, "history"):
                watch = item.get("watch") or {}
                watched_at = parse_time(watch.get("watched_at"))
                if not watch.get("completed") or not watch.get("media_item_id") or watched_at is None:
                    continue
                bucket = data.plays if watch.get("source") in PLAY_SOURCES else data.marks
                bucket[watch["media_item_id"]].append(watched_at)
            # History lists only the latest watch of each movie or series, so
            # most finished items get their date from here. A push moves it
            # too, so like a mark it only dates items new to Scrob.
            async for item in _pages(client, url, token, profile_id, "progress", {"status": "completed"}):
                watched_at = parse_time(item.get("updated_at"))
                if item.get("completed") and item.get("media_item_id") and watched_at:
                    data.marks[item["media_item_id"]].append(watched_at)
        if ratings:
            async for item in _pages(client, url, token, profile_id, "ratings"):
                data.ratings[item["item_id"]] = item["rating"]
    return data


async def get_resume_positions(url: str, token: str, profile_id: str) -> list[dict]:
    async with _client() as client:
        return [
            item
            async for item in _pages(client, url, token, profile_id, "progress", {"status": "in_progress"})
        ]


def extract_quality(card: dict) -> dict:
    summary = card.get("overlay_summary") or {}
    resolution = summary.get("resolution")
    video = summary.get("video_codec")
    audio = summary.get("audio")
    channels = summary.get("audio_channels")
    return {
        "resolution": "4K" if resolution == "2160p" else resolution or None,
        "video_codec": _VIDEO_CODECS.get(video, video) or None,
        "audio_codec": audio.upper() if audio else None,
        "audio_channels": _AUDIO_CHANNELS.get(channels.upper(), channels) if channels else None,
    }


def _user_data(card: dict, watch: SiloWatchData, known_watched: frozenset[str] | set[str]) -> dict:
    item_id = card["content_id"]
    played = bool((card.get("user_state") or {}).get("played"))
    user_data: dict = {"Played": played, "PlayCount": 1 if played else 0}
    if played:
        dates = watch.plays.get(item_id)
        if not dates and item_id not in known_watched:
            dates = watch.marks.get(item_id)
        if dates:
            user_data["LastPlayedDate"] = max(dates).isoformat()
    if item_id in watch.ratings:
        user_data["Rating"] = watch.ratings[item_id]
    return user_data


def normalize_item(
    card: dict, watch: SiloWatchData | None = None, known_watched: frozenset[str] | set[str] = frozenset()
) -> dict:
    provider_ids = {
        name: str(card[key])
        for name, key in (("Tmdb", "tmdb_id"), ("Tvdb", "tvdb_id"), ("Imdb", "imdb_id"))
        if card.get(key)
    }
    return {
        "Id": card["content_id"],
        "Name": card.get("title"),
        "ProductionYear": card.get("year"),
        "ProviderIds": provider_ids,
        "DateCreated": card.get("added_at"),
        "SeriesId": card.get("series_id"),
        "SeriesName": card.get("series_title"),
        "ParentIndexNumber": card.get("season_number"),
        "IndexNumber": card.get("episode_number"),
        "UserData": _user_data(card, watch or SiloWatchData(), known_watched),
        "Quality": extract_quality(card),
    }


async def _catalog(
    url: str, token: str, profile_id: str, item_type: str, library_id: str | None = None
) -> list[dict]:
    params = {"type": item_type, "skip_total": "true"}
    if library_id:
        params["library_id"] = library_id
    cards: dict[str, dict] = {}
    async with _client() as client:
        async for card in _pages(client, url, token, profile_id, "catalog", params):
            cards.setdefault(card["content_id"], card)
    return list(cards.values())


async def get_movies(
    library_id: str, url: str, token: str, profile_id: str, watch: SiloWatchData, known_watched: set[str]
) -> list[dict]:
    cards = await _catalog(url, token, profile_id, "movie", library_id)
    return [normalize_item(card, watch, known_watched) for card in cards]


async def get_shows(library_id: str, url: str, token: str, profile_id: str) -> list[dict]:
    return [normalize_item(card) for card in await _catalog(url, token, profile_id, "series", library_id)]


async def get_episodes(
    library_id: str, url: str, token: str, profile_id: str, watch: SiloWatchData, known_watched: set[str]
) -> list[dict]:
    cards = await _catalog(url, token, profile_id, "episode", library_id)
    return [normalize_item(card, watch, known_watched) for card in cards]


async def _get_cards(
    client: httpx.AsyncClient, url: str, token: str, profile_id: str, item_ids: list[str]
) -> list[dict]:
    data = await _request(
        client, "POST", url, token, profile_id, "catalog/items/batch", json={"ids": item_ids}
    )
    return data.get("items") or []


async def get_item(url: str, token: str, item_id: str, user_id: str) -> Optional[dict]:
    try:
        async with _client(PUSH_TIMEOUT) as client:
            cards = await _get_cards(client, url, token, user_id, [item_id])
    except SiloAPIError:
        return None
    return normalize_item(cards[0]) if cards else None


async def get_items_watched_state(
    url: str, token: str, item_ids: list[str], user_id: str, client: httpx.AsyncClient
) -> dict[str, bool]:
    state: dict[str, bool] = {}
    for start in range(0, len(item_ids), BATCH_SIZE):
        try:
            cards = await _get_cards(client, url, token, user_id, item_ids[start : start + BATCH_SIZE])
        except SiloAPIError:
            continue
        for card in cards:
            user_state = card.get("user_state")
            if user_state is not None:
                state[card["content_id"]] = bool(user_state.get("played"))
    return state


async def build_provider_indexes(
    url: str, token: str, item_type: str, user_id: str
) -> tuple[dict[int, str], dict[int, str]]:
    by_tmdb: dict[int, str] = {}
    by_tvdb: dict[int, str] = {}
    for card in await _catalog(url, token, user_id, _CATALOG_TYPES[item_type]):
        item = normalize_item(card)
        tmdb_id = get_jellyfin_tmdb_id(item["ProviderIds"])
        tvdb_id = get_jellyfin_tvdb_id(item["ProviderIds"])
        if tmdb_id is not None:
            by_tmdb.setdefault(tmdb_id, item["Id"])
        if tvdb_id is not None:
            by_tvdb.setdefault(tvdb_id, item["Id"])
    return by_tmdb, by_tvdb


async def _season_episode_ids(
    url: str, token: str, series_id: str, season: int, user_id: str
) -> dict[int, str]:
    path = f"catalog/series/{_segment(series_id)}/seasons/{season}/episodes"
    try:
        async with _client(PUSH_TIMEOUT) as client:
            data = await _request(client, "GET", url, token, user_id, path)
    except SiloAPIError as exc:
        if exc.status == 404:
            return {}
        raise
    ids: dict[int, str] = {}
    for episode in data.get("items") or []:
        ids[episode["episode_number"]] = episode["content_id"]
        for spanned in episode.get("spanned_episodes") or []:
            ids.setdefault(spanned["episode_number"], spanned["content_id"])
    return ids


async def find_episode_in_series(
    url: str,
    token: str,
    series_id: str,
    season: int,
    episode: int,
    user_id: str,
    seasons: dict[tuple[str, int], asyncio.Task],
) -> Optional[dict]:
    key = (series_id, season)
    if key not in seasons:
        seasons[key] = asyncio.create_task(_season_episode_ids(url, token, series_id, season, user_id))
    item_id = (await seasons[key]).get(episode)
    return {"Id": item_id} if item_id else None


async def _write(
    method: str,
    url: str,
    token: str,
    profile_id: str,
    path: str,
    client: httpx.AsyncClient | None,
    json: dict | None = None,
) -> bool:
    try:
        if client:
            await _request(client, method, url, token, profile_id, path, json=json)
        else:
            async with _client(PUSH_TIMEOUT) as own_client:
                await _request(own_client, method, url, token, profile_id, path, json=json)
        return True
    except SiloAPIError:
        return False


async def mark_watched(
    url: str, token: str, user_id: str, item_id: str, client: httpx.AsyncClient | None = None
) -> bool:
    return await _write("POST", url, token, user_id, f"watched/{_segment(item_id)}", client)


async def mark_unwatched(
    url: str, token: str, user_id: str, item_id: str, client: httpx.AsyncClient | None = None
) -> bool:
    return await _write("DELETE", url, token, user_id, f"watched/{_segment(item_id)}", client)


async def set_rating(
    url: str, token: str, user_id: str, item_id: str, rating: float, client: httpx.AsyncClient | None = None
) -> bool:
    return await _write(
        "PUT", url, token, user_id, f"ratings/{_segment(item_id)}", client, json={"rating": to_silo_rating(rating)}
    )
