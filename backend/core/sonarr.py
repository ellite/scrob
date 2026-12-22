import httpx
import logging
from typing import Optional, List, Dict, Any, Set, Tuple

from core.arr_library_cache import LibraryCache

logger = logging.getLogger(__name__)

# Same brief library cache as core/radarr.py (shared helper, served stale
# while it refreshes in the background).
_LIBRARY_TTL = 300.0
_LIBRARY_FAILURE_TTL = 60.0
_LIBRARY_MAX_STALE = 24 * 3600.0
_library = LibraryCache("Sonarr", _LIBRARY_TTL, _LIBRARY_FAILURE_TTL, _LIBRARY_MAX_STALE)
_LIBRARY_CACHE: Dict[str, tuple] = _library.store


def forget_failed_library(url: str, token: str) -> None:
    """Drop a cached download failure for this connection (startup prewarm)."""
    _library.forget_failure(f"{url.rstrip('/')}|{token}")


async def _get_library(url: str, token: str) -> Optional[Tuple[Set[int], Set[int], Set[int], Set[int]]]:
    """(tmdb ids, tvdb ids, monitored tmdb ids, monitored tvdb ids) of every
    series in Sonarr, cached per server; None on failure. tmdbId only exists
    on Sonarr v4+."""
    async def fetch() -> Tuple[Set[int], Set[int], Set[int], Set[int]]:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                f"{url.rstrip('/')}/api/v3/series",
                headers={"X-Api-Key": token}
            )
            response.raise_for_status()
            series = response.json()
            monitored = [s for s in series if s.get("monitored")]
            return (
                {s["tmdbId"] for s in series if s.get("tmdbId")},
                {s["tvdbId"] for s in series if s.get("tvdbId")},
                {s["tmdbId"] for s in monitored if s.get("tmdbId")},
                {s["tvdbId"] for s in monitored if s.get("tvdbId")},
            )

    return await _library.get(f"{url.rstrip('/')}|{token}", fetch)


async def get_all_series_ids(url: str, token: str) -> Optional[Tuple[Set[int], Set[int]]]:
    """(tmdb ids, tvdb ids) of every series in Sonarr; None on failure."""
    lib = await _get_library(url, token)
    return lib[:2] if lib else None


async def get_monitored_series_ids(url: str, token: str) -> Optional[Tuple[Set[int], Set[int]]]:
    """(tmdb ids, tvdb ids) of series Sonarr has flagged monitored; None on failure."""
    lib = await _get_library(url, token)
    return lib[2:] if lib else None


async def validate_connection(url: str, token: str) -> bool:
    """Check if we can connect to Sonarr and if the API key is valid."""
    try:
        url = url.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                f"{url}/api/v3/system/status",
                headers={"X-Api-Key": token}
            )
            return response.status_code == 200
    except Exception as e:
        logger.error(f"Sonarr connection validation failed: {e}")
        return False

async def get_root_folders(url: str, token: str) -> List[Dict[str, Any]]:
    """Fetch root folders from Sonarr."""
    try:
        url = url.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                f"{url}/api/v3/rootfolder",
                headers={"X-Api-Key": token}
            )
            response.raise_for_status()
            return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch Sonarr root folders: {e}")
        return []

async def get_quality_profiles(url: str, token: str) -> List[Dict[str, Any]]:
    """Fetch quality profiles from Sonarr."""
    try:
        url = url.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                f"{url}/api/v3/qualityprofile",
                headers={"X-Api-Key": token}
            )
            response.raise_for_status()
            return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch Sonarr quality profiles: {e}")
        return []

async def get_tags(url: str, token: str) -> List[Dict[str, Any]]:
    """Fetch tags from Sonarr."""
    try:
        url = url.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                f"{url}/api/v3/tag",
                headers={"X-Api-Key": token}
            )
            response.raise_for_status()
            return response.json()
    except Exception as e:
        logger.error(f"Failed to fetch Sonarr tags: {e}")
        return []

async def get_series_seasons(url: str, token: str, tvdb_id: int) -> List[Dict[str, Any]]:
    """Season numbers Sonarr knows for a series (via lookup) with Sonarr's own
    default monitored flag; [] on failure or unknown series."""
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            res = await client.get(
                f"{url.rstrip('/')}/api/v3/series/lookup",
                headers={"X-Api-Key": token},
                params={"term": f"tvdb:{tvdb_id}"},
            )
            res.raise_for_status()
            data = res.json()
            if not data:
                return []
            return [
                {"season_number": s["seasonNumber"], "monitored": bool(s.get("monitored"))}
                for s in data[0].get("seasons", [])
                if s.get("seasonNumber") is not None
            ]
    except Exception as e:
        logger.error(f"Failed to fetch Sonarr seasons: {e}")
        return []


async def add_series(
    url: str,
    token: str,
    tvdb_id: int,
    root_folder: str,
    quality_profile_id: int,
    tags: Optional[List[int]] = None,
    monitored: bool = True,
    search_for_missing_episodes: bool = True,
    season_folder: bool = True,
    seasons: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Add a series to Sonarr. `seasons`, when given, is the list of season
    numbers to monitor; every other season is added unmonitored."""
    try:
        url = url.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            # First, lookup series on Sonarr
            lookup_res = await client.get(
                f"{url}/api/v3/series/lookup",
                headers={"X-Api-Key": token},
                params={"term": f"tvdb:{tvdb_id}"},
            )
            lookup_res.raise_for_status()
            lookup_data = lookup_res.json()
            
            if not lookup_data:
                raise Exception(f"Series with TVDB ID {tvdb_id} not found on Sonarr lookup")
            
            series_data = lookup_data[0]
            
            # If series has an 'id', it's already in Sonarr
            if series_data.get("id"):
                return {"status": "already_exists", "series": series_data}

            # Sonarr v3 lookups return languageProfileId 0, which the add call
            # rejects ("Language profile does not exist"). v4 has no such field.
            if "languageProfileId" in series_data and not series_data["languageProfileId"]:
                try:
                    lp_res = await client.get(
                        f"{url}/api/v3/languageprofile",
                        headers={"X-Api-Key": token},
                    )
                    lp_res.raise_for_status()
                    profiles = lp_res.json()
                    if profiles:
                        series_data["languageProfileId"] = profiles[0]["id"]
                except Exception as e:
                    logger.warning(f"Could not resolve Sonarr language profile: {e}")

            # Prepare payload
            payload = {
                **series_data,
                "rootFolderPath": root_folder,
                "qualityProfileId": quality_profile_id,
                "seasonFolder": season_folder,
                "tags": tags or [],
                "monitored": monitored,
                **({"seasons": [
                    {**s, "monitored": s.get("seasonNumber") in seasons}
                    for s in series_data.get("seasons", [])
                ]} if seasons is not None else {}),
                "addOptions": {
                    "searchForMissingEpisodes": search_for_missing_episodes
                }
            }

            response = await client.post(
                f"{url}/api/v3/series",
                headers={"X-Api-Key": token},
                json=payload
            )
            response.raise_for_status()
            return {"status": "added", "series": response.json()}
            
    except Exception as e:
        logger.error(f"Failed to add series to Sonarr: {e}")
        raise Exception(str(e))
