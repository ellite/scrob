"""#584: a Nuvio/Stremio pull imports an episode's mid-playback position and,
later, its completed watch. The position must not outlive the completion in
Continue Watching, while a newer partial rewatch must survive."""
import asyncio
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from sqlalchemy import select, update, delete, text, and_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from models.base import Base, MediaType
from models.events import WatchEvent
from models.media import Media
from models.playback_progress import PlaybackProgress
from models.users import User
from routers.sync import _prune_obsolete_progress

USER, OTHER = 1, 2
DONE = datetime(2026, 11, 1, 20, 0, 0)


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


class PruneObsoleteProgressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import models  # noqa: F401 - registers every table

        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)
        async with self.Session() as db:
            for i in (1, 2, 3):
                db.add(Media(id=i, media_type=MediaType.episode, title=f"Ep {i}"))
            await db.commit()

    async def _seed(self, *, progress, watches):
        async with self.Session() as db:
            for item in progress:
                user_id, media_id, updated_at = item[:3]
                progress_percent = item[3] if len(item) > 3 else 0.5
                progress_seconds = item[4] if len(item) > 4 else 60
                db.add(PlaybackProgress(
                    user_id=user_id, media_id=media_id, progress_percent=progress_percent,
                    progress_seconds=progress_seconds, updated_at=updated_at,
                ))
            for item in watches:
                user_id, media_id, watched_at, completed = item[:4]
                source = item[4] if len(item) > 4 else "nuvio"
                db.add(WatchEvent(
                    user_id=user_id, media_id=media_id, watched_at=watched_at,
                    completed=completed, play_count=1, progress_percent=1.0, source=source,
                ))
            await db.commit()

    async def _remaining(self, user_id=USER):
        async with self.Session() as db:
            result = await db.execute(select(PlaybackProgress.media_id).where(PlaybackProgress.user_id == user_id))
            return sorted(r[0] for r in result.all())

    async def test_pause_resume_finish_clears_the_old_position(self):
        # paused at 20:00 minus an hour, finished at 20:00
        await self._seed(
            progress=[(USER, 1, DONE - timedelta(hours=1))],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 1)
        self.assertEqual(await self._remaining(), [])

    async def test_newer_partial_rewatch_is_kept(self):
        await self._seed(
            progress=[(USER, 1, DONE + timedelta(days=3))],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)
        self.assertEqual(await self._remaining(), [1])

    async def test_position_reported_just_as_playback_finished_is_cleared(self):
        # A stale tail report near the end of playback (e.g. 95%) arriving 2 minutes
        # after completion is pruned.
        await self._seed(
            progress=[(USER, 1, DONE + timedelta(minutes=2), 0.95)],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 1)
        self.assertEqual(await self._remaining(), [])

    async def test_recent_partial_rewatch_within_grace_window_is_kept(self):
        # A genuine rewatch started 2 minutes after completion (e.g. at 15% progress)
        # must not be pruned by the stale progress cleanup.
        await self._seed(
            progress=[(USER, 1, DONE + timedelta(minutes=2), 0.15)],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)
        self.assertEqual(await self._remaining(), [1])

    async def test_recent_partial_rewatch_at_midpoint_within_grace_window_is_kept(self):
        # Even a partial rewatch at 50% within the grace window is preserved.
        await self._seed(
            progress=[(USER, 1, DONE + timedelta(minutes=2), 0.50)],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)
        self.assertEqual(await self._remaining(), [1])

    async def test_stale_tail_report_at_tail_threshold_is_cleared(self):
        # Stale tail report right at TAIL_PROGRESS_THRESHOLD (0.85) is cleared.
        await self._seed(
            progress=[(USER, 1, DONE + timedelta(minutes=2), 0.85)],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 1)
        self.assertEqual(await self._remaining(), [])

    async def test_recent_partial_rewatch_kept_for_non_nuvio_sources(self):
        await self._seed(
            progress=[
                (USER, 1, DONE + timedelta(minutes=2), 0.10),
                (USER, 2, DONE + timedelta(minutes=2), 0.20),
                (USER, 3, DONE + timedelta(minutes=2), 0.30),
            ],
            watches=[
                (USER, 1, DONE, True, "jellyfin"),
                (USER, 2, DONE, True, "plex"),
                (USER, 3, DONE, True, "arvio"),
            ],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)
        self.assertEqual(await self._remaining(), [1, 2, 3])

    async def test_position_without_any_completed_watch_is_kept(self):
        await self._seed(
            progress=[(USER, 1, DONE)],
            watches=[(USER, 1, DONE + timedelta(hours=1), False)],  # not completed
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)
        self.assertEqual(await self._remaining(), [1])

    async def test_watch_with_unknown_date_never_clears_progress(self):
        await self._seed(progress=[(USER, 1, DONE)], watches=[(USER, 1, None, True)])
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)

    async def test_other_users_watches_and_progress_are_untouched(self):
        await self._seed(
            progress=[(USER, 1, DONE - timedelta(hours=1)), (OTHER, 1, DONE - timedelta(hours=1))],
            watches=[(OTHER, 2, DONE, True), (USER, 3, DONE, True)],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)
        self.assertEqual(await self._remaining(USER), [1])
        self.assertEqual(await self._remaining(OTHER), [1])

    async def test_only_the_finished_episode_is_cleared(self):
        await self._seed(
            progress=[(USER, 1, DONE - timedelta(hours=1)), (USER, 2, DONE - timedelta(hours=1))],
            watches=[(USER, 1, DONE, True)],
        )
        async with self.Session() as db:
            await _prune_obsolete_progress(db, USER)
        self.assertEqual(await self._remaining(), [2])

    async def test_no_progress_rows_is_a_noop(self):
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 0)

    async def test_prune_clears_old_position_for_non_nuvio_sources(self):
        # #584: Jellyfin, Plex, Emby, and ARVIO syncs also record completed watches.
        # Ensure _prune_obsolete_progress drops stale positions regardless of source.
        await self._seed(
            progress=[
                (USER, 1, DONE - timedelta(hours=1)),
                (USER, 2, DONE - timedelta(hours=1)),
                (USER, 3, DONE - timedelta(hours=1)),
            ],
            watches=[
                (USER, 1, DONE, True, "jellyfin"),
                (USER, 2, DONE, True, "plex"),
                (USER, 3, DONE, True, "arvio"),
            ],
        )
        async with self.Session() as db:
            self.assertEqual(await _prune_obsolete_progress(db, USER), 3)
        self.assertEqual(await self._remaining(), [])

    async def test_concurrent_rewatch_update_interleaving_preserves_updated_row(self):
        # BEL-65: Reproduction of data-loss race.
        # Transaction A observes stale progress and identifies it as obsolete.
        # Before A executes DELETE, Transaction B updates the progress row to
        # newer genuine rewatch progress and commits.
        # Guarded deletion must preserve the updated row while pruning untouched rows.
        stale_time = DONE - timedelta(hours=1)
        await self._seed(
            progress=[
                (USER, 1, stale_time, 0.5),
                (USER, 2, stale_time, 0.5),
            ],
            watches=[
                (USER, 1, DONE, True),
                (USER, 2, DONE, True),
            ],
        )

        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                # Intercept execution right before the DELETE executes
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    # Transaction B runs concurrently and updates item 1 to a new rewatch
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
                            .values(
                                progress_percent=0.25,
                                progress_seconds=300,
                                updated_at=DONE + timedelta(minutes=10),
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, USER)

        self.assertTrue(interleaved)
        # Media 1 was modified concurrently and must be preserved.
        # Media 2 was untouched and must be pruned.
        self.assertEqual(deleted, 1)
        self.assertEqual(await self._remaining(), [1])

        # Verify Media 1's content in the database reflects Transaction B's update
        async with self.Session() as db:
            p1 = (await db.execute(
                select(PlaybackProgress).where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
            )).scalar_one()
            self.assertEqual(p1.progress_percent, 0.25)
            self.assertEqual(p1.progress_seconds, 300)
            self.assertEqual(p1.updated_at, DONE + timedelta(minutes=10))

    async def test_concurrent_rewatch_update_all_items_interleaving_preserves_all(self):
        # BEL-65: If all obsolete rows are concurrently updated to newer rewatches
        # before DELETE executes, atomic guarded deletion must preserve all of them
        # and return 0.
        stale_time = DONE - timedelta(hours=1)
        await self._seed(
            progress=[
                (USER, 1, stale_time, 0.5),
            ],
            watches=[
                (USER, 1, DONE, True),
            ],
        )

        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
                            .values(
                                progress_percent=0.10,
                                progress_seconds=120,
                                updated_at=DONE + timedelta(minutes=5),
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, USER)

        self.assertTrue(interleaved)
        self.assertEqual(deleted, 0)
        self.assertEqual(await self._remaining(), [1])

    async def test_concurrent_update_retaining_source_timestamp_preserves_row(self):
        # BEL-66: Reproduction of data-loss race when concurrent sync writes
        # changed progress with a source-provided timestamp equal to the observed timestamp
        # (_apply_nuvio_progress around line 4790, ARVIO lines 6289-6382).
        # Transaction A observes stale progress and identifies it as obsolete.
        # Before A executes DELETE, Transaction B updates progress_seconds and progress_percent,
        # but retains updated_at equal to the observed stale_time.
        # The guard must compare all observed mutable columns and preserve the row.
        stale_time = DONE - timedelta(hours=1)
        await self._seed(
            progress=[
                (USER, 1, stale_time, 0.5, 60),
            ],
            watches=[
                (USER, 1, DONE, True),
            ],
        )

        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    # Transaction B simulates _apply_nuvio_progress / ARVIO writing updated progress
                    # where the source timestamp equals the existing updated_at
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
                            .values(
                                progress_percent=0.25,
                                progress_seconds=300,
                                updated_at=stale_time,
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, USER)

        self.assertTrue(interleaved)
        self.assertEqual(deleted, 0)
        self.assertEqual(await self._remaining(), [1])

        async with self.Session() as db:
            p1 = (await db.execute(
                select(PlaybackProgress).where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
            )).scalar_one()
            self.assertEqual(p1.progress_percent, 0.25)
            self.assertEqual(p1.progress_seconds, 300)
            self.assertEqual(p1.updated_at, stale_time)

    async def test_concurrent_update_only_progress_seconds_with_retained_timestamp_preserves_row(self):
        # BEL-66: If only progress_seconds changes while progress_percent and updated_at
        # match the observed state, the guard must detect the changed progress and preserve it.
        stale_time = DONE - timedelta(hours=1)
        await self._seed(
            progress=[
                (USER, 1, stale_time, 0.5, 60),
            ],
            watches=[
                (USER, 1, DONE, True),
            ],
        )

        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
                            .values(
                                progress_seconds=180,
                                updated_at=stale_time,
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, USER)

        self.assertTrue(interleaved)
        self.assertEqual(deleted, 0)
        self.assertEqual(await self._remaining(), [1])

        async with self.Session() as db:
            p1 = (await db.execute(
                select(PlaybackProgress).where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
            )).scalar_one()
            self.assertEqual(p1.progress_seconds, 180)
            self.assertEqual(p1.progress_percent, 0.5)

    async def test_concurrent_update_only_progress_percent_with_retained_timestamp_preserves_row(self):
        # BEL-66: If only progress_percent changes while progress_seconds and updated_at
        # match the observed state, the guard must detect the changed progress and preserve it.
        stale_time = DONE - timedelta(hours=1)
        await self._seed(
            progress=[
                (USER, 1, stale_time, 0.5, 60),
            ],
            watches=[
                (USER, 1, DONE, True),
            ],
        )

        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
                            .values(
                                progress_percent=0.75,
                                updated_at=stale_time,
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, USER)

        self.assertTrue(interleaved)
        self.assertEqual(deleted, 0)
        self.assertEqual(await self._remaining(), [1])

        async with self.Session() as db:
            p1 = (await db.execute(
                select(PlaybackProgress).where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
            )).scalar_one()
            self.assertEqual(p1.progress_percent, 0.75)
            self.assertEqual(p1.progress_seconds, 60)

    async def test_concurrent_update_mixed_items_retaining_timestamp(self):
        # BEL-66: In a batch with multiple obsolete items, only the item concurrently
        # updated with retained timestamp is preserved; untouched obsolete items are deleted.
        stale_time = DONE - timedelta(hours=1)
        await self._seed(
            progress=[
                (USER, 1, stale_time, 0.5, 60),
                (USER, 2, stale_time, 0.5, 60),
            ],
            watches=[
                (USER, 1, DONE, True),
                (USER, 2, DONE, True),
            ],
        )

        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
                            .values(
                                progress_percent=0.30,
                                progress_seconds=360,
                                updated_at=stale_time,
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, USER)

        self.assertTrue(interleaved)
        self.assertEqual(deleted, 1)
        self.assertEqual(await self._remaining(), [1])

        async with self.Session() as db:
            p1 = (await db.execute(
                select(PlaybackProgress).where(PlaybackProgress.user_id == USER, PlaybackProgress.media_id == 1)
            )).scalar_one()
            self.assertEqual(p1.progress_percent, 0.30)
            self.assertEqual(p1.progress_seconds, 360)


class PostgresDistinctConnectionInterleavingTests(unittest.IsolatedAsyncioTestCase):
    """Verifies guarded cleanup transaction interleaving on PostgreSQL with distinct connections.

    Concurrency and Database Semantics / Limitations Note:
    - Existing unit tests execute on in-memory SQLite using SQLAlchemy's StaticPool, which
      uses a single shared connection and serializes execution.
    - On PostgreSQL with distinct connections:
      Scrob runs under PostgreSQL's default READ COMMITTED transaction isolation level.
      1. Transaction A (connection 1) reads PlaybackProgress rows and observes (id, media_id,
         updated_at, progress_percent, progress_seconds), finding obsolete candidates.
      2. Concurrently, Transaction B (connection 2, e.g. _apply_nuvio_progress or ARVIO sync)
         updates a progress row (e.g. progress_seconds or progress_percent changed while
         keeping updated_at unchanged) and commits.
      3. Transaction A executes the atomic guarded DELETE:
         DELETE FROM playback_progress WHERE user_id = :u AND (
             id = :pid AND updated_at = :ts AND progress_percent = :pct AND progress_seconds = :sec
         )
      4. Under PostgreSQL READ COMMITTED isolation rules, the DELETE statement inspects candidate
         rows and re-evaluates the WHERE predicate against the latest committed version of
         the tuple. Because progress_seconds and/or progress_percent have been modified by
         Transaction B, the predicate evaluates to FALSE and PostgreSQL does NOT delete the row.
      5. If Transaction B is still in-flight (uncommitted) when Transaction A reaches the row,
         PostgreSQL blocks Transaction A on the row lock until Transaction B commits, then
         re-evaluates the predicate on the new tuple version and skips deletion.
      6. Under REPEATABLE READ or SERIALIZABLE isolation, if Transaction B commits a concurrent
         update to the row, Transaction A's DELETE would raise a serialization failure (40001),
         which also prevents data loss by rolling back Transaction A.
    """

    async def asyncSetUp(self):
        # Require an explicitly configured isolated test database via POSTGRES_TEST_DATABASE_URL.
        # Never accept generic TEST_DATABASE_URL, and never probe default/host endpoints or reach non-test databases.
        raw_url = os.getenv("POSTGRES_TEST_DATABASE_URL", "").strip()

        if not raw_url:
            raise unittest.SkipTest(
                "PostgreSQL distinct connection tests require an explicitly configured "
                "isolated test database via POSTGRES_TEST_DATABASE_URL. "
                "Transaction interleaving mechanics and READ COMMITTED concurrency guarantees "
                "are explicitly documented in class docstring."
            )

        if raw_url.startswith("postgresql://"):
            pg_url = "postgresql+asyncpg://" + raw_url[len("postgresql://"):]
        elif raw_url.startswith("postgresql+asyncpg://"):
            pg_url = raw_url
        else:
            raise unittest.SkipTest(
                "Configured test database URL must use a postgresql scheme. "
                "Transaction interleaving mechanics and READ COMMITTED concurrency guarantees "
                "are explicitly documented in class docstring."
            )

        # Establish an explicitly isolated test schema for this test run
        self.test_schema = f"test_iso_{uuid.uuid4().hex}"
        self.pg_url = pg_url

        bootstrap_engine = None
        schema_created = False
        setup_exc = None
        try:
            bootstrap_engine = create_async_engine(pg_url, pool_size=1, connect_args={"timeout": 5})
            async with bootstrap_engine.connect() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{self.test_schema}"'))
                # Register schema drop cleanup immediately once schema creation statement has run.
                # In LIFO cleanup order, this is registered first so it will execute last after engine disposal.
                self.addAsyncCleanup(self._drop_test_schema, pg_url, self.test_schema)
                schema_created = True
                await conn.commit()
        except Exception as exc:
            setup_exc = exc
            err_name = exc.__class__.__name__
            if schema_created:
                raise RuntimeError(
                    f"PostgreSQL test schema initialization failed after schema creation ({err_name}). "
                    "Schema cleanup has been registered."
                ) from None
            raise unittest.SkipTest(
                f"Configured PostgreSQL test database is not reachable or failed schema initialization ({err_name}). "
                "Transaction interleaving mechanics and READ COMMITTED concurrency guarantees "
                "are explicitly documented in class docstring."
            ) from None
        finally:
            if bootstrap_engine is not None:
                try:
                    await bootstrap_engine.dispose()
                except Exception as exc:
                    err_name = exc.__class__.__name__
                    if setup_exc is None:
                        if schema_created:
                            raise RuntimeError(
                                f"Failed to dispose bootstrap PostgreSQL engine after schema creation ({err_name}). "
                                "Schema cleanup has been registered."
                            ) from None
                        raise RuntimeError(
                            f"Failed to dispose bootstrap PostgreSQL engine ({err_name})."
                        ) from None

        # Cleanups execute in LIFO order:
        # 1. Row cleanup runs first (Session and pg_engine active)
        # 2. Engine disposal runs second (closing all connection pool connections)
        # 3. Schema drop runs third (registered above immediately after CREATE SCHEMA, dropping schema CASCADE)

        self.pg_engine = create_async_engine(
            pg_url,
            pool_size=5,
            connect_args={"timeout": 5, "server_settings": {"search_path": f'"{self.test_schema}",public'}},
            execution_options={"schema_translate_map": {None: self.test_schema}},
        )
        self.Session = async_sessionmaker(self.pg_engine, expire_on_commit=False)
        self.addAsyncCleanup(self.pg_engine.dispose)

        self._created_user_ids = []
        self._created_media_ids = []
        self.addAsyncCleanup(self._cleanup_created_records)

        # Create schema tables strictly within the isolated schema
        async with self.pg_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # Uniquely allocate test records without fixed IDs and without pre-deleting existing records
        unique_token = uuid.uuid4().hex[:12]
        from models.users import User
        from models.base import MediaType

        async with self.Session() as db:
            user = User(
                email=f"pg_test_{unique_token}@test.example.com",
                username=f"pg_test_{unique_token}",
                api_key=f"pg_key_{unique_token}",
            )
            media_1 = Media(media_type=MediaType.episode, title=f"PG Test Ep 1 {unique_token}")
            media_2 = Media(media_type=MediaType.episode, title=f"PG Test Ep 2 {unique_token}")
            db.add_all([user, media_1, media_2])
            # Flush immediately to populate primary keys prior to commit
            await db.flush()
            # Register IDs immediately so cleanup is guaranteed even if commit or subsequent setup fails
            self._created_user_ids.append(user.id)
            self._created_media_ids.extend([media_1.id, media_2.id])
            await db.commit()

            self.test_user_id = user.id
            self.test_media_id_1 = media_1.id
            self.test_media_id_2 = media_2.id

    async def _drop_test_schema(self, pg_url: str, schema_name: str):
        cleanup_engine = None
        try:
            cleanup_engine = create_async_engine(pg_url, pool_size=1, connect_args={"timeout": 5})
            async with cleanup_engine.connect() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
                await conn.commit()
        except Exception as exc:
            err_name = exc.__class__.__name__
            raise RuntimeError(
                f"Failed to drop isolated PostgreSQL test schema '{schema_name}' ({err_name}). "
                "The isolated schema and its data may have leaked and require manual cleanup."
            ) from None
        finally:
            if cleanup_engine is not None:
                try:
                    await cleanup_engine.dispose()
                except Exception:
                    pass

    async def _cleanup_created_records(self):
        # Cleanup is strictly scoped exclusively to records created by this test run
        if not hasattr(self, "Session") or not getattr(self, "pg_engine", None):
            return
        user_ids = getattr(self, "_created_user_ids", None)
        media_ids = getattr(self, "_created_media_ids", None)
        if not user_ids and not media_ids:
            return

        from models.users import User

        try:
            async with self.Session() as db:
                # Delete progress and watches strictly scoped to test user AND test media
                # Never delete progress or watches by media_id alone to avoid affecting other users
                if user_ids and media_ids:
                    await db.execute(
                        delete(PlaybackProgress).where(
                            PlaybackProgress.user_id.in_(user_ids),
                            PlaybackProgress.media_id.in_(media_ids),
                        )
                    )
                    await db.execute(
                        delete(WatchEvent).where(
                            WatchEvent.user_id.in_(user_ids),
                            WatchEvent.media_id.in_(media_ids),
                        )
                    )
                elif user_ids:
                    await db.execute(
                        delete(PlaybackProgress).where(PlaybackProgress.user_id.in_(user_ids))
                    )
                    await db.execute(
                        delete(WatchEvent).where(WatchEvent.user_id.in_(user_ids))
                    )

                if user_ids:
                    await db.execute(delete(User).where(User.id.in_(user_ids)))
                if media_ids:
                    await db.execute(delete(Media).where(Media.id.in_(media_ids)))
                await db.commit()
        except Exception as exc:
            err_name = exc.__class__.__name__
            raise RuntimeError(
                f"Failed to cleanup test-created records (users={user_ids}, media={media_ids}) ({err_name}). "
                "Test records may leak if not cleaned up by schema drop."
            ) from None

    async def test_postgres_concurrent_update_with_distinct_connections_retaining_timestamp(self):
        stale_time = DONE - timedelta(hours=1)
        async with self.Session() as db:
            db.add(PlaybackProgress(
                user_id=self.test_user_id,
                media_id=self.test_media_id_1,
                progress_percent=0.5,
                progress_seconds=60,
                updated_at=stale_time,
            ))
            db.add(PlaybackProgress(
                user_id=self.test_user_id,
                media_id=self.test_media_id_2,
                progress_percent=0.5,
                progress_seconds=60,
                updated_at=stale_time,
            ))
            db.add(WatchEvent(
                user_id=self.test_user_id,
                media_id=self.test_media_id_1,
                watched_at=DONE,
                completed=True,
                play_count=1,
                progress_percent=1.0,
            ))
            db.add(WatchEvent(
                user_id=self.test_user_id,
                media_id=self.test_media_id_2,
                watched_at=DONE,
                completed=True,
                play_count=1,
                progress_percent=1.0,
            ))
            await db.commit()

        # Connection 1 (db_a) begins transaction and observes obsolete rows
        async with self.Session() as db_a:
            orig_execute = db_a.execute
            interleaved = False

            async def hooked_execute(stmt, *args, **kwargs):
                nonlocal interleaved
                if hasattr(stmt, "is_delete") and stmt.is_delete and not interleaved:
                    interleaved = True
                    # Connection 2 (db_b) is a distinct physical PostgreSQL connection
                    async with self.Session() as db_b:
                        await db_b.execute(
                            update(PlaybackProgress)
                            .where(
                                PlaybackProgress.user_id == self.test_user_id,
                                PlaybackProgress.media_id == self.test_media_id_1,
                            )
                            .values(
                                progress_percent=0.25,
                                progress_seconds=300,
                                updated_at=stale_time,  # retained timestamp!
                            )
                        )
                        await db_b.commit()
                return await orig_execute(stmt, *args, **kwargs)

            db_a.execute = hooked_execute
            deleted = await _prune_obsolete_progress(db_a, self.test_user_id)

        self.assertTrue(interleaved)
        # Media 1 was modified concurrently on connection 2 and must be preserved.
        # Media 2 was untouched and must be pruned.
        self.assertEqual(deleted, 1)

        async with self.Session() as db:
            res = await db.execute(
                select(PlaybackProgress.media_id).where(PlaybackProgress.user_id == self.test_user_id)
            )
            remaining = [r[0] for r in res.all()]
            self.assertEqual(remaining, [self.test_media_id_1])

            p1 = (await db.execute(
                select(PlaybackProgress).where(
                    PlaybackProgress.user_id == self.test_user_id,
                    PlaybackProgress.media_id == self.test_media_id_1,
                )
            )).scalar_one()
            self.assertEqual(p1.progress_percent, 0.25)
            self.assertEqual(p1.progress_seconds, 300)
            self.assertEqual(p1.updated_at, stale_time)


class PostgresFixtureIsolationUnitTests(unittest.IsolatedAsyncioTestCase):
    """Unit tests verifying fixture isolation, cleanup scoping, no-config skip, and redacted error messages."""

    async def asyncSetUp(self):
        import models  # noqa: F401
        self.engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.Session = async_sessionmaker(self.engine, expire_on_commit=False)
        self.addAsyncCleanup(self.engine.dispose)

    async def test_no_config_skips_cleanly_with_redacted_message(self):
        orig_pg_url = os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)
        orig_test_url = os.environ.pop("TEST_DATABASE_URL", None)
        try:
            case = PostgresDistinctConnectionInterleavingTests()
            with self.assertRaises(unittest.SkipTest) as cm:
                await case.asyncSetUp()
            msg = str(cm.exception)
            self.assertIn("POSTGRES_TEST_DATABASE_URL", msg)
            self.assertIn("Transaction interleaving mechanics", msg)
            # Ensure no credentials or URLs are leaked
            self.assertNotIn("password", msg.lower())
            self.assertNotIn("localhost", msg)
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            if orig_test_url is not None:
                os.environ["TEST_DATABASE_URL"] = orig_test_url

    async def test_generic_test_database_url_is_ignored_and_skips(self):
        orig_pg_url = os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)
        orig_test_url = os.environ.get("TEST_DATABASE_URL")
        os.environ["TEST_DATABASE_URL"] = "postgresql://user:secret@localhost:5432/generic_db"
        try:
            case = PostgresDistinctConnectionInterleavingTests()
            with self.assertRaises(unittest.SkipTest) as cm:
                await case.asyncSetUp()
            msg = str(cm.exception)
            self.assertIn("POSTGRES_TEST_DATABASE_URL", msg)
            self.assertNotIn("generic_db", msg)
            self.assertNotIn("secret", msg)
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            if orig_test_url is not None:
                os.environ["TEST_DATABASE_URL"] = orig_test_url
            else:
                os.environ.pop("TEST_DATABASE_URL", None)

    async def test_invalid_scheme_skips_with_redacted_message(self):
        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "mysql://super_secret_user:super_secret_password@localhost/db"
        try:
            case = PostgresDistinctConnectionInterleavingTests()
            with self.assertRaises(unittest.SkipTest) as cm:
                await case.asyncSetUp()
            msg = str(cm.exception)
            self.assertIn("postgresql scheme", msg)
            self.assertNotIn("super_secret_password", msg)
            self.assertNotIn("super_secret_user", msg)
            self.assertNotIn("mysql://", msg)
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_unreachable_host_skips_with_redacted_message(self):
        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "postgresql://secret_user:secret_pw@127.0.0.1:59999/testdb"
        try:
            case = PostgresDistinctConnectionInterleavingTests()
            with self.assertRaises(unittest.SkipTest) as cm:
                await case.asyncSetUp()
            msg = str(cm.exception)
            self.assertIn("failed schema initialization", msg)
            self.assertNotIn("secret_pw", msg)
            self.assertNotIn("secret_user", msg)
            self.assertNotIn("59999", msg)
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_malformed_postgres_url_skips_without_exposing_credentials(self):
        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "postgresql://secret_user:super_secret_pw@127.0.0.1:invalid_port/db"
        try:
            case = PostgresDistinctConnectionInterleavingTests()
            with self.assertRaises(unittest.SkipTest) as cm:
                await case.asyncSetUp()
            msg = str(cm.exception)
            self.assertIn("failed schema initialization", msg)
            self.assertNotIn("super_secret_pw", msg)
            self.assertNotIn("secret_user", msg)
            self.assertNotIn("invalid_port", msg)
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_cleanup_scoped_strictly_to_test_owned_records(self):
        from models.users import User

        test_user_id = 1001
        other_user_id = 1002
        test_media_id = 2001
        other_media_id = 2002

        async with self.Session() as db:
            db.add_all([
                User(id=test_user_id, email="u1@test.com", username="u1", api_key="k1"),
                User(id=other_user_id, email="u2@test.com", username="u2", api_key="k2"),
                Media(id=test_media_id, media_type=MediaType.episode, title="Test Ep"),
                Media(id=other_media_id, media_type=MediaType.episode, title="Other Ep"),
            ])
            db.add_all([
                PlaybackProgress(user_id=test_user_id, media_id=test_media_id, progress_percent=0.5, progress_seconds=50, updated_at=DONE),
                PlaybackProgress(user_id=other_user_id, media_id=test_media_id, progress_percent=0.8, progress_seconds=80, updated_at=DONE),
                PlaybackProgress(user_id=other_user_id, media_id=other_media_id, progress_percent=0.3, progress_seconds=30, updated_at=DONE),
                WatchEvent(user_id=test_user_id, media_id=test_media_id, watched_at=DONE, completed=True, play_count=1, progress_percent=1.0),
                WatchEvent(user_id=other_user_id, media_id=test_media_id, watched_at=DONE, completed=True, play_count=1, progress_percent=1.0),
            ])
            await db.commit()

        # Build a dummy instance with PostgresDistinctConnectionInterleavingTests's cleanup logic
        case = PostgresDistinctConnectionInterleavingTests()
        case.Session = self.Session
        case.pg_engine = self.engine
        case._created_user_ids = [test_user_id]
        case._created_media_ids = [test_media_id]

        await case._cleanup_created_records()

        async with self.Session() as db:
            # Test user and test media must be deleted
            u1 = (await db.execute(select(User).where(User.id == test_user_id))).scalar_one_or_none()
            self.assertIsNone(u1)
            m1 = (await db.execute(select(Media).where(Media.id == test_media_id))).scalar_one_or_none()
            self.assertIsNone(m1)

            # Other user and other media must remain
            u2 = (await db.execute(select(User).where(User.id == other_user_id))).scalar_one_or_none()
            self.assertIsNotNone(u2)
            m2 = (await db.execute(select(Media).where(Media.id == other_media_id))).scalar_one_or_none()
            self.assertIsNotNone(m2)

            # Other user's watch and progress must remain untouched (both on test_media and other_media)
            other_watches = (await db.execute(select(WatchEvent).where(WatchEvent.user_id == other_user_id))).scalars().all()
            self.assertEqual(len(other_watches), 1)

            other_prog = (await db.execute(select(PlaybackProgress).where(PlaybackProgress.user_id == other_user_id))).scalars().all()
            self.assertEqual(len(other_prog), 2)

    async def test_setup_failure_triggers_registered_cleanups_through_fixture_lifecycle(self):
        from unittest.mock import patch, AsyncMock
        from models.users import User

        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "postgresql://secret_user:secret_pw@127.0.0.1:5432/testdb"

        cleanups_invoked = []

        class MockBootstrapEngine:
            def connect(self):
                class MockConnContext:
                    async def __aenter__(self):
                        class MockConn:
                            async def execute(self, stmt):
                                pass
                            async def commit(self):
                                pass
                        return MockConn()
                    async def __aexit__(self, *args):
                        pass
                return MockConnContext()

            async def dispose(self):
                cleanups_invoked.append("bootstrap_dispose")

        mock_drop_schema = AsyncMock()

        async def tracked_drop(url, schema):
            cleanups_invoked.append(f"drop_schema:{schema}")
            await mock_drop_schema(url, schema)

        test_engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        def mock_engine_factory(url, *args, **kwargs):
            if "pool_size" in kwargs and kwargs["pool_size"] == 1:
                return MockBootstrapEngine()
            return test_engine

        case = PostgresDistinctConnectionInterleavingTests("test_postgres_concurrent_update_with_distinct_connections_retaining_timestamp")
        case._drop_test_schema = tracked_drop

        records_cleaned = False
        orig_cleanup = case._cleanup_created_records

        async def tracked_cleanup():
            nonlocal records_cleaned
            await orig_cleanup()
            async with case.Session() as db:
                users = (await db.execute(select(User).where(User.id.in_(case._created_user_ids)))).scalars().all()
                medias = (await db.execute(select(Media).where(Media.id.in_(case._created_media_ids)))).scalars().all()
                if len(users) == 0 and len(medias) == 0:
                    records_cleaned = True

        case._cleanup_created_records = tracked_cleanup

        # Inject failure during asyncSetUp right during commit after user and media records are flushed
        orig_sessionmaker = async_sessionmaker
        commit_calls = 0
        def failing_sessionmaker(engine, **kwargs):
            session_factory = orig_sessionmaker(engine, **kwargs)
            def wrapped_session():
                session = session_factory()
                orig_commit = session.commit
                async def failing_commit():
                    nonlocal commit_calls
                    commit_calls += 1
                    if commit_calls == 1:
                        raise RuntimeError("Injected database failure during asyncSetUp commit")
                    return await orig_commit()
                session.commit = failing_commit
                return session
            return wrapped_session

        current_module = sys.modules[__name__]
        try:
            result = unittest.TestResult()
            with patch.object(current_module, "create_async_engine", side_effect=mock_engine_factory), \
                 patch.object(current_module, "async_sessionmaker", side_effect=failing_sessionmaker):
                await asyncio.to_thread(case.run, result)

            self.assertEqual(len(result.errors), 1, "Setup failure must be recorded by unittest runner")
            err_msg = result.errors[0][1]
            self.assertIn("Injected database failure during asyncSetUp commit", err_msg)
            self.assertNotIn("secret_pw", err_msg)

            # Ensure cleanups were executed by unittest runner's real fixture lifecycle:
            schema_drops = [c for c in cleanups_invoked if c.startswith("drop_schema:test_iso_")]
            self.assertEqual(len(schema_drops), 1, "Registered schema drop cleanup must be called on setup failure")
            self.assertTrue(records_cleaned, "Flushed test records must be cleaned up before engine disposal")
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_setup_bootstrap_commit_failure_after_schema_creation_triggers_cleanup(self):
        from unittest.mock import patch, AsyncMock

        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "postgresql://secret_user:secret_pw@127.0.0.1:5432/testdb"

        cleanups_invoked = []

        class FailingCommitBootstrapEngine:
            def connect(self):
                class MockConnContext:
                    async def __aenter__(self):
                        class MockConn:
                            async def execute(self, stmt):
                                pass
                            async def commit(self):
                                raise RuntimeError("Injected bootstrap connection drop during commit")
                        return MockConn()
                    async def __aexit__(self, *args):
                        pass
                return MockConnContext()

            async def dispose(self):
                cleanups_invoked.append("bootstrap_dispose")

        mock_drop_schema = AsyncMock()

        async def tracked_drop(url, schema):
            cleanups_invoked.append(f"drop_schema:{schema}")
            await mock_drop_schema(url, schema)

        def mock_engine_factory(url, *args, **kwargs):
            if "pool_size" in kwargs and kwargs["pool_size"] == 1:
                return FailingCommitBootstrapEngine()
            raise AssertionError("Secondary engine should not be created if bootstrap setup fails")

        case = PostgresDistinctConnectionInterleavingTests("test_postgres_concurrent_update_with_distinct_connections_retaining_timestamp")
        case._drop_test_schema = tracked_drop

        current_module = sys.modules[__name__]
        try:
            result = unittest.TestResult()
            with patch.object(current_module, "create_async_engine", side_effect=mock_engine_factory):
                await asyncio.to_thread(case.run, result)

            self.assertEqual(len(result.errors), 1, "Bootstrap commit failure must be recorded by unittest runner")
            err_msg = result.errors[0][1]
            self.assertIn("PostgreSQL test schema initialization failed after schema creation (RuntimeError)", err_msg)
            self.assertIn("Schema cleanup has been registered", err_msg)
            self.assertNotIn("secret_pw", err_msg)

            schema_drops = [c for c in cleanups_invoked if c.startswith("drop_schema:test_iso_")]
            self.assertEqual(len(schema_drops), 1, "Schema drop cleanup must be invoked when commit fails after schema creation")
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_setup_bootstrap_dispose_failure_after_schema_creation_triggers_cleanup(self):
        from unittest.mock import patch, AsyncMock

        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "postgresql://secret_user:secret_pw@127.0.0.1:5432/testdb"

        cleanups_invoked = []

        class FailingDisposeBootstrapEngine:
            def connect(self):
                class MockConnContext:
                    async def __aenter__(self):
                        class MockConn:
                            async def execute(self, stmt):
                                pass
                            async def commit(self):
                                pass
                        return MockConn()
                    async def __aexit__(self, *args):
                        pass
                return MockConnContext()

            async def dispose(self):
                cleanups_invoked.append("bootstrap_dispose_attempted")
                raise RuntimeError("Injected bootstrap engine socket closure failure")

        mock_drop_schema = AsyncMock()

        async def tracked_drop(url, schema):
            cleanups_invoked.append(f"drop_schema:{schema}")
            await mock_drop_schema(url, schema)

        def mock_engine_factory(url, *args, **kwargs):
            if "pool_size" in kwargs and kwargs["pool_size"] == 1:
                return FailingDisposeBootstrapEngine()
            raise AssertionError("Secondary engine should not be created if bootstrap dispose fails")

        case = PostgresDistinctConnectionInterleavingTests("test_postgres_concurrent_update_with_distinct_connections_retaining_timestamp")
        case._drop_test_schema = tracked_drop

        current_module = sys.modules[__name__]
        try:
            result = unittest.TestResult()
            with patch.object(current_module, "create_async_engine", side_effect=mock_engine_factory):
                await asyncio.to_thread(case.run, result)

            self.assertEqual(len(result.errors), 1, "Bootstrap dispose failure must be recorded by unittest runner")
            err_msg = result.errors[0][1]
            self.assertIn("Failed to dispose bootstrap PostgreSQL engine after schema creation (RuntimeError)", err_msg)
            self.assertIn("Schema cleanup has been registered", err_msg)
            self.assertNotIn("secret_pw", err_msg)

            schema_drops = [c for c in cleanups_invoked if c.startswith("drop_schema:test_iso_")]
            self.assertEqual(len(schema_drops), 1, "Schema drop cleanup must be invoked when bootstrap dispose fails after schema creation")
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_teardown_row_cleanup_failure_propagates_actionable_error_and_preserves_schema_drop(self):
        from unittest.mock import patch, AsyncMock

        orig_pg_url = os.environ.get("POSTGRES_TEST_DATABASE_URL")
        os.environ["POSTGRES_TEST_DATABASE_URL"] = "postgresql://secret_user:secret_password@127.0.0.1:5432/testdb"

        cleanups_invoked = []

        class MockBootstrapEngine:
            def connect(self):
                class MockConnContext:
                    async def __aenter__(self):
                        class MockConn:
                            async def execute(self, stmt):
                                pass
                            async def commit(self):
                                pass
                        return MockConn()
                    async def __aexit__(self, *args):
                        pass
                return MockConnContext()

            async def dispose(self):
                cleanups_invoked.append("bootstrap_dispose")

        mock_drop_schema = AsyncMock()

        async def tracked_drop(url, schema):
            cleanups_invoked.append(f"drop_schema:{schema}")
            await mock_drop_schema(url, schema)

        test_engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        def mock_engine_factory(url, *args, **kwargs):
            if "pool_size" in kwargs and kwargs["pool_size"] == 1:
                return MockBootstrapEngine()
            return test_engine

        case = PostgresDistinctConnectionInterleavingTests("test_postgres_concurrent_update_with_distinct_connections_retaining_timestamp")
        case._drop_test_schema = tracked_drop

        # Replace test method with a no-op that arms Session to fail during cleanup
        async def run_test_and_arm_failing_cleanup():
            orig_sessionmaker = case.Session
            def failing_session_factory(*args, **kwargs):
                sess = orig_sessionmaker(*args, **kwargs)
                async def failing_execute(*a, **kw):
                    raise RuntimeError("Database connection lost during row cleanup")
                sess.execute = failing_execute
                return sess
            case.Session = failing_session_factory

        setattr(case, "test_postgres_concurrent_update_with_distinct_connections_retaining_timestamp", run_test_and_arm_failing_cleanup)

        current_module = sys.modules[__name__]
        try:
            result = unittest.TestResult()
            with patch.object(current_module, "create_async_engine", side_effect=mock_engine_factory):
                await asyncio.to_thread(case.run, result)

            # 1. Row cleanup failure must be recorded by unittest runner's real fixture lifecycle
            self.assertEqual(len(result.errors), 1, "Cleanup failure must be recorded by unittest runner")
            err_msg = result.errors[0][1]
            self.assertIn("Failed to cleanup test-created records", err_msg)
            self.assertIn("RuntimeError", err_msg)
            self.assertNotIn("secret_password", err_msg)

            # 2. Schema drop cleanup must still run in real runner (failure-safe cleanup)
            schema_drops = [c for c in cleanups_invoked if c.startswith("drop_schema:test_iso_")]
            self.assertEqual(len(schema_drops), 1, "Schema drop cleanup must run despite row cleanup failure")
        finally:
            if orig_pg_url is not None:
                os.environ["POSTGRES_TEST_DATABASE_URL"] = orig_pg_url
            else:
                os.environ.pop("POSTGRES_TEST_DATABASE_URL", None)

    async def test_teardown_schema_drop_failure_propagates_actionable_error(self):
        case = PostgresDistinctConnectionInterleavingTests()
        schema_name = "test_iso_leak_check"
        pg_url = "postgresql+asyncpg://super_user:super_secret@127.0.0.1:59999/testdb"

        with self.assertRaises(RuntimeError) as cm:
            await case._drop_test_schema(pg_url, schema_name)

        msg = str(cm.exception)
        self.assertIn(f"Failed to drop isolated PostgreSQL test schema '{schema_name}'", msg)
        self.assertIn("require manual cleanup", msg)
        self.assertNotIn("super_secret", msg)
        self.assertNotIn("super_user", msg)
        self.assertNotIn("59999", msg)

