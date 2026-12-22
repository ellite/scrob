from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Enum, Float, Integer, String, func, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, UserRole


class User(Base):
    __tablename__ = "users"

    id            : Mapped[int]            = mapped_column(Integer, primary_key=True)
    email         : Mapped[str]            = mapped_column(String(255), unique=True, nullable=False)
    username      : Mapped[str]            = mapped_column(String(100), unique=True, nullable=False)
    password_hash : Mapped[Optional[str]]  = mapped_column(String(255), nullable=True)
    api_key       : Mapped[str]            = mapped_column(String(64), unique=True, nullable=False)
    role          : Mapped[UserRole]       = mapped_column(Enum(UserRole), nullable=False, default=UserRole.user)
    is_admin      : Mapped[bool]           = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    email_confirmed : Mapped[bool]           = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    totp_enabled  : Mapped[bool]           = mapped_column(Boolean, nullable=False, default=False)
    totp_secret   : Mapped[Optional[str]]  = mapped_column(String(255))
    created_at    : Mapped[datetime]       = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at    : Mapped[datetime]       = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)

    @property
    def display_name(self) -> str:
        if self.profile and self.profile.display_name:
            return self.profile.display_name
        return self.username

    @property
    def has_password(self) -> bool:
        return self.password_hash is not None

    settings          : Mapped[Optional["UserSettings"]]   = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")
    profile           : Mapped[Optional["UserProfileData"]] = relationship(back_populates="user", uselist=False, cascade="all, delete-orphan")
    collections       : Mapped[list["Collection"]]         = relationship(back_populates="user", cascade="all, delete-orphan")
    watch_events      : Mapped[list["WatchEvent"]]       = relationship(back_populates="user", cascade="all, delete-orphan")
    ratings           : Mapped[list["Rating"]]           = relationship(back_populates="user", cascade="all, delete-orphan")
    lists             : Mapped[list["List"]]             = relationship(back_populates="user", cascade="all, delete-orphan")
    totp_backup_codes : Mapped[list["TotpBackupCode"]]   = relationship(back_populates="user", cascade="all, delete-orphan")
    oidc_identities   : Mapped[list["OidcIdentity"]]     = relationship(back_populates="user", cascade="all, delete-orphan")


class UserSettings(Base):
    __tablename__ = "user_settings"

    id             : Mapped[int]            = mapped_column(Integer, primary_key=True)
    user_id        : Mapped[int]            = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    tmdb_api_key   : Mapped[Optional[str]]  = mapped_column(String(255))
    rpdb_api_key   : Mapped[Optional[str]]  = mapped_column(String(255))

    # Radarr integration
    radarr_url             : Mapped[Optional[str]] = mapped_column(String(500))
    radarr_token           : Mapped[Optional[str]] = mapped_column(String(500))
    radarr_root_folder     : Mapped[Optional[str]] = mapped_column(String(500))
    radarr_quality_profile : Mapped[Optional[int]] = mapped_column(Integer)
    radarr_tags            : Mapped[Optional[list[int]]] = mapped_column(JSONB)
    radarr_customize_on_add : Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    # Sonarr integration
    sonarr_url              : Mapped[Optional[str]] = mapped_column(String(500))
    sonarr_token            : Mapped[Optional[str]] = mapped_column(String(500))
    sonarr_root_folder      : Mapped[Optional[str]] = mapped_column(String(500))
    sonarr_quality_profile  : Mapped[Optional[int]] = mapped_column(Integer)
    sonarr_tags             : Mapped[Optional[list[int]]] = mapped_column(JSONB)
    sonarr_season_folder    : Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    sonarr_customize_on_add : Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    # Trakt OAuth app credentials (per-user)
    trakt_client_id          : Mapped[Optional[str]]      = mapped_column(String(255))
    trakt_client_secret      : Mapped[Optional[str]]      = mapped_column(String(255))

    # Trakt OAuth tokens
    trakt_access_token       : Mapped[Optional[str]]      = mapped_column(String(2000))
    trakt_refresh_token      : Mapped[Optional[str]]      = mapped_column(String(2000))
    trakt_token_expires_at   : Mapped[Optional[int]]      = mapped_column(BigInteger)  # Unix timestamp
    trakt_device_code        : Mapped[Optional[str]]      = mapped_column(String(255))  # Temporary during device auth
    trakt_code_verifier      : Mapped[Optional[str]]      = mapped_column(String(128))  # PKCE verifier, temporary during device auth (#457)

    # Trakt inbound sync flags (Trakt → Scrob)
    trakt_sync_watched       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    trakt_sync_ratings       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # Defaults off, like trakt_sync_lists - pulling a dropped show could
    # silently hide something from Next Up/Calendar the user never touched
    # in Scrob, which would be a surprising side effect for existing users.
    trakt_sync_dropped       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_history_cursor_at  : Mapped[Optional[datetime]] = mapped_column(DateTime)

    # Trakt outbound push flags (Scrob → Trakt)
    trakt_push_watched       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_push_ratings       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_push_collection    : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_push_dropped       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_scrobble           : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Show Trakt's public comments (not the user's own) on movie/show/season/episode pages
    trakt_show_comments      : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Trakt list import/export
    trakt_sync_lists         : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_push_lists         : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    trakt_watchlist_split    : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")  # unused since the native watchlist
    # Typed keys ("movie:603") as of the last watchlist reconcile with Trakt
    # (core/watchlist_reconcile.py). NULL = never reconciled.
    trakt_watchlist_synced_keys : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Trakt auto sync/push interval, in hours (null = disabled)
    trakt_auto_sync_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    trakt_auto_push_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # TVDB API key (optional personal override) + optional subscriber PIN, which
    # TheTVDB v4 requires alongside a subscriber-supported key on /login (#322).
    tvdb_api_key             : Mapped[Optional[str]]  = mapped_column(String(255))
    tvdb_subscriber_pin      : Mapped[Optional[str]]  = mapped_column(String(255))

    # Simkl OAuth credentials (PIN flow — client_id only, no secret needed)
    simkl_client_id          : Mapped[Optional[str]]  = mapped_column(String(255))

    # Simkl OAuth token
    simkl_access_token       : Mapped[Optional[str]]  = mapped_column(String(2000))
    simkl_device_code        : Mapped[Optional[str]]  = mapped_column(String(255))  # user_code during PIN auth (V1), "v2:<device_code>" during device auth (V2)
    # AUTH V2 only: 7-day access token + 180-day refresh token. NULL on a V1 connection.
    simkl_refresh_token      : Mapped[Optional[str]]  = mapped_column(String(2000))
    simkl_token_expires_at   : Mapped[Optional[int]]  = mapped_column(BigInteger)  # Unix timestamp

    # Simkl inbound sync flags (Simkl → Scrob)
    simkl_sync_watched       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    simkl_sync_ratings       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    simkl_sync_lists         : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    simkl_sync_dropped       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Same as trakt_watchlist_synced_keys, for the Simkl plan-to-watch list.
    simkl_watchlist_synced_keys : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Simkl outbound push flags (Scrob → Simkl)
    simkl_push_watched       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    simkl_push_ratings       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    simkl_push_dropped       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    simkl_scrobble           : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Simkl auto sync/push interval, in hours (null = disabled)
    simkl_auto_sync_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simkl_auto_push_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # WeTrakr OAuth tokens — no client_id/secret columns: Scrob ships a single
    # app-owned client_id (core/wetrakr.py), never a per-user one (the WeTrakr
    # dev asked for this, unlike Trakt/Simkl's per-user-app model).
    wetrakr_access_token       : Mapped[Optional[str]]      = mapped_column(String(2000))
    wetrakr_refresh_token      : Mapped[Optional[str]]      = mapped_column(String(2000))
    wetrakr_token_expires_at   : Mapped[Optional[int]]      = mapped_column(BigInteger)  # Unix timestamp
    wetrakr_device_code        : Mapped[Optional[str]]      = mapped_column(String(255))  # Temporary during device auth

    # WeTrakr inbound sync flags (WeTrakr → Scrob)
    wetrakr_sync_watched       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    wetrakr_sync_ratings       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")

    # WeTrakr outbound push flags (Scrob → WeTrakr)
    wetrakr_push_watched       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    wetrakr_push_ratings       : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # WeTrakr lists + comments (both directions)
    wetrakr_sync_lists         : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    wetrakr_push_lists         : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    wetrakr_sync_comments      : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True,  server_default="true")
    wetrakr_push_comments      : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # WeTrakr auto sync/push interval, in hours (null = disabled)
    wetrakr_auto_sync_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    wetrakr_auto_push_interval : Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # Incremental-sync bookmarks: the push only sends what is newer than
    # wetrakr_last_push_at, and the pull is skipped while WeTrakr's
    # /sync/last_activities "all" stamp still equals wetrakr_last_activity.
    wetrakr_last_push_at       : Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Own bookmark for list pushes, so a failing list never holds back (or
    # forces a resend of) the watched/ratings push.
    wetrakr_last_lists_push_at : Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    wetrakr_last_activity      : Mapped[Optional[str]]      = mapped_column(String(64), nullable=True)

    preferences    : Mapped[Optional[dict]] = mapped_column(JSONB)
    blur_explicit   : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    time_format_24h : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    use_hls_player  : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    show_play_button : Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    shuffle_next_up : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    minimalist_next_up : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Which rating badges show on posters and detail pages: "tmdb" (default) or
    # an MDBList source - see core/external_ratings.SOURCES. rating_show_tmdb
    # keeps the TMDB star next to the chosen source instead of replacing it.
    rating_source      : Mapped[str]  = mapped_column(String(20), nullable=False, default="tmdb", server_default="tmdb")
    rating_show_tmdb   : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    next_up_by_recent_watch : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    next_up_hidden_shows : Mapped[Optional[list[int]]] = mapped_column(JSONB, server_default="'[]'")
    # Dropped is stronger than hidden - unlike next_up_hidden_shows, dropped
    # items are also excluded from the Calendar and from Discover/
    # recommendations (#117). dropped_shows holds local Show.id values (same
    # convention as next_up_hidden_shows); dropped_movies holds local
    # Media.id values (movies have no next-up/hidden precedent to match).
    dropped_shows  : Mapped[Optional[list[int]]] = mapped_column(JSONB, server_default="'[]'")
    dropped_movies : Mapped[Optional[list[int]]] = mapped_column(JSONB, server_default="'[]'")
    # Titles the user hid from Explore (#187). Unlike dropped_*, these hold
    # TMDB ids: Explore results live in the TMDB id space and are mostly
    # titles with no local row, so hiding one never has to create a row.
    # server_default is "[]" unquoted (SQLAlchemy quotes it), so tables built
    # from the models in the SQLite tests get a default that parses as JSON.
    explore_hidden_movies : Mapped[Optional[list[int]]] = mapped_column(JSONB, server_default="[]")
    explore_hidden_shows  : Mapped[Optional[list[int]]] = mapped_column(JSONB, server_default="[]")
    hide_watched_from_recently_added : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Collapse consecutive same-show episodes within a date on the History
    # page into one row instead of listing each individually (#391).
    condense_history_by_show : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Watched button on an unwatched movie/episode logs a "Just now" play
    # straight away instead of opening the watch history popup (#568).
    one_click_watched : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Homepage section order and visibility, [{"key": ..., "visible": ...}]
    # (#114). Null means the default layout; the frontend fills in any
    # section added later (frontend/src/lib/homeSections.ts).
    home_sections : Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    # Grid or list layout per page, e.g. {"next_up": "list"} (#499, #120).
    # A page missing from the dict uses the grid.
    view_modes : Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # What to blur on things you haven't watched, e.g. {"overviews": true}
    # (#150). Null or all-false means spoiler protection is off.
    spoiler_protection : Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # Web UI language (e.g. "fr"). Null means the default, English.
    # Distinct from profile.metadata_language, which only
    # localizes TMDB/TVDB titles and overviews. The frontend mirrors it into
    # the ui_language cookie so SSR can render in it without an extra call.
    ui_language : Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # Prompt to rate an item right after it finishes playing (homepage Now
    # Playing bar drops the session -> star-rating popup), separately per type (#177).
    rate_prompt_movies   : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    rate_prompt_episodes : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")

    # Minutes within which a second watch of the same movie/episode is treated
    # as a duplicate of an existing one and not recorded again, regardless of
    # which source (webhook, import, manual entry, ...) either one came from
    # (#390). NULL/0 means "use the built-in minimum only" - see
    # core.watch_dedup.DEFAULT_DEDUP_WINDOW_MINUTES.
    duplicate_watch_window_minutes : Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Order key new shows start on when this user has made no per-show choice
    # - see UserShowEpisodeOrder, which always wins. NULL inherits the
    # server-wide default from GlobalSettings, the same override chain as
    # tvdb_api_key above.
    default_episode_order : Mapped[Optional[str]] = mapped_column(String(40), nullable=True)

    # MDBList — API key authentication
    mdblist_api_key: Mapped[Optional[str]] = mapped_column(String(255))
    mdblist_sync_watched: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    mdblist_sync_ratings: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    mdblist_sync_watchlist: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    mdblist_sync_dropped: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mdblist_push_watched: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mdblist_push_ratings: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mdblist_push_watchlist: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Same as trakt_watchlist_synced_keys, for the MDBList watchlist.
    mdblist_watchlist_synced_keys: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    mdblist_push_collection: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mdblist_push_dropped: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mdblist_scrobble: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # MDBList auto sync/push interval, in hours (null = disabled)
    mdblist_auto_sync_interval: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mdblist_auto_push_interval: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Bingebase integration
    bingebase_webhook_url: Mapped[Optional[str]] = mapped_column(String(500))
    bingebase_api_key: Mapped[Optional[str]] = mapped_column(String(255))
    bingebase_scrobble: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    bingebase_push_watched: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    bingebase_push_ratings: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    user : Mapped["User"] = relationship(back_populates="settings")


class TotpBackupCode(Base):
    __tablename__ = "totp_backup_codes"

    id      : Mapped[int]  = mapped_column(Integer, primary_key=True)
    user_id : Mapped[int]  = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    code    : Mapped[str]  = mapped_column(String(20), nullable=False)
    used    : Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    user : Mapped["User"] = relationship(back_populates="totp_backup_codes")