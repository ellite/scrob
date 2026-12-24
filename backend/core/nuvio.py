import asyncio
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx


DEFAULT_URL = "https://api.nuvio.tv"
DEFAULT_APP_ANON_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"
_PAGE_SIZE = 500

# _rpc retries a transient network/timeout failure this many times (so up to
# 1 + _RPC_MAX_RETRIES attempts total) before giving up, with a short delay
# between each - Nuvio's cloud API occasionally times out under load (#389),
# and previously that turned into an immediate, hard sync-job failure.
_RPC_MAX_RETRIES = 2
_RPC_RETRY_DELAYS = (0.5, 1.5)
_RPC_RETRYABLE_EXCEPTIONS = (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)


class NuvioAPIError(RuntimeError):
    pass


# Nuvio (Supabase auth) rotates the refresh token on every use — each one is
# single-use, and the old one is permanently rejected the moment a new one is
# issued. Every function below that refreshes a session accepts this optional
# callback and invokes it immediately once the new token exists, so callers
# can persist it before attempting any further work that might fail. Without
# this, a failure partway through a pull/push (or two overlapping requests
# racing on the same stale token) silently strands the connection on a
# refresh token Nuvio will never accept again, with no way to recover short
# of a full re-authentication.
OnRefresh = Callable[["NuvioSession"], Awaitable[None]] | None
OnPage = Callable[[str, list[dict[str, Any]]], Awaitable[None]] | None

_connection_locks: dict[int, asyncio.Lock] = {}


def connection_lock(connection_id: int) -> asyncio.Lock:
    """Shared per-connection lock guarding Nuvio's single-use refresh token.

    Any two operations against the same connection that both read the
    current refresh token and then redeem it are racing: whichever reaches
    Nuvio second gets "refresh_token_already_used". Used across both
    routers/sync.py and routers/auth.py so status checks, pulls, and pushes
    for one connection never overlap.
    """
    return _connection_locks.setdefault(connection_id, asyncio.Lock())


def parse_profile_id(value: str | None) -> int:
    try:
        profile_id = int(value or "")
    except (TypeError, ValueError):
        raise NuvioAPIError("Nuvio profile must be an integer from 1 to 6")
    if profile_id < 1 or profile_id > 6:
        raise NuvioAPIError("Nuvio profile must be an integer from 1 to 6")
    return profile_id


@dataclass(frozen=True)
class NuvioSession:
    access_token: str
    refresh_token: str
    expires_in: int


def _base_url(url: str) -> str:
    return url.rstrip("/")


def _public_headers(api_key: str | None = None) -> dict[str, str]:
    # A self-hosted Nuvio (Supabase) backend has its own anon key: the one
    # stored on the connection wins, then the instance-wide env var, then the
    # official cloud key (#414).
    return {
        "apikey": api_key or os.getenv("NUVIO_APP_ANON_KEY") or DEFAULT_APP_ANON_KEY,
        "Content-Type": "application/json",
    }


def _auth_headers(access_token: str, api_key: str | None = None) -> dict[str, str]:
    return {**_public_headers(api_key), "Authorization": f"Bearer {access_token}"}


async def _raise_api_error(response: httpx.Response, operation: str) -> None:
    if response.is_success:
        return
    try:
        payload = response.json()
        # Nuvio's Supabase-based auth errors use "msg"/"error_code" (e.g.
        # {"error_code": "refresh_token_already_used", "msg": "Invalid Refresh
        # Token: Already Used"}); its RPC errors use "message"/"error". Check
        # both shapes so the real reason reaches logs and the UI instead of a
        # bare status code.
        detail = (
            payload.get("msg")
            or payload.get("message")
            or payload.get("error_description")
            or payload.get("error_code")
            or payload.get("error")
        )
    except (ValueError, AttributeError):
        detail = None
    suffix = f": {detail}" if detail else ""
    raise NuvioAPIError(f"Nuvio {operation} failed ({response.status_code}){suffix}")


def _parse_session(payload: dict[str, Any]) -> NuvioSession:
    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token")
    if not access_token or not refresh_token:
        raise NuvioAPIError("Nuvio authentication returned an incomplete session")
    return NuvioSession(
        access_token=str(access_token),
        refresh_token=str(refresh_token),
        expires_in=int(payload.get("expires_in") or 0),
    )


async def sign_in(url: str, email: str, password: str, api_key: str | None = None) -> NuvioSession:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        response = await client.post(
            f"{_base_url(url)}/auth/v1/token",
            params={"grant_type": "password"},
            headers=_public_headers(api_key),
            json={"email": email, "password": password},
        )
    await _raise_api_error(response, "sign-in")
    return _parse_session(response.json())


async def refresh_session(
    url: str,
    refresh_token: str,
    client: httpx.AsyncClient | None = None,
    api_key: str | None = None,
) -> NuvioSession:
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=20.0, follow_redirects=False)
    try:
        response = await client.post(
            f"{_base_url(url)}/auth/v1/token",
            params={"grant_type": "refresh_token"},
            headers=_public_headers(api_key),
            json={"refresh_token": refresh_token},
        )
        await _raise_api_error(response, "token refresh")
        return _parse_session(response.json())
    finally:
        if owns_client:
            await client.aclose()


async def _rpc(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    function_name: str,
    payload: dict[str, Any] | None = None,
    *,
    api_key: str | None = None,
) -> Any:
    """POST to one Supabase RPC function, retrying a transient network/
    timeout failure a couple of times before giving up (#389).

    Only retries when no response came back at all - an actual response
    (checked by _raise_api_error below) is definitive and never retried,
    since these RPC calls include writes (sync_push_*) that must not be
    blindly resent once the server has actually answered. Safe to retry the
    request itself: unlike sign_in/refresh_session's single-use refresh
    token, this endpoint has no such one-shot state to lose on a resend.
    """
    for attempt in range(_RPC_MAX_RETRIES + 1):
        try:
            response = await client.post(
                f"{_base_url(url)}/rest/v1/rpc/{function_name}",
                headers=_auth_headers(access_token, api_key),
                json=payload,
            )
            break
        except _RPC_RETRYABLE_EXCEPTIONS as exc:
            if attempt == _RPC_MAX_RETRIES:
                raise
            print(f"  Nuvio RPC {function_name} failed ({exc.__class__.__name__}), retrying ({attempt + 1}/{_RPC_MAX_RETRIES})...")
            await asyncio.sleep(_RPC_RETRY_DELAYS[attempt])
    await _raise_api_error(response, function_name)
    if response.status_code == 204 or not response.content:
        return None
    return response.json()


async def get_profiles(
    url: str,
    access_token: str,
    client: httpx.AsyncClient | None = None,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=20.0, follow_redirects=False)
    try:
        profiles = await _rpc(client, url, access_token, "sync_pull_profiles", api_key=api_key)
        return profiles if isinstance(profiles, list) else []
    finally:
        if owns_client:
            await client.aclose()


async def authenticate(
    url: str,
    email: str,
    password: str,
    api_key: str | None = None,
) -> tuple[NuvioSession, list[dict[str, Any]]]:
    session = await sign_in(url, email, password, api_key=api_key)
    profiles = await get_profiles(url, session.access_token, api_key=api_key)
    return session, profiles


async def validate_connection(
    url: str,
    refresh_token: str,
    profile_id: int | None = None,
    *,
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> tuple[NuvioSession, list[dict[str, Any]]]:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client, api_key=api_key)
        if on_refresh:
            await on_refresh(session)
        profiles = await get_profiles(url, session.access_token, client=client, api_key=api_key)
    if profile_id is not None and not any(int(profile.get("profile_index") or 0) == profile_id for profile in profiles):
        raise NuvioAPIError(f"Nuvio profile {profile_id} was not found")
    return session, profiles


async def _pull_library(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = await _rpc(
            client,
            url,
            access_token,
            "sync_pull_library",
            {"p_profile_id": profile_id, "p_limit": _PAGE_SIZE, "p_offset": offset},
            api_key=api_key,
        )
        page = page if isinstance(page, list) else []
        items.extend(page)
        if len(page) < _PAGE_SIZE:
            return items
        offset += _PAGE_SIZE


async def _pull_watched_items(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_number = 1
    while True:
        page = await _rpc(
            client,
            url,
            access_token,
            "sync_pull_watched_items",
            {"p_profile_id": profile_id, "p_page": page_number, "p_page_size": _PAGE_SIZE},
            api_key=api_key,
        )
        page = page if isinstance(page, list) else []
        items.extend(page)
        if len(page) < _PAGE_SIZE:
            return items
        page_number += 1


async def _pull_watch_progress(
    client: httpx.AsyncClient,
    url: str,
    access_token: str,
    profile_id: int,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    # sync_pull_watch_progress does not accept a p_offset parameter — passing
    # one makes PostgREST 404 with "could not find the function" because no
    # matching signature exists. The RPC always returns the full in-progress
    # list (bounded, unlike watch history) in a single call.
    rows = await _rpc(
        client,
        url,
        access_token,
        "sync_pull_watch_progress",
        {"p_profile_id": profile_id, "p_limit": 200},
        api_key=api_key,
    )
    return rows if isinstance(rows, list) else []


async def pull_sync_data(
    url: str,
    refresh_token: str,
    profile_id: int,
    *,
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> tuple[NuvioSession, dict[str, list[dict[str, Any]]]]:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client, api_key=api_key)
        if on_refresh:
            await on_refresh(session)
        profiles = await get_profiles(url, session.access_token, client=client, api_key=api_key)
        if not any(int(profile.get("profile_index") or 0) == profile_id for profile in profiles):
            raise NuvioAPIError(f"Nuvio profile {profile_id} was not found")
        library, watched, progress = await asyncio.gather(
            _pull_library(client, url, session.access_token, profile_id, api_key),
            _pull_watched_items(client, url, session.access_token, profile_id, api_key),
            _pull_watch_progress(client, url, session.access_token, profile_id, api_key),
        )
    return session, {"library": library, "watched": watched, "progress": progress}


_LIBRARY_PUSH_FIELDS = (
    "content_id",
    "content_type",
    "name",
    "poster",
    "poster_shape",
    "background",
    "description",
    "release_info",
    "imdb_rating",
    "genres",
    "addon_base_url",
    "added_at",
)


def _library_push_item(item: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for field in _LIBRARY_PUSH_FIELDS:
        if field not in item:
            continue
        value = item[field]
        if value is None or value == "" or (field == "genres" and not value):
            continue
        cleaned[field] = value
    return cleaned


async def push_library(
    url: str,
    refresh_token: str,
    profile_id: int,
    items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> NuvioSession:
    """Replace a Nuvio library while preserving remote playback metadata."""
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client, api_key=api_key)
        if on_refresh:
            await on_refresh(session)
        remote_items = await _pull_library(
            client,
            url,
            session.access_token,
            profile_id,
            api_key,
        )
        remote_by_id = {
            str(item.get("content_id")): _library_push_item(item)
            for item in remote_items
            if item.get("content_id")
        }
        snapshot: list[dict[str, Any]] = []
        for item in items:
            content_id = str(item.get("content_id") or "")
            if not content_id:
                continue
            snapshot.append({
                **remote_by_id.get(content_id, {}),
                **_library_push_item(item),
            })
        await _rpc(
            client,
            url,
            session.access_token,
            "sync_push_library",
            {"p_profile_id": profile_id, "p_items": snapshot},
            api_key=api_key,
        )
    return session


async def merge_library(
    url: str,
    refresh_token: str,
    profile_id: int,
    *,
    additions: list[dict[str, Any]],
    removed_content_ids: set[str],
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> tuple[NuvioSession, int]:
    """Read, merge, and safely replace a Nuvio library snapshot."""
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client, api_key=api_key)
        if on_refresh:
            await on_refresh(session)
        remote_items = await _pull_library(
            client,
            url,
            session.access_token,
            profile_id,
            api_key,
        )
        merged = {
            str(item.get("content_id")): _library_push_item(item)
            for item in remote_items
            if item.get("content_id")
        }
        for content_id in removed_content_ids:
            merged.pop(content_id, None)
        for item in additions:
            content_id = str(item.get("content_id") or "")
            if not content_id:
                continue
            existing = merged.get(content_id, {})
            merged[content_id] = {
                **existing,
                **_library_push_item(item),
            }
        await _rpc(
            client,
            url,
            session.access_token,
            "sync_push_library",
            {
                "p_profile_id": profile_id,
                "p_items": list(merged.values()),
            },
            api_key=api_key,
        )
    return session, len(merged)




async def _push_sync_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    watched_items: list[dict[str, Any]] | None = None,
    progress_items: list[dict[str, Any]] | None = None,
    *,
    on_refresh: OnRefresh = None,
    on_page: OnPage = None,
    api_key: str | None = None,
) -> NuvioSession:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client, api_key=api_key)
        if on_refresh:
            await on_refresh(session)
        for function_name, items_key, items in (
            ("sync_push_watched_items", "p_items", watched_items or []),
            ("sync_push_watch_progress", "p_entries", progress_items or []),
        ):
            for offset in range(0, len(items), _PAGE_SIZE):
                page = items[offset : offset + _PAGE_SIZE]
                await _rpc(
                    client,
                    url,
                    session.access_token,
                    function_name,
                    {"p_profile_id": profile_id, items_key: page},
                    api_key=api_key,
                )
                if on_page:
                    await on_page(function_name, page)
    return session


async def push_watched_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> NuvioSession:
    return await _push_sync_items(
        url, refresh_token, profile_id, watched_items=items, on_refresh=on_refresh, api_key=api_key
    )


async def push_watch_progress(
    url: str,
    refresh_token: str,
    profile_id: int,
    items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> NuvioSession:
    return await _push_sync_items(
        url, refresh_token, profile_id, progress_items=items, on_refresh=on_refresh, api_key=api_key
    )


async def push_sync_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    watched_items: list[dict[str, Any]],
    progress_items: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    on_page: OnPage = None,
    api_key: str | None = None,
) -> NuvioSession:
    """`on_page(function_name, items)` runs after each page the server accepted,
    so a caller can record progress even if a later page fails (e.g. a 429)."""
    return await _push_sync_items(
        url,
        refresh_token,
        profile_id,
        watched_items=watched_items,
        progress_items=progress_items,
        on_refresh=on_refresh,
        on_page=on_page,
        api_key=api_key,
    )


async def delete_watched_items(
    url: str,
    refresh_token: str,
    profile_id: int,
    keys: list[dict[str, Any]],
    *,
    on_refresh: OnRefresh = None,
    api_key: str | None = None,
) -> NuvioSession:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        session = await refresh_session(url, refresh_token, client=client, api_key=api_key)
        if on_refresh:
            await on_refresh(session)
        for offset in range(0, len(keys), _PAGE_SIZE):
            await _rpc(
                client,
                url,
                session.access_token,
                "sync_delete_watched_items",
                {"p_profile_id": profile_id, "p_keys": keys[offset : offset + _PAGE_SIZE]},
                api_key=api_key,
            )
    return session
