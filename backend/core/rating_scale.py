"""Whole-number ratings for services that only accept integers.

Scrob stores a rating as a float on a 0-10 scale, so half points (7.5) are
kept as they are. Trakt, Simkl and WeTrakr only accept whole numbers from 1 to
10, so every push to them goes through ``to_whole_rating`` and all three round
the same way.
"""

import math


def to_whole_rating(rating: float) -> int:
    """Round half up (6.5 -> 7, 7.5 -> 8) and clamp to 1..10.

    Python's round() sends halves to the nearest even number, so 6.5 became 6
    but 7.5 became 8 - two half-point ratings would round in opposite
    directions.
    """
    return max(1, min(10, math.floor(rating + 0.5)))
