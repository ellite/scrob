"""Streaming services and what they offer, from TMDB's watch provider data (by JustWatch).

TMDB groups a title's offers in a country by how they are paid for: `flatrate`
(part of a subscription), `free`, `ads` (free with ads), `rent` and `buy`.
Renting and buying never count here, because a title isn't "on your services"
when it still costs extra.
"""

import asyncio
import time

import httpx

from core import tmdb

# The large stores that only rent and sell. TMDB lists them next to the
# streaming service of the same company, without saying which is which, and
# their titles would never count as available. Many small stores exist as well.
RENTAL_STORES = {
    2,    # Apple TV Store
    3,    # Google Play Movies
    7,    # Fandango At Home
    10,   # Amazon Video
    130,  # Sky Store
    192,  # YouTube (YouTube Premium is a separate entry)
}

# What a service offers changes over days, not minutes.
_OFFERS_TTL = 12 * 3600
# TMDB answers with every country in the world. A long list would push everything
# else out of the shared response cache, so only the needed country is kept here.
_offers_cache = tmdb._TTLCache(maxsize=10000)


def _logo(provider: dict) -> str | None:
    return tmdb.poster_url(provider["logo_path"], size="w92") if provider.get("logo_path") else None


def selected_provider_ids(profile) -> list[int]:
    """The services picked in a user's profile, which stores them as strings."""
    return [int(s) for s in (profile.streaming_services or []) if str(s).isdigit()] if profile else []


def streaming_sources(providers_data: dict, country: str, selected_ids: list[int]) -> list[dict]:
    """Where a title streams, from its TMDB watch/providers response.

    On the picked services, free titles count like those in a subscription.
    Without a pick, every subscription service in the country is listed."""
    offers = (providers_data.get("results") or {}).get(country) or {}
    sources: dict[int, dict] = {}
    for kind in ("flatrate", "free", "ads") if selected_ids else ("flatrate",):
        for p in offers.get(kind) or []:
            if not selected_ids or p.get("provider_id") in selected_ids:
                sources.setdefault(
                    p.get("provider_id"), {"type": "streaming", "name": p.get("provider_name"), "logo": _logo(p)},
                )
    return list(sources.values())


async def get_offers(
    media_type: str, tmdb_id: int, season_number: int | None, country: str, api_key: str | None,
) -> dict:
    """A title's watch/providers response, cut down to one country and cached.

    Raises when TMDB can't be asked, so "unknown" can be told from "nowhere"."""
    key = (media_type, tmdb_id, season_number, country)
    cached = _offers_cache.get(key)
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    try:
        if media_type == "movie":
            data = await tmdb.get_movie_watch_providers(tmdb_id, api_key=api_key, cache_ttl=None)
        else:
            data = await tmdb.get_show_watch_providers(
                tmdb_id, api_key=api_key, cache_ttl=None, season_number=season_number,
            )
    except httpx.HTTPStatusError as e:
        # TMDB doesn't have the title or season (any more), and asking again won't help.
        if e.response.status_code != 404:
            raise
        data = {}
    offers = {"results": {country: (data.get("results") or {}).get(country) or {}}}
    _offers_cache.set(key, offers, _OFFERS_TTL)
    return offers


async def get_services(country: str, api_key: str | None) -> list[dict]:
    """The streaming services TMDB lists for a country, most relevant first."""
    # Services with only movies or only shows are missing from the other list.
    responses = await asyncio.gather(
        tmdb.get_watch_provider_list("movie", country, api_key=api_key),
        tmdb.get_watch_provider_list("tv", country, api_key=api_key),
        return_exceptions=True,
    )
    loaded = [r for r in responses if not isinstance(r, BaseException)]
    if not loaded:
        raise responses[0]
    services: dict[int, tuple[int, dict]] = {}
    for p in (p for response in loaded for p in response.get("results") or []):
        provider_id = p.get("provider_id")
        if provider_id is None or provider_id in RENTAL_STORES:
            continue
        priority = (p.get("display_priorities") or {}).get(country, 9999)
        if provider_id not in services or priority < services[provider_id][0]:
            services[provider_id] = (
                priority, {"id": str(provider_id), "name": p.get("provider_name") or str(provider_id), "logo": _logo(p)},
            )
    return [s for _, s in sorted(services.values(), key=lambda entry: (entry[0], entry[1]["name"].lower()))]
