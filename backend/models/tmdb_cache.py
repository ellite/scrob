from datetime import datetime

from sqlalchemy import DateTime, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class TmdbCache(Base):
    """Persisted copy of core/tmdb.py's in-memory response cache, so a restart
    doesn't send every page back to TMDB."""

    __tablename__ = "tmdb_cache"

    key        : Mapped[str]      = mapped_column(Text, primary_key=True)
    value      : Mapped[dict]     = mapped_column(JSONB, nullable=False)
    fetched_at : Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
