"""Direct personal-catalogue requests using SeerrCatalog's authenticated v1 API."""
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException


def configured_user(settings, user_id: int) -> int | None:
    if not (getattr(settings, "seerrcatalog_enabled", False) and settings.seerrcatalog_url and settings.seerrcatalog_token):
        return None
    value = (settings.seerrcatalog_users or {}).get(str(user_id))
    return value if type(value) is int and value > 0 else None


async def _call(url, token, method, path):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(422, "Use a SeerrCatalog base URL without credentials, query or fragment")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.request(method, f"{url.rstrip('/')}/api/integrations/scrob/v1{path}",
                                            headers={"X-Api-Key": token}, json={} if method == "POST" else None)
        if response.status_code in (401, 403):
            raise HTTPException(403, "SeerrCatalog refused the API key")
        if response.status_code == 404:
            raise HTTPException(404, "Update SeerrCatalog to a version with the Scrob connector API and check the linked account")
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError()
        return result
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "SeerrCatalog is unavailable; no alternative request service was used") from None


async def list_users(url, token):
    data = await _call(url, token, "GET", "/users")
    users = data.get("users")
    if data.get("service") != "SeerrCatalog" or data.get("apiVersion") != 1 or not isinstance(users, list):
        raise HTTPException(502, "Incompatible SeerrCatalog connector API")
    if any(not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0 or
           not isinstance(user.get("name"), str) for user in users):
        raise HTTPException(502, "Invalid SeerrCatalog account list")
    return [{"id": user["id"], "name": user["name"]} for user in users]


def _path(settings, user_id, media_type, tmdb_id):
    remote_id = configured_user(settings, user_id)
    if remote_id is None:
        raise HTTPException(403, "Ask your administrator to link your Scrob account to SeerrCatalog")
    if media_type not in ("movie", "series") or type(tmdb_id) is not int or tmdb_id <= 0:
        raise HTTPException(422, "SeerrCatalog requires a TMDB movie or series ID")
    return f"/users/{remote_id}/media/{media_type}/{tmdb_id}"


async def media_status(settings, user_id, media_type, tmdb_id):
    path = _path(settings, user_id, media_type, tmdb_id)
    data = await _call(settings.seerrcatalog_url, settings.seerrcatalog_token, "GET", path)
    if type(data.get("exists")) is not bool or type(data.get("available")) is not bool:
        raise HTTPException(502, "Invalid SeerrCatalog status")
    return {"provider": "seerrcatalog", "monitored": data["exists"],
            "status": "available" if data["available"] else "requested" if data["exists"] else None,
            "message": "Already in your SeerrCatalog catalogue" if data["exists"] else None}


async def request_media(settings, user_id, media_type, tmdb_id, seasons=None):
    path = _path(settings, user_id, media_type, tmdb_id)
    if seasons is not None:
        raise HTTPException(422, "SeerrCatalog adds whole titles; season selection is not supported")
    data = await _call(settings.seerrcatalog_url, settings.seerrcatalog_token, "POST", path)
    if data.get("exists") is not True or type(data.get("created")) is not bool:
        raise HTTPException(502, "Unexpected SeerrCatalog result; check the catalogue before retrying")
    return {"status": "added" if data["created"] else "already_exists", "provider": "seerrcatalog",
            "message": "Added to your SeerrCatalog catalogue" if data["created"] else "Already in your SeerrCatalog catalogue"}
