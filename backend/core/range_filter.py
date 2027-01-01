"""From/to range filters behind the filter-panel sliders.

One place for the rules every slider shares, so the collection SQL and the
Explore TMDB parameters agree:

- values outside the slider are clamped, a reversed pair (hand-edited URL)
  is swapped;
- an end sitting on its slider limit is open: "1-8" on the 1..10 rating
  slider is "up to 8" (no lower bound), and "1-10" is no filter at all;
- an active range (at least one end set) never matches a row without a
  value: an unknown runtime is not "short", an unrated title not "up to 8".
"""
from sqlalchemy import func

# TMDB rating and My Rating share the 1..10 scale.
RATING_MIN = 1
RATING_MAX = 10
# Runtime has a floor (0 minutes) but no ceiling here: the frontend slider's
# top stop ("240+") means "no limit" and is never sent.
RUNTIME_MIN = 0

Bounds = tuple[float | None, float | None]
NO_RANGE: Bounds = (None, None)


def range_bounds(low, high, minimum=None, maximum=None) -> Bounds:
    """(low, high) with None for an open end; (None, None) filters nothing."""
    def clamp(value):
        if value is None:
            return None
        if minimum is not None:
            value = max(value, minimum)
        if maximum is not None:
            value = min(value, maximum)
        return value

    low, high = clamp(low), clamp(high)
    if low is not None and high is not None and low > high:
        low, high = high, low
    if low is not None and minimum is not None and low <= minimum:
        low = None
    if high is not None and maximum is not None and high >= maximum:
        high = None
    return low, high


def range_clauses(column, bounds: Bounds) -> list:
    """WHERE clauses for an active range, both ends inclusive."""
    low, high = bounds
    if low is None and high is None:
        return []
    clauses = [column.is_not(None)]
    if low is not None:
        clauses.append(column >= low)
    if high is not None:
        clauses.append(column <= high)
    return clauses


def in_range(value, bounds: Bounds) -> bool:
    """The same range as a Python predicate (Explore's local filters)."""
    low, high = bounds
    if low is None and high is None:
        return True
    if value is None:
        return False
    return (low is None or value >= low) and (high is None or value <= high)


def year_range(year_from: int | None, year_to: int | None) -> Bounds:
    """Whole calendar years, both ends included; no fixed limits."""
    return range_bounds(year_from, year_to)


def year_clauses(column, bounds: Bounds) -> list:
    """WHERE clauses on an ISO date string column ("YYYY-MM-DD"). Compares the
    4-digit year prefix, the same expression the /years endpoints list. Rows
    without a date never match: "" would sort below every year."""
    low, high = bounds
    if low is None and high is None:
        return []
    year = func.substr(column, 1, 4)
    clauses = [column.is_not(None), column != ""]
    if low is not None:
        clauses.append(year >= f"{int(low):04d}")
    if high is not None:
        clauses.append(year <= f"{int(high):04d}")
    return clauses


def tmdb_date_bounds(bounds: Bounds) -> tuple[str | None, str | None]:
    """A year range as TMDB discover .gte/.lte dates."""
    low, high = bounds
    return (
        f"{int(low):04d}-01-01" if low is not None else None,
        f"{int(high):04d}-12-31" if high is not None else None,
    )


def rating_range(rating_from: float | None, rating_to: float | None, min_rating: float | None = None) -> Bounds:
    """TMDB rating range. An older link's min_rating=7 reads as 7-10; an
    explicit rating_from wins when both are present."""
    low = rating_from if rating_from is not None else min_rating
    return range_bounds(low, rating_to, RATING_MIN, RATING_MAX)


def runtime_range(runtime_from: int | None, runtime_to: int | None) -> Bounds:
    """Runtime in minutes. Every runtime_to is a real bound."""
    return range_bounds(runtime_from, runtime_to, RUNTIME_MIN, None)


def my_rating_range(my_rating_from: int | None, my_rating_to: int | None) -> Bounds:
    """The user's own rating, compared as the whole-number my_rating value."""
    return range_bounds(my_rating_from, my_rating_to, RATING_MIN, RATING_MAX)
