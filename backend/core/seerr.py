"""Seerr requests, always authenticated as the administrator-mapped user.

The API key stays on Scrob. Requests always send X-Api-User to preserve user
policies. Only admin-only account discovery uses the API key owner identity.
"""
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException


def configured_user(settings, user_id: int) -> int | None:
    if not (getattr(settings, "seerr_enabled", False) and settings.seerr_url and settings.seerr_token):
        return None
    value = (settings.seerr_users or {}).get(str(user_id))
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _user(settings, user_id: int) -> int:
    value = configured_user(settings, user_id)
    if value is None:
        raise HTTPException(403, "Ask your administrator to link your Scrob account to Seerr")
    return value


async def _call(url: str, token: str, user_id: int | None, method: str, path: str, body=None):
    if user_id is None and (method != "GET" or not path.startswith("/user?")):
        raise HTTPException(403, "A linked Seerr account is required")
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(422, "Use a Seerr base URL without credentials, query or fragment")
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            response = await client.request(method, f"{url.rstrip('/')}/api/v1{path}",
                headers={"X-Api-Key": token, **({"X-Api-User": str(user_id)} if user_id is not None else {})}, json=body)
        if response.status_code in (202, 409) and method == "POST":
            return {"duplicate": True}
        if response.status_code in (401, 403):
            raise HTTPException(403, "Seerr refused this action: check account permissions and request quotas")
        if response.status_code == 404:
            raise HTTPException(404, "Seerr account or media not found")
        if response.status_code == 429:
            raise HTTPException(429, "Seerr is busy; try again later")
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Invalid Seerr response")
        return result
    except (httpx.HTTPError, ValueError):
        # Do not expose upstream bodies, URLs, credentials or exception strings.
        raise HTTPException(503, "Seerr is unavailable; no alternative request service was used") from None


async def list_users(url: str, token: str):
    """Read-only connection test; return only account IDs and display names."""
    users = []
    seen = set()
    for skip in range(0, 10000, 100):
        data = await _call(url, token, None, "GET", f"/user?take=100&skip={skip}")
        rows = data.get("results")
        page_info = data.get("pageInfo")
        total = page_info.get("results") if isinstance(page_info, dict) else None
        if not isinstance(rows, list) or type(total) is not int or total < 0:
            raise HTTPException(502, "Seerr returned an invalid account list")
        for row in rows:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 or row["id"] in seen:
                raise HTTPException(502, "Seerr returned an invalid account list")
            seen.add(row["id"])
            name = next((row.get(key) for key in ("displayName", "username", "plexUsername", "jellyfinUsername", "email")
                         if isinstance(row.get(key), str) and row[key].strip()), str(row["id"]))
            users.append({"id": row["id"], "name": name})
        if len(users) >= total:
            return users
        if len(rows) != 100:
            break
    raise HTTPException(502, "Seerr returned an incomplete account list")


async def check_user(url: str, token: str, user_id: int):
    result = await _call(url, token, user_id, "GET", "/auth/me")
    if result.get("id") != user_id:
        raise HTTPException(422, "Seerr did not confirm the linked account")


async def media_status(settings, user_id: int, media_type: str, tmdb_id: int):
    remote_id = _user(settings, user_id)
    kind = "tv" if media_type == "series" else "movie"
    data = await _call(settings.seerr_url, settings.seerr_token, remote_id, "GET", f"/{kind}/{tmdb_id}")
    info = data.get("mediaInfo") or {}
    state = info.get("status", 1)
    # A partially requested/available series may still have missing seasons.
    monitored = state == 5 or (kind == "movie" and state in (2, 3, 4))
    return {"provider": "seerr", "monitored": monitored,
            "status": {2: "pending", 3: "approved", 4: "partial", 5: "available"}.get(state),
            "message": "Already requested or available in Seerr" if monitored else None}


async def request_media(settings, user_id: int, media_type: str, tmdb_id: int, seasons=None):
    remote_id = _user(settings, user_id)
    body = {"mediaType": "tv" if media_type == "series" else "movie", "mediaId": tmdb_id}
    if media_type == "series":
        if seasons is not None and (not seasons or any(type(n) is not int or n < 0 for n in seasons)):
            raise HTTPException(422, "Select at least one valid season")
        body["seasons"] = sorted(set(seasons)) if seasons is not None else "all"
    result = await _call(settings.seerr_url, settings.seerr_token, remote_id, "POST", "/request", body)
    if result.get("duplicate"):
        return {"status": "already_exists", "provider": "seerr", "message": "Already requested or available in Seerr"}
    if not isinstance(result.get("id"), int) or result.get("status") not in (1, 2):
        raise HTTPException(502, "Seerr returned an unexpected request result; check Seerr before retrying")
    pending = result["status"] == 1
    return {"status": "pending_approval" if pending else "added", "provider": "seerr",
            "request_id": result["id"],
            "message": "Request awaiting approval in Seerr" if pending else "Request approved by Seerr"}
