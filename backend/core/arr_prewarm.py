"""Fill the Radarr/Sonarr library caches once when the backend starts.

Why: the library caches (core/arr_library_cache.py) are empty after a container restart, so the
first card list or search after a restart waits for the whole Sonarr/Radarr library download.
The stale-while-revalidate refresh afterwards stays as is.

The download goes through the same client functions enrich_with_state calls, so it lands under
the same cache key. A request arriving while the prewarm still runs joins the same download
(LibraryCache shares in-flight fetches) instead of starting a second one.
"""
import asyncio
import logging
import time
from typing import Any, Callable, Iterable, List, Optional, Tuple

from core import radarr as radarr_client
from core import sonarr as sonarr_client

# Same logger as the other startup output in main.py, so the INFO line shows up.
logger = logging.getLogger("uvicorn.error")

# At most this many library downloads at once - a few servers at most in practice,
# but a long list of users with their own Arr must not open dozens of requests.
_CONCURRENCY = 4

# One retry for servers that failed: after a host reboot Sonarr/Radarr often come up
# later than scrob.
_RETRY_DELAY = 30.0

Server = Tuple[str, str, str]  # (service, url, token)


def collect_servers(user_rows: Iterable[Any], global_settings: Any) -> List[Server]:
    """Every distinct, fully configured Sonarr/Radarr server enrich_with_state may use.

    Fully configured means what _effective_sonarr/_effective_radarr accept; anything less
    never reaches the library download. Servers are deduplicated by the cache key the
    library cache itself uses (url without trailing slash plus the token), so two users
    sharing one server cost one download. The global config is always included.
    """
    from routers.media import _effective_radarr, _effective_sonarr

    servers: List[Server] = []
    seen: set = set()
    for row in [*user_rows, global_settings]:
        for service, effective, prefix in (
            ("Sonarr", _effective_sonarr, "sonarr"),
            ("Radarr", _effective_radarr, "radarr"),
        ):
            cfg = effective(row, None)
            if cfg is None:
                continue
            url = getattr(cfg, f"{prefix}_url")
            token = getattr(cfg, f"{prefix}_token")
            key = (service, f"{url.rstrip('/')}|{token}")
            if key in seen:
                continue
            seen.add(key)
            servers.append((service, url, token))
    return servers


async def _load_configs(session_factory: Callable[[], Any]) -> Tuple[list, Optional[Any]]:
    from sqlalchemy import or_, select
    from models.global_settings import GlobalSettings
    from models.users import UserSettings

    async with session_factory() as db:
        rows = (await db.execute(select(UserSettings).where(or_(
            UserSettings.sonarr_url.isnot(None), UserSettings.radarr_url.isnot(None),
        )))).scalars().all()
        global_settings = await db.get(GlobalSettings, 1)
    return list(rows), global_settings


async def _prewarm_one(semaphore: asyncio.Semaphore, service: str, url: str, token: str) -> bool:
    client = sonarr_client if service == "Sonarr" else radarr_client
    async with semaphore:
        try:
            if service == "Sonarr":
                result = await client.get_all_series_ids(url, token)
            else:
                result = await client.get_all_movie_tmdb_ids(url, token)
        except Exception as e:
            # Type only: the message may carry the server address.
            logger.warning(f"Arr library prewarm: {service} server failed ({type(e).__name__})")
            result = None
    if result is None:
        # The cache already logged the failure. Its failure marker would make every
        # request for failure_ttl skip the download (no badges) - without the prewarm
        # the first request simply tried, so drop the marker again.
        try:
            client.forget_failed_library(url, token)
        except Exception as e:
            logger.warning(f"Arr library prewarm: {service} cleanup failed ({type(e).__name__})")
        return False
    return True


async def _prewarm_servers(servers: List[Server], concurrency: int) -> List[Server]:
    """Prewarm the given servers; returns the ones that failed."""
    semaphore = asyncio.Semaphore(max(1, concurrency))
    results = await asyncio.gather(
        *(_prewarm_one(semaphore, *server) for server in servers), return_exceptions=True,
    )
    return [server for server, ok in zip(servers, results) if ok is not True]


async def prewarm_arr_libraries(
    session_factory: Callable[[], Any], concurrency: int = _CONCURRENCY, retry_delay: float = _RETRY_DELAY,
) -> int:
    """Download every configured Sonarr/Radarr library into the cache once,
    failed servers once more after retry_delay.

    Never raises: a failure only costs the warm cache, the request path still
    downloads on demand. Returns how many servers were prewarmed."""
    started = time.monotonic()
    try:
        rows, global_settings = await _load_configs(session_factory)
        servers = collect_servers(rows, global_settings)
    except Exception as e:
        logger.warning(f"Arr library prewarm: could not read the Arr settings ({type(e).__name__})")
        return 0
    if not servers:
        logger.info("Arr library prewarm: no Sonarr/Radarr server configured")
        return 0
    failed = await _prewarm_servers(servers, concurrency)
    logger.info(
        f"Arr library prewarm: {len(servers) - len(failed)} of {len(servers)} server(s) prewarmed "
        f"in {time.monotonic() - started:.1f} s"
    )
    if not failed:
        return len(servers)
    await asyncio.sleep(retry_delay)
    retried = len(failed)
    failed = await _prewarm_servers(failed, concurrency)
    logger.info(f"Arr library prewarm retry: {retried - len(failed)} of {retried} server(s) prewarmed")
    return len(servers) - len(failed)


def start_arr_prewarm(session_factory: Callable[[], Any]) -> asyncio.Task:
    """Schedule the prewarm in the background; the caller (app startup) does not wait."""
    return asyncio.create_task(prewarm_arr_libraries(session_factory))
