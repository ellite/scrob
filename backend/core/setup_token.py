"""One-time setup token that gates claiming a fresh instance (#81).

While the database has no users, whoever registers first becomes the admin,
and anyone can restore a backup over the empty database. On an instance that
is already reachable from the internet, that lets a stranger claim it before
the operator does. Both actions therefore require a setup token while no users
exist.

The token is SETUP_TOKEN from the environment when set. Otherwise one is
generated, stored in DATA_DIR/setup-token (so it survives restarts and is the
same for every worker) and printed to the server log. It is deleted once the
first account exists.
"""

import hmac
import logging
import secrets
from pathlib import Path

from core.config import settings

logger = logging.getLogger("uvicorn.error")

TOKEN_FILENAME = "setup-token"


def _token_path() -> Path:
    return Path(settings.data_dir) / TOKEN_FILENAME


def get_setup_token() -> str:
    """The token a first registration or bootstrap restore must present."""
    if settings.setup_token:
        return settings.setup_token
    path = _token_path()
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(18)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return token


def verify_setup_token(candidate: str | None) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip().encode(), get_setup_token().encode())


def announce_setup_token() -> None:
    """Log where to find the token. Called at startup while no users exist."""
    token = get_setup_token()
    if settings.setup_token:
        logger.warning(
            "Scrob has no users yet. Create the admin account at /register "
            "with the setup token from the SETUP_TOKEN environment variable."
        )
    else:
        logger.warning(
            "Scrob has no users yet. Create the admin account at /register "
            "with this setup token: %s (also stored in %s)",
            token,
            _token_path(),
        )


def discard_setup_token() -> None:
    """Remove the generated token once the instance has its first user."""
    try:
        _token_path().unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove the setup token file: %s", exc)
