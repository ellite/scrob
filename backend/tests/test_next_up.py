import json
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers.history import _refresh_next_episode_air_dates, _attach_show_last_watched, _compute_next_episode, _filter_completed_next_up, _group_last_watched, _has_aired, _has_confirmed_air_date, _next_up_needs_live_fetch, _progress_percentages, _remaining_episode_stats, _stream_next_up_refresh, _next_episode_candidates_stmt, _last_watched_per_show_stmt, _next_up_gap_show_ids, _snapshot_says_unaired, _show_in_next_up, _next_up_label, _season_episode_count, _next_up_label_for, _clear_label_for_custom_order
from core.rewatch import capped_season_episode_counts


class ComputeNextEpisodeTests(unittest.TestCase):
    """Regression tests for #64: Kodi has no library sync, so the next episode's
    Media row often doesn't exist locally yet. _compute_next_episode is the pure
    logic get_next_up uses to figure out what that next episode is from the
    show's TMDB season metadata, so it can be created/enriched on demand."""

    def test_next_episode_within_same_season(self):
        seasons = [{"season_number": 1, "episode_count": 12}, {"season_number": 2, "episode_count": 10}]
        self.assertEqual(_compute_next_episode(seasons, 1, 11), (1, 12))

    def test_rolls_over_into_next_season(self):
        seasons = [{"season_number": 1, "episode_count": 12}, {"season_number": 2, "episode_count": 10}]
        self.assertEqual(_compute_next_episode(seasons, 1, 12), (2, 1))

    def test_skips_empty_seasons_when_rolling_over(self):
        # A season with 0 known episodes (e.g. announced but not yet aired) must
        # not be returned as "next" — the real next episode is one season further.
        seasons = [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 0},
            {"season_number": 3, "episode_count": 8},
        ]
        self.assertEqual(_compute_next_episode(seasons, 1, 12), (3, 1))

    def test_returns_none_at_series_end(self):
        seasons = [{"season_number": 1, "episode_count": 12}]
        self.assertIsNone(_compute_next_episode(seasons, 1, 12))

    def test_specials_season_zero_is_never_returned_and_never_used_as_current(self):
        seasons = [{"season_number": 0, "episode_count": 5}, {"season_number": 1, "episode_count": 12}]
        self.assertEqual(_compute_next_episode(seasons, 0, 3), (1, 1))


class LastWatchedPerShowStmtTests(unittest.TestCase):
    """Next Up's position per show is picked in SQL; by_recent only changes the
    ordering DISTINCT ON uses to pick the row."""

    @staticmethod
    def order_by(by_recent):
        from sqlalchemy.dialects import postgresql

        sql = str(_last_watched_per_show_stmt([], by_recent).compile(dialect=postgresql.dialect()))
        return " ".join(sql.split("ORDER BY", 1)[1].split())

    def test_default_is_the_furthest_watched_episode(self):
        self.assertEqual(
            self.order_by(False),
            "media.show_id, media.season_number DESC, media.episode_number DESC",
        )

    def test_by_recent_orders_by_latest_watch_first_and_then_by_furthest(self):
        # NULL watched_at sorts last, so an untimestamped row never beats a dated
        # one, and a show with no dates falls back to its furthest episode.
        self.assertEqual(
            self.order_by(True),
            "media.show_id, media.season_number = %(season_number_1)s, "
            "watch_events.watched_at DESC NULLS LAST, "
            "media.season_number DESC, media.episode_number DESC",
        )

    def test_both_modes_keep_one_row_per_show_and_skip_unknown_positions(self):
        from sqlalchemy.dialects import postgresql

        for by_recent in (False, True):
            sql = str(_last_watched_per_show_stmt([], by_recent).compile(dialect=postgresql.dialect()))
            self.assertIn("DISTINCT ON (media.show_id)", sql)
            self.assertIn("media.season_number IS NOT NULL", sql)
            self.assertIn("media.episode_number IS NOT NULL", sql)


class NextEpisodeCandidatesStmtTests(unittest.TestCase):
    """The next-episode lookup is one statement of a fixed shape, however many shows
    the user watches (it used to grow an OR branch and four bind parameters per show)."""

    @staticmethod
    def compiled(show_count):
        from sqlalchemy.dialects import postgresql

        stmt = _next_episode_candidates_stmt({i: (1, i) for i in range(1, show_count + 1)})
        compiled = stmt.compile(dialect=postgresql.dialect())
        return str(compiled), compiled.params

    def test_the_sql_and_the_parameter_count_do_not_depend_on_the_number_of_shows(self):
        small_sql, small_params = self.compiled(3)
        large_sql, large_params = self.compiled(300)
        self.assertEqual(small_sql, large_sql)
        self.assertEqual(len(small_params), len(large_params))

    def test_positions_travel_as_arrays_and_one_row_per_show_comes_back(self):
        sql, params = self.compiled(3)
        self.assertIn("unnest(", sql.lower())
        self.assertIn("DISTINCT ON (media.show_id)", sql)
        self.assertEqual(params["pos_show"], [1, 2, 3])
        self.assertEqual(params["pos_season"], [1, 1, 1])
        self.assertEqual(params["pos_episode"], [1, 2, 3])

    def test_the_next_episode_is_strictly_after_the_last_watched_one(self):
        sql, _ = self.compiled(1)
        self.assertIn("(media.season_number, media.episode_number) > (pos.season, pos.episode)", sql)


class FilterCompletedNextUpTests(unittest.TestCase):
    def test_completed_episode_is_hidden_from_next_up(self):
        candidate = SimpleNamespace(id=12)
        next_per_show = {3: candidate}

        self.assertEqual(_filter_completed_next_up(next_per_show, {12}), {})

    def test_unwatched_episode_remains_in_next_up(self):
        candidate = SimpleNamespace(id=12)
        next_per_show = {3: candidate}

        self.assertEqual(_filter_completed_next_up(next_per_show, set()), next_per_show)


class NextUpGapShowIdsTests(unittest.TestCase):
    """#564: the first locally stored episode after the last watched one can be
    well past the real next episode when only part of a season is collected."""

    SEASONS = [{"season_number": 1, "episode_count": 10}, {"season_number": 2, "episode_count": 10}]

    def _media(self, season, episode, seasons=SEASONS):
        show = SimpleNamespace(tmdb_data={"seasons": seasons})
        return SimpleNamespace(season_number=season, episode_number=episode, show=show)

    def test_stored_row_past_the_real_next_episode_is_a_gap(self):
        # Finished S01 (10 episodes); S02E01-E03 not collected, S02E04 is.
        gaps = _next_up_gap_show_ids({7: self._media(2, 4)}, {7: (1, 10)}, set())
        self.assertEqual(gaps, {7})

    def test_skipped_episode_within_a_season_is_a_gap(self):
        gaps = _next_up_gap_show_ids({7: self._media(1, 8)}, {7: (1, 5)}, set())
        self.assertEqual(gaps, {7})

    def test_the_real_next_episode_is_not_a_gap(self):
        self.assertEqual(_next_up_gap_show_ids({7: self._media(2, 1)}, {7: (1, 10)}, set()), set())
        self.assertEqual(_next_up_gap_show_ids({7: self._media(1, 6)}, {7: (1, 5)}, set()), set())

    def test_stale_episode_count_does_not_flag_an_earlier_row(self):
        # Metadata says S01 has 10 episodes but the user already has S01E11.
        self.assertEqual(_next_up_gap_show_ids({7: self._media(1, 11)}, {7: (1, 10)}, set()), set())

    def test_dropped_shows_and_shows_without_metadata_are_skipped(self):
        self.assertEqual(_next_up_gap_show_ids({7: self._media(2, 4)}, {7: (1, 10)}, {7}), set())
        self.assertEqual(_next_up_gap_show_ids({7: self._media(2, 4, seasons=[])}, {7: (1, 10)}, set()), set())

    def test_end_of_known_seasons_is_not_a_gap(self):
        self.assertEqual(_next_up_gap_show_ids({7: self._media(3, 1)}, {7: (2, 10)}, set()), set())


class GroupLastWatchedTests(unittest.TestCase):
    """Regression tests for #108: rows with a NULL watched_at (e.g. imported
    history with no date) must not blow up the datetime comparison that finds
    each show's most recent watch."""

    def test_null_watched_at_row_processed_first_does_not_crash(self):
        rows = [
            (1, 1, 5, None),
            (1, 1, 4, datetime(2026, 1, 1, tzinfo=timezone.utc)),
        ]
        last_per_show, last_watched_at = _group_last_watched(rows)
        self.assertEqual(last_per_show[1], (1, 5))
        self.assertEqual(last_watched_at[1], datetime(2026, 1, 1, tzinfo=timezone.utc))

    def test_show_with_only_null_watched_at_rows_has_no_entry(self):
        rows = [(1, 1, 2, None), (1, 1, 1, None)]
        last_per_show, last_watched_at = _group_last_watched(rows)
        self.assertEqual(last_per_show[1], (1, 2))
        self.assertNotIn(1, last_watched_at)

    def test_keeps_most_recent_watched_at_across_rows(self):
        older = datetime(2025, 1, 1, tzinfo=timezone.utc)
        newer = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [(1, 1, 2, older), (1, 1, 1, newer)]
        last_per_show, last_watched_at = _group_last_watched(rows)
        self.assertEqual(last_watched_at[1], newer)

    def test_null_season_row_is_skipped_not_used_as_last_watched(self):
        # Regression for #132: a faulty history entry with a NULL season (e.g.
        # a pre-fix Season-0 scrobble) must not become a show's "furthest
        # watched" position — get_next_up would later pass that None straight
        # into an int comparison and crash the whole endpoint.
        rows = [
            (1, None, 3, datetime(2026, 1, 2, tzinfo=timezone.utc)),
            (1, 1, 5, datetime(2026, 1, 1, tzinfo=timezone.utc)),
        ]
        last_per_show, last_watched_at = _group_last_watched(rows)
        self.assertEqual(last_per_show[1], (1, 5))

    def test_show_with_only_null_season_rows_has_no_entry(self):
        rows = [(1, None, 1, None), (1, None, 2, None)]
        last_per_show, last_watched_at = _group_last_watched(rows)
        self.assertNotIn(1, last_per_show)

    def test_by_recent_picks_most_recently_watched_episode_not_furthest(self):
        # Arrange
        older = datetime(2025, 1, 1, tzinfo=timezone.utc)
        newer = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [(1, 8, 14, older), (1, 1, 3, newer)]

        # Act
        last_per_show, last_watched_at = _group_last_watched(rows, by_recent=True)

        # Assert
        self.assertEqual(last_per_show[1], (1, 3))
        self.assertEqual(last_watched_at[1], newer)

    def test_by_recent_tie_keeps_furthest_episode(self):
        # Arrange
        same = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [(1, 1, 5, same), (1, 1, 4, same)]

        # Act
        last_per_show, _ = _group_last_watched(rows, by_recent=True)

        # Assert
        self.assertEqual(last_per_show[1], (1, 5))

    def test_by_recent_timestamped_row_beats_null_row_seen_first(self):
        # Arrange
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [(1, 8, 14, None), (1, 1, 3, stamp)]

        # Act
        last_per_show, _ = _group_last_watched(rows, by_recent=True)

        # Assert
        self.assertEqual(last_per_show[1], (1, 3))

    def test_by_recent_with_only_null_watched_at_falls_back_to_furthest(self):
        # Arrange
        rows = [(1, 1, 2, None), (1, 1, 1, None)]

        # Act
        last_per_show, _ = _group_last_watched(rows, by_recent=True)

        # Assert
        self.assertEqual(last_per_show[1], (1, 2))

    def test_by_recent_tracks_each_show_independently(self):
        # Arrange
        older = datetime(2025, 1, 1, tzinfo=timezone.utc)
        newer = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [(1, 2, 2, older), (1, 1, 1, newer), (2, 3, 3, newer), (2, 1, 1, older)]

        # Act
        last_per_show, _ = _group_last_watched(rows, by_recent=True)

        # Assert
        self.assertEqual(last_per_show, {1: (1, 1), 2: (3, 3)})


class AttachShowLastWatchedTests(unittest.TestCase):
    """#521: enrich_with_state stamps episodes with their own (null, for an
    unwatched next-up episode) last_watched_at, so this must run after it."""

    def test_sets_show_level_timestamp_over_enriched_null(self):
        items = [{"show_id": 1, "last_watched_at": None}]
        _attach_show_last_watched(items, {1: datetime(2026, 10, 1, 12, 0, 0)})
        self.assertEqual(items[0]["last_watched_at"], "2026-10-01T12:00:00")

    def test_show_without_timestamp_gets_none(self):
        items = [{"show_id": 2}]
        _attach_show_last_watched(items, {1: datetime(2026, 10, 1)})
        self.assertIsNone(items[0]["last_watched_at"])


class HasAiredTests(unittest.TestCase):
    """Regression tests for #104: Next Up must not suggest an episode before
    its air date."""

    def test_past_release_date_has_aired(self):
        self.assertTrue(_has_aired("2020-01-01", date(2026, 1, 1)))

    def test_todays_release_date_has_aired(self):
        self.assertTrue(_has_aired("2026-01-01", date(2026, 1, 1)))

    def test_future_release_date_has_not_aired(self):
        self.assertFalse(_has_aired("2026-06-01", date(2026, 1, 1)))

    def test_unknown_release_date_is_treated_as_aired(self):
        # We can't confirm it hasn't aired, so don't hide a show over missing
        # metadata — that would silently empty out someone's Next Up row.
        self.assertTrue(_has_aired(None, date(2026, 1, 1)))
        self.assertTrue(_has_aired("", date(2026, 1, 1)))


class HasConfirmedAirDateTests(unittest.TestCase):
    """Regression tests for #111: Next Up must not suggest an episode with no
    announced air date at all - unlike _has_aired's callers, there's nothing
    else confirming the episode is real yet, so "unknown" must not be treated
    as "safe to suggest"."""

    def test_past_release_date_has_aired(self):
        self.assertTrue(_has_confirmed_air_date("2020-01-01", date(2026, 1, 1)))

    def test_todays_release_date_has_aired(self):
        self.assertTrue(_has_confirmed_air_date("2026-01-01", date(2026, 1, 1)))

    def test_future_release_date_has_not_aired(self):
        self.assertFalse(_has_confirmed_air_date("2026-06-01", date(2026, 1, 1)))

    def test_unknown_release_date_is_not_treated_as_aired(self):
        # The exact bug: an unannounced renewal placeholder (e.g. SNL UK
        # S2E1 in issue #111) must not be suggested just because its air
        # date is missing rather than in the future.
        self.assertFalse(_has_confirmed_air_date(None, date(2026, 1, 1)))
        self.assertFalse(_has_confirmed_air_date("", date(2026, 1, 1)))


class SnapshotSaysUnairedTests(unittest.TestCase):
    """#599: a stored episode row can carry a stale placeholder date that has
    already passed while TMDB has since moved the episode out (Ahsoka S02E01 now
    20 Jan 2027). The show's next_episode_to_air snapshot is the free authority."""

    TODAY = date(2026, 12, 9)

    def _show(self, next_ep, source=None):
        data = {"next_episode_to_air": next_ep}
        if source:
            data["source"] = source
        return SimpleNamespace(tmdb_data=data)

    def test_candidate_equal_to_future_next_episode_is_unaired(self):
        show = self._show({"season_number": 2, "episode_number": 1, "air_date": "2027-01-20"})
        self.assertTrue(_snapshot_says_unaired(show, 2, 1, self.TODAY))

    def test_candidate_after_future_next_episode_is_unaired(self):
        show = self._show({"season_number": 2, "episode_number": 1, "air_date": "2027-01-20"})
        self.assertTrue(_snapshot_says_unaired(show, 2, 3, self.TODAY))
        self.assertTrue(_snapshot_says_unaired(show, 3, 1, self.TODAY))

    def test_candidate_before_next_episode_is_not_unaired(self):
        show = self._show({"season_number": 2, "episode_number": 5, "air_date": "2027-01-20"})
        self.assertFalse(_snapshot_says_unaired(show, 2, 4, self.TODAY))
        self.assertFalse(_snapshot_says_unaired(show, 1, 10, self.TODAY))

    def test_next_episode_already_aired_does_not_hide_anything(self):
        show = self._show({"season_number": 2, "episode_number": 1, "air_date": "2026-12-09"})
        self.assertFalse(_snapshot_says_unaired(show, 2, 1, self.TODAY))

    def test_no_snapshot_or_no_next_episode_is_not_unaired(self):
        self.assertFalse(_snapshot_says_unaired(None, 2, 1, self.TODAY))
        self.assertFalse(_snapshot_says_unaired(SimpleNamespace(tmdb_data=None), 2, 1, self.TODAY))
        self.assertFalse(_snapshot_says_unaired(self._show(None), 2, 1, self.TODAY))
        self.assertFalse(_snapshot_says_unaired(self._show({"air_date": "2027-01-20"}), 2, 1, self.TODAY))

    def test_tvdb_sourced_snapshot_is_ignored(self):
        # TVDB-shaped numbering must not be compared against TMDB positions.
        show = self._show({"season_number": 1, "episode_number": 1, "air_date": "2027-01-20"}, source="tvdb")
        self.assertFalse(_snapshot_says_unaired(show, 2, 1, self.TODAY))


class ShowInNextUpTests(unittest.TestCase):
    """#633: the Next Up page requests include_hidden=true, which used to
    short-circuit the air-date checks (operator precedence), so future-dated
    and undated episodes leaked onto the page but not the home widget."""

    TODAY = date(2026, 12, 9)

    def _m(self, show_id=1, release_date="2026-12-01", next_ep=None):
        return SimpleNamespace(
            show_id=show_id, release_date=release_date, season_number=2, episode_number=1,
            show=SimpleNamespace(tmdb_data={"next_episode_to_air": next_ep}),
        )

    def test_aired_episode_is_shown_with_and_without_include_hidden(self):
        for include_hidden in (False, True):
            self.assertTrue(_show_in_next_up(self._m(), include_hidden, set(), set(), self.TODAY))

    def test_future_and_undated_episodes_are_excluded_even_with_include_hidden(self):
        for include_hidden in (False, True):
            self.assertFalse(_show_in_next_up(self._m(release_date="2027-01-20"), include_hidden, set(), set(), self.TODAY))
            self.assertFalse(_show_in_next_up(self._m(release_date=None), include_hidden, set(), set(), self.TODAY))

    def test_stale_date_with_future_snapshot_is_excluded_even_with_include_hidden(self):
        m = self._m(next_ep={"season_number": 2, "episode_number": 1, "air_date": "2027-01-20"})
        for include_hidden in (False, True):
            self.assertFalse(_show_in_next_up(m, include_hidden, set(), set(), self.TODAY))

    def test_hidden_and_dropped_shows_only_appear_with_include_hidden(self):
        m = self._m(show_id=7)
        self.assertFalse(_show_in_next_up(m, False, {7}, set(), self.TODAY))
        self.assertFalse(_show_in_next_up(m, False, set(), {7}, self.TODAY))
        self.assertTrue(_show_in_next_up(m, True, {7}, set(), self.TODAY))
        self.assertTrue(_show_in_next_up(m, True, set(), {7}, self.TODAY))


if __name__ == "__main__":
    unittest.main()


class RemainingEpisodeStatsTests(unittest.TestCase):
    """Feature #170: episodes-left / remaining-runtime estimate on Next Up."""

    def test_basic_remaining_count_and_runtime(self):
        stats = _remaining_episode_stats(
            {1: 12, 2: 10}, {1: 12, 2: 4}, avg_runtime=30.0
        )
        self.assertEqual(stats["episodes_left"], 6)
        self.assertEqual(stats["remaining_runtime"], 180)

    def test_specials_are_excluded(self):
        stats = _remaining_episode_stats(
            {0: 5, 1: 10}, {0: 5, 1: 3}, avg_runtime=None
        )
        self.assertEqual(stats["episodes_left"], 7)
        self.assertIsNone(stats["remaining_runtime"])

    def test_watched_capped_per_season(self):
        # Provider numbering mismatch: more local watched rows than TMDB says
        # the season has must not push the remainder of other seasons down.
        stats = _remaining_episode_stats(
            {1: 8, 2: 8}, {1: 12, 2: 0}, avg_runtime=45.0
        )
        self.assertEqual(stats["episodes_left"], 8)

    def test_clamped_to_one_when_metadata_is_stale(self):
        # The caller only asks about shows with an aired unwatched episode, so
        # stale TMDB counts saying "all watched" still yield 1, never 0.
        stats = _remaining_episode_stats({1: 10}, {1: 10}, avg_runtime=40.0)
        self.assertEqual(stats["episodes_left"], 1)
        self.assertEqual(stats["remaining_runtime"], 40)

    def test_no_aired_episodes_returns_none(self):
        self.assertIsNone(_remaining_episode_stats({}, {}, avg_runtime=30.0))
        self.assertIsNone(_remaining_episode_stats({0: 3}, {}, avg_runtime=30.0))


class ProgressPercentagesTests(unittest.TestCase):
    """#374: per-show watched/collected counts and percentages for the
    Progress dashboard."""

    def test_basic_counts_and_percentages(self):
        stats = _progress_percentages({1: 10, 2: 10}, {1: 10, 2: 5}, {1: 10, 2: 10})
        self.assertEqual(stats["episodes_total"], 20)
        self.assertEqual(stats["episodes_watched"], 15)
        self.assertEqual(stats["episodes_collected"], 20)
        self.assertEqual(stats["watch_pct"], 75)
        self.assertEqual(stats["collection_pct"], 100)

    def test_specials_excluded_from_every_count(self):
        stats = _progress_percentages({0: 4, 1: 8}, {0: 4, 1: 4}, {0: 4, 1: 8})
        self.assertEqual(stats["episodes_total"], 8)
        self.assertEqual(stats["episodes_watched"], 4)
        self.assertEqual(stats["episodes_collected"], 8)

    def test_counts_capped_per_season_so_pct_never_exceeds_100(self):
        # Provider numbering mismatch: 14 local watched rows in a 10-episode
        # season must still read 100%, not 140%.
        stats = _progress_percentages({1: 10}, {1: 14}, {1: 12})
        self.assertEqual(stats["episodes_watched"], 10)
        self.assertEqual(stats["episodes_collected"], 10)
        self.assertEqual(stats["watch_pct"], 100)
        self.assertEqual(stats["collection_pct"], 100)

    def test_no_season_metadata_returns_none(self):
        self.assertIsNone(_progress_percentages({}, {1: 3}, {1: 3}))
        self.assertIsNone(_progress_percentages({0: 5}, {0: 5}, {0: 5}))

    def test_progress_only_in_specials_or_unknown_seasons_counts_as_zero(self):
        # A show can reach the endpoint's "started" gate on a Special or an
        # episode in a season the cached metadata doesn't list; neither counts
        # here, so the row reads 0 - which is why the endpoint then drops it.
        stats = _progress_percentages({1: 8, 2: 8}, {0: 3, 9: 2}, {0: 3, 9: 2})
        self.assertEqual(stats["episodes_total"], 16)
        self.assertEqual(stats["episodes_watched"], 0)
        self.assertEqual(stats["episodes_collected"], 0)

    def test_rounds_to_nearest_whole_percent(self):
        stats = _progress_percentages({1: 3}, {1: 1}, {1: 2})
        self.assertEqual(stats["watch_pct"], 33)
        self.assertEqual(stats["collection_pct"], 67)


class CappedSeasonCountsFromCacheTests(unittest.TestCase):
    """#296: unaired episodes must not be counted on the Next Up card."""

    class _Show:
        def __init__(self, tmdb_data):
            self.tmdb_data = tmdb_data

    def _show(self, last_ep):
        data = {"seasons": [{"season_number": 1, "episode_count": 10},
                            {"season_number": 2, "episode_count": 10}]}
        if last_ep is not None:
            data["last_episode_to_air"] = last_ep
        return self._Show(data)

    def test_current_season_capped_at_last_aired_episode(self):
        # Season 2 is mid-flight: 8 of 10 episodes out.
        counts = capped_season_episode_counts(
            self._show({"season_number": 2, "episode_number": 8})
        )
        self.assertEqual(counts[2], 8)
        # 7 watched of the 8 aired -> exactly 1 left, not 3.
        stats = _remaining_episode_stats(counts, {1: 10, 2: 7}, avg_runtime=51.0)
        self.assertEqual(stats["episodes_left"], 1)

    def test_future_seasons_are_zeroed(self):
        counts = capped_season_episode_counts(
            self._show({"season_number": 1, "episode_number": 4})
        )
        self.assertEqual(counts[1], 4)
        self.assertEqual(counts[2], 0)

    def test_fractional_average_runtime_rounds(self):
        stats = _remaining_episode_stats({1: 4}, {1: 1}, avg_runtime=42.5)
        self.assertEqual(stats["episodes_left"], 3)
        self.assertEqual(stats["remaining_runtime"], 128)

class NeedsLiveFetchTests(unittest.TestCase):
    """Regression tests for #332 (follow-up to #294/#307): the missing-episode
    fallback used to live-fetch every fully-watched show from TMDB on every
    cold load - minutes on a big library. _next_up_needs_live_fetch is the
    gate that decides, from the Show row alone, whether the stored tmdb_data
    snapshot can answer "did a new episode appear?" or TMDB must be asked."""

    TODAY = date(2026, 3, 15)
    NOW = datetime(2026, 3, 15, 12, 0, tzinfo=timezone.utc)

    class _Show:
        def __init__(self, status="Returning Series", tmdb_id=42, tmdb_data=None):
            self.status = status
            self.tmdb_id = tmdb_id
            self.tmdb_data = tmdb_data

    def _needs(self, show):
        return _next_up_needs_live_fetch(show, self.TODAY, self.NOW)

    def _fresh(self):
        return (self.NOW - timedelta(hours=1)).isoformat()

    def _stale(self):
        return (self.NOW - timedelta(days=3)).isoformat()

    # --- the #332 case: finished shows must not cost a TMDB call ---

    def test_finished_show_with_snapshot_is_not_fetched(self):
        show = self._Show(status="Ended", tmdb_data={"seasons": [{"season_number": 1, "episode_count": 10}]})
        self.assertFalse(self._needs(show))

    def test_canceled_show_with_snapshot_is_not_fetched(self):
        show = self._Show(status="Canceled", tmdb_data={"seasons": []})
        self.assertFalse(self._needs(show))

    def test_finished_show_without_seasons_key_is_fetched_once_to_build_snapshot(self):
        # Status set by some path that never stored a snapshot: fetching once
        # writes a "seasons" key (possibly empty), after which this stops.
        show = self._Show(status="Ended", tmdb_data={})
        self.assertTrue(self._needs(show))
        show_no_data = self._Show(status="Ended", tmdb_data=None)
        self.assertTrue(self._needs(show_no_data))

    def test_revived_show_is_fetched_again(self):
        # The Futurama case (#307): the daily sweep flips status away from
        # Ended - the gate must then treat the show as live again. The sweep
        # also rewrites refreshed_at, but a revival mid-window must not wait
        # out the staleness threshold if the snapshot is old.
        show = self._Show(status="Returning Series", tmdb_data={"seasons": [], "refreshed_at": self._stale()})
        self.assertTrue(self._needs(show))

    # --- returning shows: fetch only when something new can exist ---

    def test_future_next_air_date_with_fresh_snapshot_is_not_fetched(self):
        show = self._Show(tmdb_data={
            "seasons": [],
            "next_episode_to_air": {"air_date": "2026-04-01"},
            "refreshed_at": self._fresh(),
        })
        self.assertFalse(self._needs(show))

    def test_next_air_date_today_is_fetched(self):
        show = self._Show(tmdb_data={
            "seasons": [],
            "next_episode_to_air": {"air_date": "2026-03-15"},
            "refreshed_at": self._fresh(),
        })
        self.assertTrue(self._needs(show))

    def test_past_next_air_date_is_fetched(self):
        show = self._Show(tmdb_data={
            "seasons": [],
            "next_episode_to_air": {"air_date": "2026-03-01"},
            "refreshed_at": self._fresh(),
        })
        self.assertTrue(self._needs(show))

    def test_no_scheduled_episode_with_fresh_snapshot_is_not_fetched(self):
        show = self._Show(tmdb_data={"seasons": [], "refreshed_at": self._fresh()})
        self.assertFalse(self._needs(show))

    def test_stale_snapshot_is_fetched_even_with_future_air_date(self):
        # #287's lesson: never trust a snapshot indefinitely. Even a stored
        # future air date might have been moved up since the snapshot was
        # written, so staleness alone forces a re-fetch.
        show = self._Show(tmdb_data={
            "seasons": [],
            "next_episode_to_air": {"air_date": "2026-04-01"},
            "refreshed_at": self._stale(),
        })
        self.assertTrue(self._needs(show))

    def test_snapshot_without_refreshed_at_is_fetched(self):
        # Pre-upgrade rows have no refreshed_at: they keep today's
        # always-fetch behavior until something writes the stamp.
        show = self._Show(tmdb_data={"seasons": []})
        self.assertTrue(self._needs(show))
        self.assertTrue(self._needs(self._Show(tmdb_data=None)))

    def test_malformed_refreshed_at_is_fetched(self):
        show = self._Show(tmdb_data={"seasons": [], "refreshed_at": "not-a-date"})
        self.assertTrue(self._needs(show))

    def test_naive_refreshed_at_is_treated_as_utc_not_crashed_on(self):
        naive_fresh = (self.NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()
        show = self._Show(tmdb_data={"seasons": [], "refreshed_at": naive_fresh})
        self.assertFalse(self._needs(show))

    # --- shows this path must never touch ---

    def test_show_without_tmdb_id_is_never_fetched(self):
        self.assertFalse(self._needs(self._Show(tmdb_id=None, tmdb_data=None)))
        self.assertFalse(self._needs(None))

    def test_tvdb_sourced_snapshot_is_never_fetched(self):
        # A TVDB-sourced snapshot's season layout is TVDB-shaped (#335);
        # fetching would later overwrite it with TMDB-shaped data. Applies no
        # matter how stale it is or what status it carries.
        show = self._Show(tmdb_data={"seasons": [], "source": "tvdb", "refreshed_at": self._stale()})
        self.assertFalse(self._needs(show))


class ApplyShowMetadataSnapshotTests(unittest.TestCase):
    """The Next Up gate above only works if apply_show_metadata actually
    writes the fields it reads - these pin that contract (#332)."""

    class _Show:
        def __init__(self):
            self.title = "Old"
            self.status = None
            self.tmdb_data = None

    def test_snapshot_carries_gating_fields(self):
        from routers.shows import apply_show_metadata

        show = self._Show()
        next_ep = {"air_date": "2026-04-01", "season_number": 2, "episode_number": 1}
        apply_show_metadata(show, {"name": "New", "status": "Returning Series",
                                   "next_episode_to_air": next_ep, "seasons": []})
        self.assertEqual(show.tmdb_data["next_episode_to_air"], next_ep)
        refreshed = datetime.fromisoformat(show.tmdb_data["refreshed_at"])
        self.assertIsNotNone(refreshed.tzinfo)
        self.assertLess((datetime.now(timezone.utc) - refreshed).total_seconds(), 60)

    def test_snapshot_always_has_seasons_key(self):
        # The finals branch of _next_up_needs_live_fetch uses "seasons" being
        # absent as "never snapshotted, fetch once" - so a rebuild for a show
        # TMDB reports no seasons for must still write the key, or that show
        # would be re-fetched on every load forever.
        from routers.shows import apply_show_metadata

        show = self._Show()
        apply_show_metadata(show, {"name": "New", "status": "Ended"})
        self.assertIn("seasons", show.tmdb_data)
        self.assertIn("next_episode_to_air", show.tmdb_data)


class _FakeScalarResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    """Minimal async session stand-in for _stream_next_up_refresh: one execute()
    returning the show rows, plus commit() call counting."""

    def __init__(self, rows):
        self._rows = rows
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *a, **k):
        return _FakeScalarResult(self._rows)

    async def commit(self):
        self.commits += 1


def _show(tmdb_id=1, tmdb_data=None):
    return SimpleNamespace(id=tmdb_id, tmdb_id=tmdb_id, status="Returning Series", tmdb_data=tmdb_data)


async def _collect(user_id, api_key):
    return [json.loads(line) async for line in _stream_next_up_refresh(user_id, api_key)]


class StreamNextUpRefreshTests(unittest.IsolatedAsyncioTestCase):
    """The "Refresh from TMDB" button streams NDJSON progress while re-checking
    TMDB for every show the user watches, then rewrites each stored snapshot."""

    def _patches(self, rows, get_show):
        session = _FakeSession(rows)
        apply_meta = AsyncMock()  # patched as a plain callable below
        apply_calls = []
        return session, apply_calls, (
            patch("routers.history.check_tmdb_key", lambda k: bool(k)),
            patch("routers.history.AsyncSessionLocal", lambda: session),
            patch("routers.history.tmdb.get_show", get_show),
            patch("routers.shows.apply_show_metadata", lambda show, data: apply_calls.append(show.tmdb_id)),
        )

    async def test_no_tmdb_key_emits_single_terminal_line(self):
        session, _, patches = self._patches([], AsyncMock())
        with patches[0], patches[1], patches[2], patches[3]:
            msgs = await _collect(1, None)
        self.assertEqual(msgs, [{"total": 0, "complete": True, "error": "no_tmdb_key"}])

    async def test_no_watched_shows_completes_immediately(self):
        session, _, patches = self._patches([], AsyncMock())
        with patches[0], patches[1], patches[2], patches[3]:
            msgs = await _collect(1, "key")
        self.assertEqual(msgs, [{"total": 0}, {"done": 0, "total": 0, "complete": True}])

    async def test_progress_lines_and_snapshot_writes(self):
        rows = [_show(1, {}), _show(2, {}), _show(3, {})]
        get_show = AsyncMock(side_effect=lambda tmdb_id, **k: {"id": tmdb_id, "name": f"S{tmdb_id}"})
        session, apply_calls, patches = self._patches(rows, get_show)
        with patches[0], patches[1], patches[2], patches[3]:
            msgs = await _collect(1, "key")

        self.assertEqual(msgs[0], {"total": 3})
        self.assertEqual([m["done"] for m in msgs[1:4]], [1, 2, 3])
        self.assertEqual(msgs[-1], {"done": 3, "total": 3, "complete": True})
        self.assertEqual(sorted(apply_calls), [1, 2, 3])
        self.assertGreaterEqual(session.commits, 1)  # final commit

    async def test_tvdb_sourced_show_is_skipped(self):
        rows = [_show(1, {"source": "tvdb"}), _show(2, {})]
        get_show = AsyncMock(side_effect=lambda tmdb_id, **k: {"id": tmdb_id})
        session, apply_calls, patches = self._patches(rows, get_show)
        with patches[0], patches[1], patches[2], patches[3]:
            msgs = await _collect(1, "key")
        self.assertEqual(msgs[0], {"total": 1})
        self.assertEqual(apply_calls, [2])

    async def test_one_show_failing_still_completes_progress(self):
        rows = [_show(1, {}), _show(2, {})]

        async def flaky(tmdb_id, **k):
            if tmdb_id == 1:
                raise RuntimeError("TMDB 500")
            return {"id": tmdb_id}

        session, apply_calls, patches = self._patches(rows, AsyncMock(side_effect=flaky))
        with patches[0], patches[1], patches[2], patches[3]:
            msgs = await _collect(1, "key")
        self.assertEqual(msgs[0], {"total": 2})
        self.assertEqual(msgs[-1], {"done": 2, "total": 2, "complete": True})
        self.assertEqual(apply_calls, [2])  # only the one that succeeded


class FetchMissingEpisodeTranslationsTests(unittest.IsolatedAsyncioTestCase):
    """#450: Next Up cards for episodes with no stored translation must be
    translated from TMDB instead of staying in the first-enriched language."""

    def _ep(self, media_id, tmdb_show_id=10):
        show = SimpleNamespace(tmdb_id=tmdb_show_id, tvdb_id=None, canonical_source="tmdb")
        return SimpleNamespace(id=media_id, show=show, season_number=2, episode_number=3, title="Along Came a Spider")

    async def test_fetches_stores_and_returns_translation(self):
        from routers.history import _fetch_missing_episode_translations
        db = AsyncMock()
        tmdb_ep = {"name": "Die Spinne", "overview": "Ein Text", "still_path": "/s.jpg"}
        with (
            patch("routers.history.check_tmdb_key", return_value=True),
            patch("routers.history.tmdb.get_episode", AsyncMock(return_value=tmdb_ep)) as get_ep,
            patch("routers.history.upsert_media_translation", AsyncMock()) as upsert,
        ):
            out = await _fetch_missing_episode_translations(db, [self._ep(7)], "de", "key")
        get_ep.assert_awaited_once_with(10, 2, 3, api_key="key", language="de")
        upsert.assert_awaited_once()
        self.assertEqual(out[7]["title"], "Die Spinne")

    async def test_tmdb_failure_leaves_episode_untranslated(self):
        from routers.history import _fetch_missing_episode_translations
        with (
            patch("routers.history.check_tmdb_key", return_value=True),
            patch("routers.history.tmdb.get_episode", AsyncMock(side_effect=RuntimeError("boom"))),
            patch("routers.history.upsert_media_translation", AsyncMock()) as upsert,
        ):
            out = await _fetch_missing_episode_translations(AsyncMock(), [self._ep(7)], "de", "key")
        self.assertEqual(out, {})
        upsert.assert_not_awaited()


class RefreshNextEpisodeAirDatesTests(unittest.IsolatedAsyncioTestCase):
    """#365: a next episode stored before TMDB had an air date stays undated,
    so Next Up hides it for good even after it airs and the calendar lists it.
    #424: the reverse - a stored date TMDB later moved into the future."""

    TODAY = date(2026, 9, 22)

    def _episode(self, release_date=None, tvdb_canonical=False):
        show = SimpleNamespace(
            tmdb_id=1, tvdb_id=2, canonical_source="tvdb" if tvdb_canonical else "tmdb", tmdb_data={},
        )
        return SimpleNamespace(
            id=10, show=show, season_number=22, episode_number=1, release_date=release_date,
            tmdb_id=None, title="", overview=None, poster_path=None,
        )

    async def _run(self, episode, tmdb_result):
        db = SimpleNamespace(commit=AsyncMock())
        get_episode_mock = AsyncMock(side_effect=tmdb_result) if isinstance(tmdb_result, Exception) else AsyncMock(return_value=tmdb_result)
        with patch("routers.history.get_user_tmdb_key", AsyncMock(return_value="k" * 32)), \
                patch("routers.history.check_tmdb_key", return_value=True), \
                patch("routers.history.tmdb.get_episode", get_episode_mock) as get_episode:
            await _refresh_next_episode_air_dates(db, 1, [episode], self.TODAY)
        return db, get_episode

    async def test_undated_episode_gets_its_air_date_once_tmdb_has_one(self):
        ep = self._episode()
        db, _ = await self._run(ep, {"id": 99, "air_date": "2026-09-20", "name": "Pilot", "overview": "o"})
        self.assertEqual(ep.release_date, "2026-09-20")
        self.assertEqual(ep.tmdb_id, 99)
        self.assertEqual(ep.title, "Pilot")
        db.commit.assert_awaited_once()

    async def test_still_undated_on_tmdb_stays_hidden_and_writes_nothing(self):
        ep = self._episode()
        db, _ = await self._run(ep, {"id": 99, "air_date": None})
        self.assertIsNone(ep.release_date)
        db.commit.assert_not_awaited()

    async def test_recently_dated_episode_moved_later_on_tmdb_is_updated(self):
        # #424: stored as aired on Sept 20, TMDB now says Oct 16.
        ep = self._episode(release_date="2026-09-20")
        db, _ = await self._run(ep, {"id": 99, "air_date": "2026-10-16"})
        self.assertEqual(ep.release_date, "2026-10-16")
        db.commit.assert_awaited_once()

    async def test_unchanged_date_writes_nothing(self):
        ep = self._episode(release_date="2026-09-20")
        db, _ = await self._run(ep, {"id": 99, "air_date": "2026-09-20"})
        db.commit.assert_not_awaited()

    async def test_long_aired_episode_is_not_fetched(self):
        ep = self._episode(release_date="2026-06-01")
        _, get_episode = await self._run(ep, {"air_date": "2026-10-16"})
        get_episode.assert_not_awaited()
        self.assertEqual(ep.release_date, "2026-06-01")

    async def test_future_dated_episode_is_not_fetched(self):
        ep = self._episode(release_date="2026-11-30")
        _, get_episode = await self._run(ep, {"air_date": "2026-01-01"})
        get_episode.assert_not_awaited()

    async def test_tvdb_canonical_show_is_not_fetched_from_tmdb(self):
        ep = self._episode(tvdb_canonical=True)
        _, get_episode = await self._run(ep, {"air_date": "2026-01-01"})
        get_episode.assert_not_awaited()

    async def test_tmdb_failure_is_not_fatal(self):
        ep = self._episode(release_date="2026-09-20")
        db, _ = await self._run(ep, RuntimeError("boom"))
        self.assertEqual(ep.release_date, "2026-09-20")
        db.commit.assert_not_awaited()


class NextUpLabelTests(unittest.TestCase):
    """Feature #195: coloured status label ("New season" / "Season finale")."""

    def test_first_episode_of_later_season_is_new_season(self):
        self.assertEqual(_next_up_label(2, 1, 10), "new_season")
        self.assertEqual(_next_up_label(5, 1, None), "new_season")

    def test_first_episode_of_first_season_gets_no_label(self):
        self.assertIsNone(_next_up_label(1, 1, 10))

    def test_last_episode_is_season_finale(self):
        self.assertEqual(_next_up_label(1, 10, 10), "season_finale")

    def test_ordinary_episode_has_no_label(self):
        self.assertIsNone(_next_up_label(2, 4, 10))

    def test_unknown_season_count_never_guesses_a_finale(self):
        self.assertIsNone(_next_up_label(1, 10, None))
        self.assertIsNone(_next_up_label(1, 10, 0))

    def test_one_episode_season_is_new_season_not_finale(self):
        self.assertEqual(_next_up_label(3, 1, 1), "new_season")
        self.assertIsNone(_next_up_label(1, 1, 1))

    def test_specials_and_missing_numbers_get_no_label(self):
        self.assertIsNone(_next_up_label(0, 1, 5))
        self.assertIsNone(_next_up_label(0, 5, 5))
        self.assertIsNone(_next_up_label(None, 1, 5))
        self.assertIsNone(_next_up_label(1, None, 5))

    def test_season_episode_count_reads_full_tmdb_count(self):
        show = SimpleNamespace(tmdb_data={"seasons": [
            {"season_number": 1, "episode_count": 8},
            {"season_number": 2, "episode_count": 10},
        ]})
        self.assertEqual(_season_episode_count(show, 2), 10)
        self.assertIsNone(_season_episode_count(show, 3))

    def test_season_episode_count_without_metadata(self):
        self.assertIsNone(_season_episode_count(None, 1))
        self.assertIsNone(_season_episode_count(SimpleNamespace(tmdb_data=None), 1))


def _media(season, episode, tmdb_data, status="Ended"):
    show = SimpleNamespace(tmdb_data=tmdb_data, status=status)
    return SimpleNamespace(season_number=season, episode_number=episode, show=show)


class NextUpLabelForTests(unittest.TestCase):
    """#195: the finale label must not fire for a running season whose TMDB
    episode_count only covers the aired episodes."""

    SEASONS = [{"season_number": 1, "episode_count": 10}]

    def test_running_season_is_not_a_finale_on_the_count_alone(self):
        for data in (
            {"seasons": self.SEASONS},
            {"seasons": self.SEASONS, "source": "tvdb"},
            # An announced later season proves nothing until it starts.
            {"seasons": self.SEASONS + [{"season_number": 2, "air_date": "2999-01-01"}]},
            {"seasons": self.SEASONS + [{"season_number": 2, "air_date": None}]},
        ):
            self.assertIsNone(_next_up_label_for(_media(1, 10, data, status="Returning Series")), data)

    def test_finale_once_a_later_season_has_started(self):
        for data in (
            {"seasons": self.SEASONS + [{"season_number": 2, "air_date": "2020-01-01"}]},
            {"seasons": self.SEASONS + [{"season_number": 2, "air_date": "2020-01-01"}], "source": "tvdb"},
            {"seasons": self.SEASONS, "last_episode_to_air": {"season_number": 2, "episode_number": 1}},
        ):
            self.assertEqual(_next_up_label_for(_media(1, 10, data, status="Returning Series")), "season_finale", data)

    def test_tvdb_snapshot_ignores_leftover_tmdb_airing_data(self):
        data = {"seasons": self.SEASONS, "source": "tvdb", "last_episode_to_air":
                {"season_number": 1, "episode_number": 10, "episode_type": "finale"}}
        self.assertIsNone(_next_up_label_for(_media(1, 10, data, status="Continuing")))

    def test_plain_finale_by_count(self):
        self.assertEqual(_next_up_label_for(_media(1, 10, {"seasons": self.SEASONS})), "season_finale")

    def test_last_aired_episode_not_marked_finale_type_means_no_label(self):
        # Running season: count == last aired episode, but TMDB says "standard".
        data = {"seasons": self.SEASONS,
                "last_episode_to_air": {"season_number": 1, "episode_number": 10, "episode_type": "standard"}}
        self.assertIsNone(_next_up_label_for(_media(1, 10, data)))

    def test_mid_season_type_means_no_label(self):
        data = {"seasons": self.SEASONS,
                "last_episode_to_air": {"season_number": 1, "episode_number": 10, "episode_type": "mid_season"}}
        self.assertIsNone(_next_up_label_for(_media(1, 10, data)))

    def test_finale_type_wins_even_without_count(self):
        data = {"last_episode_to_air": {"season_number": 1, "episode_number": 8, "episode_type": "finale"}}
        self.assertEqual(_next_up_label_for(_media(1, 8, data)), "season_finale")

    def test_next_episode_in_same_season_means_no_label(self):
        data = {"seasons": self.SEASONS,
                "next_episode_to_air": {"season_number": 1, "episode_number": 11}}
        self.assertIsNone(_next_up_label_for(_media(1, 10, data)))

    def test_next_episode_in_later_season_keeps_finale(self):
        data = {"seasons": self.SEASONS,
                "next_episode_to_air": {"season_number": 2, "episode_number": 1}}
        self.assertEqual(_next_up_label_for(_media(1, 10, data)), "season_finale")

    def test_last_episode_without_type_falls_back_to_count(self):
        data = {"seasons": self.SEASONS,
                "last_episode_to_air": {"season_number": 1, "episode_number": 10}}
        self.assertEqual(_next_up_label_for(_media(1, 10, data)), "season_finale")

    def test_new_season_unaffected_by_airing_data(self):
        data = {"seasons": self.SEASONS,
                "last_episode_to_air": {"season_number": 2, "episode_number": 1, "episode_type": "standard"}}
        self.assertEqual(_next_up_label_for(_media(2, 1, data)), "new_season")

    def test_missing_show_or_numbers(self):
        self.assertIsNone(_next_up_label_for(SimpleNamespace(season_number=1, episode_number=1, show=None)))
        self.assertIsNone(_next_up_label_for(_media(None, 3, {})))
        self.assertIsNone(_next_up_label_for(_media(0, 3, {"last_episode_to_air": {
            "season_number": 0, "episode_number": 3, "episode_type": "finale"}})))


class CustomOrderLabelTests(unittest.TestCase):
    def test_custom_order_clears_label(self):
        items = [{"next_up_label": "new_season", "show_episode_order": "tvdb:dvd"}]
        _clear_label_for_custom_order(items)
        self.assertIsNone(items[0]["next_up_label"])

    def test_aired_or_unset_order_keeps_label(self):
        items = [{"next_up_label": "season_finale", "show_episode_order": "tmdb:aired"},
                 {"next_up_label": "new_season", "show_episode_order": None},
                 {"next_up_label": "new_season"}]
        _clear_label_for_custom_order(items)
        self.assertEqual([i["next_up_label"] for i in items], ["season_finale", "new_season", "new_season"])
