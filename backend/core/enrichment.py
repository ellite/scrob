import inspect
import logging

from sqlalchemy import select, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from core import tmdb
from core import tvdb as tvdb_client
from core.identity import external_ids_from_tmdb, link_media_ids
from models.media import Media, MediaType

logger = logging.getLogger(__name__)


async def get_or_create_tvdb_series_media(db: AsyncSession, tvdb_id: int) -> Media | None:
    """The series-type Media row (lists, ratings) of a TheTVDB-only show, built
    from its local Show. Such a show has no TMDB record to fetch from, so its
    row carries tvdb_id and no tmdb_id. None when the show isn't local yet
    (its show page creates it from TheTVDB)."""
    from core.identity import find_media, find_show

    existing = await find_media(db, MediaType.series, tvdb_id=tvdb_id)
    if existing:
        return existing
    show = await find_show(db, tvdb_id=tvdb_id)
    if show is None:
        return None
    media, _created = await create_media_safely(
        db, None, MediaType.series,
        tvdb_id=tvdb_id,
        title=show.title,
        poster_path=show.poster_path,
        backdrop_path=show.backdrop_path,
        release_date=show.first_air_date,
        overview=show.overview,
    )
    return media


async def create_media_safely(
    db: AsyncSession, tmdb_id: int | None, media_type: MediaType, **fields
) -> tuple[Media, bool]:
    """Add a new Media row, tolerating a concurrent insert of the same
    (tmdb_id, media_type) racing with this one. Returns (media, created) -
    created is False when the row returned is an existing one from a lost
    race, not the one just constructed from **fields.

    Dozens of call sites across the app each do their own "check for an
    existing row, then create if missing" - that check-then-create isn't
    atomic, so two concurrent calls for the same episode (e.g. a webhook
    delivered twice, or two connected media servers reporting the same play
    close together) could both decide it's missing and both insert, creating
    a silent duplicate. A unique index on (tmdb_id, media_type) now makes the
    loser of that race fail with IntegrityError instead - this catches that
    and returns whichever row actually won the race, so callers never see the
    difference between "created" and "lost the race, here's the real one"
    (see #157, whose crash was a downstream symptom of this exact problem).
    """
    media = Media(tmdb_id=tmdb_id, media_type=media_type, **fields)
    if tmdb_id is None:
        # No unique index applies to a null tmdb_id - nothing to race on.
        db.add(media)
        await db.flush()
        return media, True
    try:
        # add() happens *inside* the savepoint, not before it - add()-then-flush
        # must be a single unit the savepoint fully owns, or rolling back on
        # conflict leaves the session's flush-error state stuck even though the
        # SQL-level SAVEPOINT itself rolled back, poisoning every other pending
        # change in the session (verified against a real Postgres instance,
        # not just mocks - see this function's tests).
        async with db.begin_nested():
            db.add(media)
            await db.flush()
    except IntegrityError:
        result = await db.execute(
            select(Media)
            .where(Media.tmdb_id == tmdb_id, Media.media_type == media_type)
            .order_by(Media.id)
        )
        existing = result.scalars().first()
        if not existing:
            raise
        if media_type == MediaType.episode and (
            fields.get("season_number"), fields.get("episode_number")
        ) != (existing.season_number, existing.episode_number):
            # Same tmdb_id but disagreeing season/episode - almost certainly
            # TMDB having re-numbered this episode between two resolutions
            # (or, rarely, a genuine id collision between two unrelated
            # episodes) rather than a same-episode race. There's no safe way
            # to insert a second row for this tmdb_id, so the existing row is
            # still returned, but this is worth surfacing rather than masking.
            logger.warning(
                "Media tmdb_id=%s media_type=episode: existing row's season/episode "
                "(%s, %s) disagrees with the one just attempted (%s, %s) - reusing "
                "the existing row",
                tmdb_id,
                existing.season_number, existing.episode_number,
                fields.get("season_number"), fields.get("episode_number"),
            )
        return existing, False
    return media, True


def tmdb_season_covers(show_tmdb_data: dict | None, season_number: int, episode_number: int) -> bool:
    """True if the show's cached TMDB season list (shape: [{season_number,
    episode_count, name}, ...], as stored on Show.tmdb_data) plausibly has
    this season/episode position. Used to decide whether a TVDB episode with
    no local mapping genuinely has no TMDB counterpart (confidently absent,
    safe to enrich from TVDB directly) versus might still exist on TMDB but
    hasn't been matched yet (ambiguous — don't guess)."""
    if not show_tmdb_data:
        return False
    for season in show_tmdb_data.get("seasons", []):
        if season.get("season_number") == season_number:
            return episode_number <= (season.get("episode_count") or 0)
    return False


def is_ghost_candidate(media: Media) -> bool:
    """An episode row with no TMDB identity: either TVDB-sourced
    (``is_unmapped_tvdb_episode``) or a bare stub with no ids at all (#581)."""
    return media.media_type == MediaType.episode and media.tmdb_id is None


async def unreferenced_media_ids(db: AsyncSession, media_ids) -> set[int]:
    """Subset of ``media_ids`` that no user references anywhere (watch events,
    collection, ratings, list items, playback progress/sessions, rewatch
    progress) - safe to delete without losing any user data (#581)."""
    from models.events import WatchEvent
    from models.collection import Collection
    from models.ratings import Rating
    from models.lists import ListItem
    from models.playback_progress import PlaybackProgress
    from models.playback_session import PlaybackSession
    from models.rewatch import RewatchProgress

    remaining = set(media_ids)
    if not remaining:
        return remaining
    for model in (WatchEvent, Collection, Rating, ListItem, PlaybackProgress,
                  PlaybackSession, RewatchProgress):
        if not remaining:
            break
        res = await db.execute(
            select(model.media_id).where(model.media_id.in_(remaining)).distinct()
        )
        remaining -= {r[0] for r in res.all()}
    return remaining


def is_unmapped_tvdb_episode(media: Media) -> bool:
    """True if this episode Media row has a TVDB identity but no TMDB one -
    it was created from TheTVDB because TMDB has no counterpart (or none
    under the same numbering). Such rows must be excluded from anything sent
    to services keyed purely on TMDB ids, and their season/episode numbers
    are TVDB-native, not TMDB-canonical.

    Purely id-based since migration tvdb1st: the old ``tmdb_data.source``
    tag is still written for diagnostics but no longer decides anything."""
    return (
        media.media_type == MediaType.episode
        and media.tmdb_id is None
        and media.tvdb_id is not None
    )


async def enrich_episode_from_tvdb(media: Media, tvdb_episode_data: dict) -> None:
    """Populate a bare episode Media record from TVDB data (shape: core.tvdb's
    format_episode output) for an episode that has no TMDB counterpart.

    Stores the TVDB episode id in ``tvdb_id``. ``tmdb_id`` is left untouched
    (normally NULL for such a row); it is never used to smuggle a TVDB id.
    """
    tvdb_episode_id = tvdb_episode_data.get("tvdb_id")
    if tvdb_episode_id:
        media.tvdb_id = int(tvdb_episode_id)
    # TVDB sometimes has an episode with no name at all (see #173) - media.title
    # is NOT NULL, so a brand-new row (media.title still unset) needs a fallback
    # rather than crashing the insert. Episode 0 is a real episode number (not
    # "missing"), so this checks None explicitly rather than truthiness.
    episode_number = tvdb_episode_data.get("episode_number")
    if episode_number is None:
        episode_number = media.episode_number
    fallback_title = f"Episode {episode_number}" if episode_number is not None else "Untitled Episode"
    media.title = tvdb_episode_data.get("name") or media.title or fallback_title
    media.overview = tvdb_episode_data.get("overview")
    if tvdb_episode_data.get("image_url"):
        media.poster_path = tvdb_episode_data["image_url"]
    media.release_date = tvdb_episode_data.get("air_date")
    # See the matching comment in enrich_media (#169) - the top-level column,
    # not just tmdb_data.runtime, is what Now Playing/Continue Watching need.
    media.runtime = tvdb_episode_data.get("runtime") or media.runtime
    media.tmdb_data = {
        "runtime": tvdb_episode_data.get("runtime"),
        "tvdb_episode_id": tvdb_episode_id,
        "source": "tvdb",
    }


def _extract_release_dates(results: list) -> dict:
    us_entry = next((e for e in results if e.get("iso_3166_1") == "US"), None)
    digital = physical = None
    if us_entry:
        for rd in us_entry.get("release_dates", []):
            t = rd.get("type")
            d = (rd.get("release_date") or "")[:10] or None
            if t == 4 and not digital:
                digital = d
            elif t == 5 and not physical:
                physical = d
    return {"digital": digital, "physical": physical}


async def enrich_media(
    media: Media,
    api_key: str = None,
    series_tmdb_id: int = None,
    tvdb_id: int | None = None,
    tvdb_api_key: str | None = None,
    tvdb_lang: str | None = None,
    bypass_cache: bool = False,
) -> None:
    """Fetch TMDB metadata and update the media record in place.

    For an episode, falls back to TVDB (tvdb_id + tvdb_api_key) when TMDB
    doesn't have this season/episode - some shows have season structures
    that only line up under TVDB's numbering, not TMDB's (#162, #186).
    Callers that don't pass tvdb_id/tvdb_api_key get the old TMDB-only
    behavior unchanged.

    bypass_cache: skip the shared TMDB response cache - set this for a
    user-initiated "Refresh Metadata" action, where returning whatever was
    last fetched (possibly moments ago, from just browsing) would make the
    refresh silently do nothing.
    """
    if media.media_type == MediaType.movie and not media.tmdb_id:
        return
    if media.media_type == MediaType.episode and not series_tmdb_id and not (tvdb_id and tvdb_api_key):
        return

    cache_ttl = None if bypass_cache else tmdb.DEFAULT_CACHE_TTL

    try:
        if media.media_type == MediaType.movie:
            data = await tmdb.get_movie(media.tmdb_id, api_key=api_key, cache_ttl=cache_ttl)
            media.title = data.get("title") or media.title
            media.original_title = data.get("original_title")
            media.overview = data.get("overview")
            media.poster_path = tmdb.poster_url(data.get("poster_path"))
            media.backdrop_path = tmdb.poster_url(data.get("backdrop_path"), size="w1280")
            media.release_date = data.get("release_date")
            media.tmdb_rating = data.get("vote_average")
            # Also set the top-level column (not just tmdb_data.runtime) - the
            # Now Playing bar and Continue Watching need this to compute a live
            # progress percentage, and previously only a playback webhook's own
            # duration_ms ever set it, leaving it null until the first watch
            # actually reported one (see #169).
            media.runtime = data.get("runtime") or media.runtime
            has_mid_credits_scene, has_post_credits_scene = tmdb.extract_credits_stingers(data)
            media.tmdb_data = {
                "runtime": data.get("runtime"),
                "genres": [g["name"] for g in data.get("genres", [])],
                "external_ids": data.get("external_ids", {}),
                "cast": [
                    {"name": c["name"], "character": c.get("character", ""), "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185")}
                    for c in data.get("credits", {}).get("cast", [])[:10]
                ],
                "tagline": data.get("tagline"),
                "status": data.get("status"),
                "adult": data.get("adult", False),
                "release_dates": _extract_release_dates((data.get("release_dates") or {}).get("results", [])),
                "has_mid_credits_scene": has_mid_credits_scene,
                "has_post_credits_scene": has_post_credits_scene,
            }
            media.adult = data.get("adult", False)
            _, imdb_id = external_ids_from_tmdb(data)
            link_media_ids(media, imdb_id=imdb_id)

        elif media.media_type == MediaType.series:
            if not media.tmdb_id:
                return
            data = await tmdb.get_show(media.tmdb_id, api_key=api_key, cache_ttl=cache_ttl)
            media.title = data.get("name") or media.title
            media.original_title = data.get("original_name")
            media.overview = data.get("overview")
            media.poster_path = tmdb.poster_url(data.get("poster_path"))
            media.backdrop_path = tmdb.poster_url(data.get("backdrop_path"), size="w1280")
            media.release_date = data.get("first_air_date")
            media.tmdb_rating = data.get("vote_average")
            media.tmdb_data = {
                "genres": [g["name"] for g in data.get("genres", [])],
                "cast": [
                    {"name": c["name"], "character": c.get("character", ""), "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185")}
                    for c in data.get("credits", {}).get("cast", [])[:10]
                ],
                "tagline": data.get("tagline"),
                "status": data.get("status"),
                "adult": data.get("adult", False),
                "external_ids": data.get("external_ids", {}),
            }
            media.adult = data.get("adult", False)
            series_tvdb_id, imdb_id = external_ids_from_tmdb(data)
            link_media_ids(media, tvdb_id=series_tvdb_id, imdb_id=imdb_id)

        elif media.media_type == MediaType.episode:
            if media.season_number is None or media.episode_number is None:
                return
            data = None
            tmdb_error: Exception | None = None
            if series_tmdb_id:
                try:
                    data = await tmdb.get_episode(
                        series_tmdb_id, media.season_number, media.episode_number, api_key=api_key, cache_ttl=cache_ttl,
                    )
                except Exception as e:
                    tmdb_error = e

            if data:
                media.tmdb_id = data.get("id") or media.tmdb_id
                ep_tvdb_id, ep_imdb_id = external_ids_from_tmdb(data)
                link_media_ids(media, tvdb_id=ep_tvdb_id, imdb_id=ep_imdb_id)
                media.title = data.get("name") or media.title
                media.overview = data.get("overview")
                media.poster_path = tmdb.poster_url(data.get("still_path"), size="w500")
                media.release_date = data.get("air_date")
                media.tmdb_rating = data.get("vote_average")
                # See the matching comment in the movie branch above (#169).
                media.runtime = data.get("runtime") or media.runtime
                media.tmdb_data = {
                    "runtime": data.get("runtime"),
                    "cast": [
                        {
                            "name": c["name"],
                            "character": c.get("character", ""),
                            "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185")
                        }
                        for c in data.get("credits", {}).get("cast", [])[:10]
                    ],
                }
            elif tvdb_id and tvdb_api_key:
                # TMDB either doesn't have this show at all, or doesn't have
                # this season/episode under the same numbering TVDB uses for
                # it (#162, #186) - fall back to the show's TVDB match.
                raw_eps = await tvdb_client.get_series_episodes(tvdb_id, media.season_number, tvdb_api_key, language=tvdb_lang)
                tvdb_ep = next(
                    (tvdb_client.format_episode(e) for e in raw_eps if e.get("number") == media.episode_number),
                    None,
                )
                if not tvdb_ep:
                    raise tmdb_error or Exception(
                        f"Episode S{media.season_number}E{media.episode_number} not found on TMDB or TVDB"
                    )
                await enrich_episode_from_tvdb(media, tvdb_ep)
            elif tmdb_error:
                raise tmdb_error

    except Exception as e:
        # Don't let TMDB failures break webhook processing.
        # Set tmdb_data to an empty dict (not None) so the sync heal-check knows
        # enrichment was already attempted and won't retry it indefinitely.
        if media.tmdb_data is None:
            media.tmdb_data = {}
        from httpx import HTTPStatusError
        # media.title/tmdb_id are frequently still unset at this point (title is
        # only assigned a few lines up, from the TMDB response that just failed;
        # tmdb_id for episodes is only assigned on a successful fetch) — include
        # the row's own identity (id, if already flushed; type; season/episode;
        # show_id) so a repeat failure can actually be traced back to a row.
        context = (
            f"media_id={media.id!r} type={media.media_type} "
            f"season={media.season_number!r} episode={media.episode_number!r} "
            f"show_id={media.show_id!r} series_tmdb_id={series_tmdb_id!r}"
        )
        if isinstance(e, HTTPStatusError) and e.response.status_code == 404:
            print(f"  TMDB enrich SKIPPED for {media.title!r} (tmdb_id={media.tmdb_id!r}): not found on TMDB [{context}]")
        else:
            import traceback
            print(f"  TMDB enrich FAILED for {media.title!r} (tmdb_id={media.tmdb_id!r}): {e} [{context}]")
            traceback.print_exc()


def _same_title(a: str | None, b: str | None) -> bool:
    norm = lambda t: " ".join((t or "").casefold().split())
    return bool(norm(a)) and norm(a) == norm(b)


async def apply_media_change_safely(
    db: AsyncSession, media: Media, mutate, *, position_is_authoritative: bool = False
) -> Media:
    """Run `mutate()` against an *already-persisted* Media row and flush the
    result, tolerating a conflict if it just reassigned media.tmdb_id to a
    value some other row (of the same media_type) already claims.

    Several flows mutate an existing row's tmdb_id after the fact - most
    commonly a stub row (created with tmdb_id=None because it couldn't be
    matched yet) finally getting resolved by a later sync, a manual "match
    unmatched movie/episode" action, or an orphan-healing pass. Sharing a
    tmdb_id is possible (TMDB re-numbering, or a genuine coincidence) even
    though it's rare, and it must not crash the whole request/batch when it
    happens - this returns the pre-existing row instead.

    `mutate` may be sync or async, and MUST be the thing that actually changes
    media.tmdb_id - it needs to run *inside* this function's savepoint, not
    before calling this function, or the recovery below can't work (same
    lesson as create_media_safely's add()-inside-savepoint requirement: a
    state change made outside the savepoint's scope leaves the session's
    flush-error state stuck even after the SQL-level SAVEPOINT rolls back,
    poisoning every other pending change in the session - verified against a
    real Postgres instance, not just mocks).

    A media row still being created in the *same* flush cycle (media.id is
    None) doesn't need any of this - that creation's own savepoint already
    covers it, so `mutate` just runs directly.

    `position_is_authoritative=True` tells this function that `mutate` got
    its tmdb_id by looking up media's *own* season/episode position on TMDB
    (e.g. a TMDB season listing keyed by episode_number). If that id clashes
    with another row of the same show and season carrying the same title,
    TMDB re-numbered the episode: the other row sits at a stale position.
    The stub is merged into it and it moves to the stub's (current) position,
    instead of the stub being re-resolved, and failing, on every sync.
    """
    if media.id is None:
        result = mutate()
        if inspect.isawaitable(result):
            await result
        return media

    # Captured up front: after a savepoint rolls back, SQLAlchemy expires the
    # touched object's attributes, and reading one back triggers an implicit
    # (sync) reload that isn't safe under AsyncSession outside an awaited
    # context (raises MissingGreenlet) - so nothing on `media` gets read again
    # once the except block below is reached. Everything needed there is
    # captured into plain local variables first instead.
    original_tmdb_id = media.tmdb_id
    original_media_id = media.id
    original_media_type = media.media_type
    original_show_id = media.show_id
    original_season = media.season_number
    original_episode = media.episode_number
    original_title = media.title
    resolved_tmdb_id: int | None = None
    try:
        async with db.begin_nested():
            result = mutate()
            if inspect.isawaitable(result):
                await result
            resolved_tmdb_id = media.tmdb_id  # read before the flush, never after
            await db.flush()
    except IntegrityError:
        if resolved_tmdb_id is None or resolved_tmdb_id == original_tmdb_id:
            # Not actually about the id we changed - re-raise rather than mask
            # an unrelated conflict (e.g. on some other dirty row in this flush).
            raise
        result = await db.execute(
            select(Media)
            .where(Media.tmdb_id == resolved_tmdb_id, Media.media_type == original_media_type)
            .order_by(Media.id)
        )
        existing = result.scalars().first()
        if not existing or existing.id == original_media_id:
            raise
        logger.warning(
            "Media.tmdb_id=%s just resolved for media.id=%s but media.id=%s already "
            "has it - discarding the change and using the existing row instead",
            resolved_tmdb_id, original_media_id, existing.id,
        )
        # Two rows for the very same episode (same show, season and number):
        # the one that lost is a leftover stub. Merge it into the winner so it
        # stops being re-enriched, and failing, on every sync (#463).
        same_position = (existing.show_id, existing.season_number, existing.episode_number) == (
            original_show_id, original_season, original_episode
        )
        # TMDB re-numbered this episode within its season: the existing row is
        # the same episode at the position TMDB used to give it.
        renumbered = (
            position_is_authoritative
            and not same_position
            and original_episode is not None
            and (existing.show_id, existing.season_number) == (original_show_id, original_season)
            and _same_title(existing.title, original_title)
        )
        if renumbered:
            from core.episode_order import _merge_episode_media
            from models.comments import Comment
            from sqlalchemy import update

            loser = await db.get(Media, original_media_id)
            if loser is not None:
                stale_episode = existing.episode_number
                try:
                    async with db.begin_nested():
                        # The stub's files are the ones the source reports at the
                        # current position - keep them on the surviving row.
                        await _merge_episode_media(
                            db, existing, loser, keep_divergent_files=True, rekey_comments=False
                        )
                        await db.flush()
                        existing.episode_number = original_episode
                        await db.execute(
                            update(Comment).where(
                                Comment.media_type == "episode",
                                Comment.tmdb_id == existing.tmdb_id,
                                Comment.season_number == original_season,
                                Comment.episode_number == stale_episode,
                            ).values(episode_number=original_episode)
                        )
                        await db.flush()
                    logger.warning(
                        "TMDB re-numbered episode tmdb_id=%s (show_id=%s S%sE%s -> E%s): merged stub "
                        "media.id=%s into media.id=%s and moved it to the current position",
                        resolved_tmdb_id, original_show_id, original_season, stale_episode,
                        original_episode, original_media_id, existing.id,
                    )
                except Exception:
                    logger.exception(
                        "Could not fold re-numbered stub media.id=%s into media.id=%s",
                        original_media_id, existing.id,
                    )
            return existing
        if (
            original_media_type == MediaType.episode
            and original_show_id is not None
            and same_position
        ):
            from core.episode_order import _merge_episode_media

            loser = await db.get(Media, original_media_id)
            if loser is not None:
                try:
                    async with db.begin_nested():
                        await _merge_episode_media(db, existing, loser, rekey_comments=False)
                except Exception:
                    logger.exception(
                        "Could not merge duplicate episode media.id=%s into media.id=%s",
                        original_media_id, existing.id,
                    )
        return existing
    return media


async def enrich_media_safely(
    db: AsyncSession,
    media: Media,
    api_key: str = None,
    series_tmdb_id: int = None,
    tvdb_id: int | None = None,
    tvdb_api_key: str | None = None,
    tvdb_lang: str | None = None,
) -> Media:
    """enrich_media(), wrapped so a newly-resolved episode tmdb_id that
    collides with another row returns the pre-existing row instead of
    crashing. Use this instead of a plain enrich_media() call anywhere the
    media passed in already has an id from an earlier create_media_safely()
    call - see apply_media_change_safely for the full explanation."""
    return await apply_media_change_safely(
        db,
        media,
        lambda: enrich_media(
            media,
            api_key=api_key,
            series_tmdb_id=series_tmdb_id,
            tvdb_id=tvdb_id,
            tvdb_api_key=tvdb_api_key,
            tvdb_lang=tvdb_lang,
        ),
    )
