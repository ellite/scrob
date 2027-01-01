from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Float, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from core.sort_title import sort_title as make_sort_title

from .base import Base


class Show(Base):
    __tablename__ = "shows"

    id             : Mapped[int]             = mapped_column(Integer, primary_key=True)
    tmdb_id        : Mapped[Optional[int]]    = mapped_column(Integer, unique=True, nullable=True)
    tvdb_id        : Mapped[Optional[int]]    = mapped_column(Integer, unique=True, nullable=True)
    # Which provider's season/episode numbering this show's Media rows use:
    # "tmdb" (default) or "tvdb" (show created from TheTVDB with no TMDB
    # counterpart). Fixed at creation. Gaining the other provider's id later
    # backfills ids, it never renumbers - every watch event and progress row
    # hangs off the existing positions.
    canonical_source : Mapped[str]           = mapped_column(String(10), nullable=False, default="tmdb", server_default="tmdb")
    title          : Mapped[str]             = mapped_column(String(500), nullable=False)
    # A-Z key of title, kept in sync by the validator below (core/sort_title.py).
    sort_title     : Mapped[Optional[str]]   = mapped_column(String(500), nullable=True)
    original_title : Mapped[Optional[str]]   = mapped_column(String(500))
    overview       : Mapped[Optional[str]]   = mapped_column(Text)
    poster_path    : Mapped[Optional[str]]   = mapped_column(String(500))
    backdrop_path  : Mapped[Optional[str]]   = mapped_column(String(500))
    tmdb_rating    : Mapped[Optional[float]] = mapped_column(Float)
    status         : Mapped[Optional[str]]   = mapped_column(String(100))
    tagline        : Mapped[Optional[str]]   = mapped_column(Text)
    first_air_date : Mapped[Optional[str]]   = mapped_column(String(20))
    last_air_date  : Mapped[Optional[str]]   = mapped_column(String(20))
    tmdb_data      : Mapped[Optional[dict]]  = mapped_column(JSONB)
    created_at     : Mapped[datetime]        = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at     : Mapped[datetime]        = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    episodes : Mapped[list["Media"]] = relationship(back_populates="show")

    @validates("title")
    def _set_sort_title(self, _key, value):
        self.sort_title = make_sort_title(value)
        return value