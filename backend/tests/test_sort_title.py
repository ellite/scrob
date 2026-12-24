"""A-Z sort key without leading articles or punctuation, and its backfill."""
import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import core.sort_title as sort_title_module
from core.sort_title import MAX_KEY, refill_sort_titles, sort_title

# (title, language of the title, English title of the same row, expected key)
CASES = [
    ("The Continental", None, None, "continental"),
    ("A Quiet Place", "en", None, "quiet place"),
    ("An American Tail", None, None, "american tail"),
    ("Die Hard", None, None, "die hard"),  # English "Die" is not an article
    ("Die Hard", "de", "Die Hard", "die hard"),  # untranslated title keeps English rules
    ("die hard", "de", "Die Hard", "die hard"),  # that comparison ignores case
    ("The Dark Knight", "de", "The Dark Knight", "dark knight"),
    ("Der Pate", "de", "The Godfather", "pate"),
    ("Das Boot", "de", "Das Boot", "das boot"),
    ("L'Odyssée de Pi", "fr", "Life of Pi", "odyssee de pi"),
    ("L’Odyssée de Pi", "fr", "Life of Pi", "odyssee de pi"),  # typographic apostrophe
    ("Les Évadés", "fr", "The Shawshank Redemption", "evades"),
    ("El laberinto del fauno", "es-MX", "Pan's Labyrinth", "laberinto del fauno"),
    ("Il buono, il brutto, il cattivo", "it", "The Good, the Bad and the Ugly", "buono il brutto il cattivo"),
    ("Het Diner", "nl", "The Dinner", "diner"),
    ("'t Schaep met de 5 pooten", "nl", "The Sheep with Five Legs", "schaep met de 5 pooten"),
    ("O Auto da Compadecida", "pt-BR", "A Dog's Will", "auto da compadecida"),
    ("Der Pate", "xx", "The Godfather", "der pate"),  # unknown language strips nothing
    ("Theodore Rex", None, None, "theodore rex"),  # a word prefix is not an article
    ("  The   Matrix ", None, None, "matrix"),
    ("Élite", "es", "Elite", "elite"),
    ("千と千尋の神隠し", "ja", "Spirited Away", "千と千尋の神隠し"),
    ("1917", None, None, "1917"),
    # Punctuation and symbols anywhere in the title do not count.
    ("'Salem's Lot", None, None, "salems lot"),
    ("...And Justice for All", None, None, "and justice for all"),
    ("The 'Burbs", None, None, "burbs"),
    ("Dexter: New Blood", None, None, "dexter new blood"),
    ("Dexter's Laboratory", None, None, "dexters laboratory"),
    ("Dexter - New Blood", None, None, "dexter new blood"),  # no double space left behind
    ("Spider-Man: No Way Home", None, None, "spiderman no way home"),
    ("M*A*S*H", None, None, "mash"),
    ("Mr. & Mrs. Smith", None, None, "mr mrs smith"),
    ("9-1-1: Lone Star", None, None, "911 lone star"),
    # Never an empty key.
    ("The", None, None, "the"),
    ("?!", None, None, "?!"),
    (None, None, None, None),
    ("", "de", None, None),
    ("   ", None, None, None),
]


class SortTitleRuleTests(unittest.TestCase):
    def test_cases(self):
        for title, language, base_title, expected in CASES:
            with self.subTest(title=title, language=language):
                self.assertEqual(sort_title(title, language, base_title), expected)

    def test_dexter_titles_sort_like_a_library(self):
        titles = ["Dexter's Laboratory", "Dexter: Resurrection", "dexter", "Dexter: New Blood"]
        self.assertEqual(sorted(titles, key=sort_title), [
            "dexter", "Dexter: New Blood", "Dexter: Resurrection", "Dexter's Laboratory",
        ])

    def test_other_scripts_lose_diacritics_but_keep_vowel_signs(self):
        # Diacritics go in every script, like Latin accents; vowel signs
        # (combining class 0) belong to the word and stay.
        title = "कभी ख़ुशी कभी ग़म"
        key = sort_title(title, "hi")
        self.assertIn("ु", key)  # Devanagari vowel sign u stays
        self.assertNotIn("़", key)  # Devanagari nukta goes
        self.assertEqual(sort_title(title + ": Teil 2", "hi"), key + " teil 2")
        self.assertEqual(sort_title("ガ", "ja"), "カ")  # dakuten goes

    def test_key_fits_the_column(self):
        # Folding can lengthen text (Hangul syllables -> jamo); String(500) must still fit.
        self.assertEqual(len(sort_title("한" * 400)), MAX_KEY)


def _tables(conn):
    conn.exec_driver_sql("CREATE TABLE media (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
    conn.exec_driver_sql("CREATE TABLE shows (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
    conn.exec_driver_sql("CREATE TABLE media_translations (id INTEGER PRIMARY KEY, media_id INTEGER, "
                         "language TEXT, title TEXT)")
    conn.exec_driver_sql("CREATE TABLE show_translations (id INTEGER PRIMARY KEY, show_id INTEGER, "
                         "language TEXT, title TEXT)")
    conn.exec_driver_sql("INSERT INTO media VALUES (1, 'The Godfather'), (2, 'Die Hard'), (3, 'Heat')")
    conn.exec_driver_sql("INSERT INTO shows VALUES (1, 'The Wire')")
    conn.exec_driver_sql("INSERT INTO media_translations (media_id, language, title) VALUES "
                         "(1, 'de', 'Der Pate'), (2, 'de', 'Die Hard'), (1, 'fr', NULL), "
                         "(3, 'fr', 'Le Solitaire')")
    conn.exec_driver_sql("INSERT INTO show_translations (show_id, language, title) VALUES "
                         "(1, 'de', 'Die Drahtzieher')")


def _migration():
    path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "title_sort_key.py"
    spec = importlib.util.spec_from_file_location("title_sort_key", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SortTitleMigrationTests(unittest.TestCase):
    """The migration adds the columns and fills them for rows that already exist."""

    def _upgrade(self, engine):
        migration = _migration()
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()

    def _keys(self, conn, table):
        return conn.exec_driver_sql(f"SELECT id, sort_title FROM {table} ORDER BY id").all()

    def test_upgrade_fills_existing_rows(self):
        engine = sa.create_engine("sqlite://")
        with engine.begin() as conn:
            _tables(conn)
        self._upgrade(engine)
        with engine.connect() as conn:
            self.assertEqual(self._keys(conn, "media"), [(1, "godfather"), (2, "die hard"), (3, "heat")])
            self.assertEqual(self._keys(conn, "shows"), [(1, "wire")])
            # German articles only for real German titles; "Die Hard" repeats the English one.
            self.assertEqual(self._keys(conn, "media_translations"), [(1, "pate"), (2, "die hard"), (3, None), (4, "solitaire")])
            self.assertEqual(self._keys(conn, "show_translations"), [(1, "drahtzieher")])

    def test_upgrade_pages_through_every_batch(self):
        engine = sa.create_engine("sqlite://")
        with engine.begin() as conn:
            _tables(conn)
        with patch.object(sort_title_module, "BATCH", 2):
            self._upgrade(engine)
        with engine.connect() as conn:
            self.assertEqual(self._keys(conn, "media")[-1], (3, "heat"))
            self.assertEqual(self._keys(conn, "media_translations")[-1], (4, "solitaire"))

    def test_downgrade_drops_the_columns(self):
        engine = sa.create_engine("sqlite://")
        with engine.begin() as conn:
            _tables(conn)
        self._upgrade(engine)
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            _migration().downgrade()
        with engine.connect() as conn:
            for table in ("media", "shows", "media_translations", "show_translations"):
                columns = {c["name"] for c in sa.inspect(conn).get_columns(table)}
                self.assertNotIn("sort_title", columns, table)

    def test_refill_rewrites_only_changed_keys(self):
        engine = sa.create_engine("sqlite://")
        with engine.begin() as conn:
            _tables(conn)
        self._upgrade(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE media SET sort_title = 'the godfather' WHERE id = 1")
        updates = []

        def count(conn, cursor, statement, params, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE"):
                updates.append(len(params) if executemany else 1)

        sa.event.listen(engine, "before_cursor_execute", count)
        try:
            with engine.begin() as conn:
                refill_sort_titles(conn)
                refill_sort_titles(conn)
        finally:
            sa.event.remove(engine, "before_cursor_execute", count)
        self.assertEqual(sum(updates), 1)
        with engine.connect() as conn:
            self.assertEqual(self._keys(conn, "media")[0], (1, "godfather"))


if __name__ == "__main__":
    unittest.main()
