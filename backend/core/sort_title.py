"""A-Z sort key for titles: lowercase, accent-free, without a leading article
or punctuation ("The Continental" sorts under C, "Dexter: New Blood" before
"Dexter's Laboratory")."""

import re
import unicodedata

import sqlalchemy as sa
from sqlalchemy.engine import Connection

# Leading articles per language of the title. An entry ending in "'" is an
# elision ("L'Odyssee") and is stripped without a following space.
ARTICLES: dict[str, tuple[str, ...]] = {
    "en": ("the", "a", "an"),
    "de": ("der", "die", "das", "den", "dem", "des", "ein", "eine", "einen", "einem", "einer", "eines"),
    "fr": ("le", "la", "les", "l'", "un", "une", "des"),
    "es": ("el", "la", "los", "las", "un", "una", "unos", "unas"),
    "it": ("il", "lo", "la", "i", "gli", "le", "l'", "un", "uno", "una", "un'"),
    "nl": ("de", "het", "een", "'t"),
    "pt": ("o", "a", "os", "as", "um", "uma", "uns", "umas"),
}

MAX_KEY = 500  # width of the sort_title columns
_WS = re.compile(r"\s+")


def _normalize(text: str) -> str:
    # Typographic apostrophe -> ASCII, collapse whitespace.
    return _WS.sub(" ", text.replace("’", "'")).strip()


def _strip_article(text: str, lang: str) -> str:
    for article in ARTICLES.get(lang, ()):
        n = len(article)
        if text[:n].casefold() != article:
            continue
        if article.endswith("'"):
            if len(text) > n:
                return text[n:].lstrip()
        elif len(text) > n and text[n] == " ":
            return text[n + 1:].lstrip()
    return text


def _drop_punctuation(text: str) -> str:
    # Drop punctuation (P*) and symbols (S*) anywhere in the title. Only these
    # two Unicode categories: spacing marks such as Devanagari vowel signs are
    # not alphanumeric either but belong to the word. Spaces stay word breaks.
    kept = "".join(c for c in text if unicodedata.category(c)[0] not in "PS")
    return _WS.sub(" ", kept).strip()


def _fold(text: str) -> str:
    # NFKD, then drop every mark with a non-zero combining class: diacritics go
    # in every script like Latin accents (Japanese dakuten, Devanagari nukta,
    # Thai tone marks, Arabic vowel marks; Hangul syllables split into jamo).
    # Vowel signs with combining class 0 stay.
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def sort_title(
    title: str | None,
    language: str | None = None,
    base_title: str | None = None,
) -> str | None:
    """Return the A-Z sort key of ``title``, or None for an empty title.

    ``language`` is the language of the title (BCP 47, e.g. "de" or "pt-BR");
    None means English. ``base_title`` is the English title of the same row: a
    translation that only repeats it is still English, so "Die Hard" keeps its
    "Die" in a German library.
    """
    if not title:
        return None
    norm = _normalize(title)
    if not norm:
        return None

    lang = (language or "en").split("-")[0].lower()
    if base_title is not None and norm.casefold() == _normalize(base_title).casefold():
        lang = "en"

    # Strip the article before dropping punctuation (nl "'t", fr "l'").
    key = _drop_punctuation(_fold(_strip_article(norm, lang)))
    if not key:
        # Never return an empty key: a title that is only an article keeps it,
        # a title of punctuation only keeps its punctuation.
        key = _drop_punctuation(_fold(norm)) or _fold(norm)
    # Folding can lengthen text (Hangul -> jamo, "ß" -> "ss").
    return key[:MAX_KEY]


def title_order(table, translation=None):
    """SQL A-Z key of a row: translated key, own key, then lower(title).

    Never order on the bare nullable column: NULL sorts last in PostgreSQL but
    first in SQLite, so a row the write paths missed would jump to one end.
    ``translation`` is a translation table outer-joined on the row and the
    user's language; a missing or title-less translation falls back to English.
    """
    keys = [table.sort_title, sa.func.lower(table.title)]
    if translation is not None:
        keys.insert(0, translation.sort_title)
    return sa.func.coalesce(*keys)


BATCH = 1000


def _fill(conn: Connection, select_stmt, table, compute) -> None:
    """Fill ``sort_title`` of ``table`` in id-ordered batches of ``BATCH`` rows.

    Keyset paging (id > last) keeps each batch cheap on large tables and never
    holds more than one batch in memory. Rows whose stored key already matches
    are skipped, so a later re-run only rewrites keys that really changed.
    """
    last_id = 0
    while True:
        rows = conn.execute(
            select_stmt.where(table.c.id > last_id).order_by(table.c.id).limit(BATCH)
        ).all()
        if not rows:
            return
        updates = [
            {"b_id": r.id, "sort_title": key}
            for r in rows
            if (key := compute(r)) != r.sort_title
        ]
        if updates:
            conn.execute(
                sa.update(table).where(table.c.id == sa.bindparam("b_id")),
                updates,
            )
        last_id = rows[-1].id


def refill_sort_titles(conn: Connection) -> None:
    """(Re)compute every stored sort key from the titles.

    Synchronous because Alembic runs migrations on a sync connection. Uses
    lightweight table stubs rather than the ORM models so a later migration can
    call it again (when the rules change) after the models have moved on.
    """
    def tbl(name: str, *cols: str):
        return sa.table(name, *[sa.column(c) for c in cols])

    media = tbl("media", "id", "title", "sort_title")
    shows = tbl("shows", "id", "title", "sort_title")
    for t in (media, shows):
        _fill(conn, sa.select(t.c.id, t.c.title, t.c.sort_title), t,
              lambda r: sort_title(r.title))

    media_tr = tbl("media_translations", "id", "media_id", "language", "title", "sort_title")
    show_tr = tbl("show_translations", "id", "show_id", "language", "title", "sort_title")
    for tr, fk, base in ((media_tr, "media_id", media), (show_tr, "show_id", shows)):
        stmt = sa.select(
            tr.c.id, tr.c.language, tr.c.title, tr.c.sort_title, base.c.title.label("base_title"),
        ).select_from(tr.join(base, base.c.id == tr.c[fk]))
        _fill(conn, stmt, tr,
              lambda r: sort_title(r.title, r.language, r.base_title))
