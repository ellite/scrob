"""TMDB fan-outs in enrich_with_state for series cards.

enrich_with_state fetched `tmdb.get_show` for every show without a local
`shows` row, only to compute episode totals. Every count it divides by that
total (watched, collected, mid-rewatch progress) is joined through the local
`shows` row, so for such a show all counts are 0 and the cards come out the
same with or without the TMDB data.

These tests pin the card fields for representative shows (they pass before
and after the change) and check which TMDB calls go out.
"""
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from models.base import Base, MediaType
from models.collection import Collection
from models.events import WatchEvent
from models.media import Media
from models.rewatch import RewatchProgress, ShowRewatch
from models.show import Show as ShowModel
from models.users import User
from routers import media


@compiles(JSONB, "sqlite")
def _jsonb(type_, compiler, **kw):
    return "JSON"


UID = 1
# Local shows (rows in `shows`).
RUNNING, ENDED, REWATCH, LOCAL_UNTOUCHED = 100, 200, 300, 400
# Shows only TMDB knows (typical search hits).
REMOTE_RUNNING, REMOTE_ENDED = 900, 901
SEASONS = [
    {"season_number": 0, "episode_count": 1},
    {"season_number": 1, "episode_count": 3},
    {"season_number": 2, "episode_count": 3},
]
FIELDS = ("watched", "collection_pct", "in_library", "watch_pct", "watch_started",
          "request_enabled", "is_monitored")


def _remote_show(tid):
    status = "Ended" if tid == REMOTE_ENDED else "Returning Series"
    return {"id": tid, "status": status, "seasons": SEASONS,
            "last_episode_to_air": {"season_number": 2, "episode_number": 1}}


class EnrichSeriesFanoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

        self.get_show = AsyncMock(side_effect=lambda tid, **kw: _remote_show(tid))
        self.get_show_light = AsyncMock(side_effect=lambda tid, **kw: _remote_show(tid))
        patches = [
            patch.object(media, "get_user_tmdb_key", AsyncMock(return_value="k" * 32)),
            patch.object(media, "check_tmdb_key", lambda key: bool(key)),
            patch.object(media.tmdb, "get_show", self.get_show),
            patch.object(media.tmdb, "get_show_light", self.get_show_light),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        # (tmdb_id, status, watched (s, e), collected (s, e), mid-rewatch progress (s, e) or None)
        shows = [
            (RUNNING, "Returning Series", [(1, 1), (1, 2)], [(1, 1)], None),
            (ENDED, "Ended", [(1, 1)], [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2), (2, 3)], None),
            (REWATCH, "Ended", [(s, e) for s in (1, 2) for e in (1, 2, 3)], [], [(1, 1)]),
            (LOCAL_UNTOUCHED, "Returning Series", [], [], None),
        ]
        async with self.Session() as db:
            db.add(User(id=UID, username="u", email="u@example.com", api_key="key-u"))
            for tmdb_id, status, watched, collected, rewatch in shows:
                show = ShowModel(tmdb_id=tmdb_id, title=f"s{tmdb_id}", status=status,
                                 tmdb_data={"seasons": SEASONS})
                db.add(show)
                await db.flush()
                rw = None
                if rewatch is not None:
                    rw = ShowRewatch(user_id=UID, show_id=show.id)
                    db.add(rw)
                    await db.flush()
                for sn, en in sorted(set(watched) | set(collected)):
                    ep = Media(tmdb_id=tmdb_id * 100 + sn * 10 + en, media_type=MediaType.episode,
                               title="e", show_id=show.id, season_number=sn, episode_number=en, adult=False)
                    db.add(ep)
                    await db.flush()
                    if (sn, en) in watched:
                        ev = WatchEvent(user_id=UID, media_id=ep.id, completed=True)
                        db.add(ev)
                        await db.flush()
                        if rw is not None and (sn, en) in rewatch:
                            db.add(RewatchProgress(rewatch_id=rw.id, media_id=ep.id, watch_event_id=ev.id))
                    if (sn, en) in collected:
                        db.add(Collection(user_id=UID, media_id=ep.id))
            await db.commit()

    async def enrich(self, items):
        async with self.Session() as db:
            await media.enrich_with_state(db, UID, items)
        return {(i["tmdb_id"], i.get("season_number")): {f: i.get(f) for f in FIELDS} for i in items}

    def _items(self):
        return [
            {"tmdb_id": RUNNING, "type": "series"},
            {"tmdb_id": ENDED, "type": "series"},
            {"tmdb_id": REWATCH, "type": "series"},
            {"tmdb_id": LOCAL_UNTOUCHED, "type": "series"},
            {"tmdb_id": REMOTE_RUNNING, "type": "series"},
            {"tmdb_id": REMOTE_ENDED, "type": "series"},
            {"tmdb_id": REMOTE_RUNNING, "type": "series", "season_number": 1},
            {"tmdb_id": RUNNING, "type": "series", "season_number": 1},
        ]

    async def test_card_fields_are_unchanged(self):
        def card(watched, coll, lib, wpct, started):
            return {"watched": watched, "collection_pct": coll, "in_library": lib,
                    "watch_pct": wpct, "watch_started": started,
                    "request_enabled": False, "is_monitored": False}

        nothing = card(False, 0, False, 0, False)
        expected = {
            # 3 + 1 aired (last aired S2E1 from the live call), 2 watched, 1 collected.
            (RUNNING, None): card(False, 25, True, 50, True),
            (ENDED, None): card(False, 100, True, 16, True),
            # Mid-rewatch: progress (1 episode), not the full history (6).
            (REWATCH, None): card(False, 0, False, 16, True),
            (LOCAL_UNTOUCHED, None): nothing,
            (REMOTE_RUNNING, None): nothing,
            (REMOTE_ENDED, None): nothing,
            (REMOTE_RUNNING, 1): nothing,
            (RUNNING, 1): card(False, 33, True, 66, True),
        }
        self.assertEqual(await self.enrich(self._items()), expected)

    async def test_no_show_details_fetched_for_shows_without_local_row(self):
        await self.enrich(self._items())
        self.get_show.assert_not_called()

    async def test_last_aired_call_once_for_running_local_show_with_progress(self):
        # RUNNING appears twice (show + season item); ENDED/REWATCH are final,
        # LOCAL_UNTOUCHED and the TMDB-only shows have no progress.
        await self.enrich(self._items())
        self.assertEqual([c.args[0] for c in self.get_show_light.await_args_list], [RUNNING])

    async def test_remote_show_with_prefetched_last_aired_stays_empty(self):
        got = await self.enrich([{
            "tmdb_id": REMOTE_RUNNING, "type": "series",
            "_last_episode_to_air": {"season_number": 2, "episode_number": 1},
        }])
        self.assertEqual(got[(REMOTE_RUNNING, None)], {
            "watched": False, "collection_pct": 0, "in_library": False, "watch_pct": 0,
            "watch_started": False, "request_enabled": False, "is_monitored": False,
        })
        self.get_show.assert_not_called()


if __name__ == "__main__":
    unittest.main()
