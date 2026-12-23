"""Prize-pool distribution.

Tables are keyed by the number of entrants. Sit-and-go sizes use the standard
online splits; larger fields pay roughly the top 15%.
"""

from __future__ import annotations

import math

# entrants (inclusive upper bound) -> percentage per place
_PAYOUT_BANDS: list[tuple[int, list[float]]] = [
    (4, [100]),
    (6, [65, 35]),
    (10, [50, 30, 20]),
    (18, [40, 30, 20, 10]),
    (27, [38, 25, 16, 12, 9]),
]


def payout_percentages(entrants: int) -> list[float]:
    """Percent of the prize pool for each paid place, first place first."""
    if entrants < 2:
        raise ValueError("A tournament needs at least 2 entrants")
    for upper, percentages in _PAYOUT_BANDS:
        if entrants <= upper:
            return list(percentages)
    # Larger fields: pay ~15% of the field with geometrically decaying prizes.
    places = max(6, math.ceil(entrants * 0.15))
    ratio = 0.5 ** (1 / max(1.0, places / 4))  # prize halves every quarter of the paid places
    weights = [ratio**i for i in range(places)]
    total = sum(weights)
    return [w / total * 100 for w in weights]


def compute_payouts(prize_pool: int, entrants: int, percentages: list[float] | None = None) -> list[int]:
    """Whole-chip prizes per place, first place first. Always sums to the pool;
    rounding remainders go to first place."""
    if prize_pool < 0:
        raise ValueError("Prize pool cannot be negative")
    shares = percentages if percentages is not None else payout_percentages(entrants)
    if not shares or abs(sum(shares) - 100) > 0.01:
        raise ValueError("Payout percentages must sum to 100")
    prizes = [int(prize_pool * share / 100) for share in shares]
    prizes[0] += prize_pool - sum(prizes)
    return prizes


def split_tied_prizes(prizes: list[int], first_place: int, count: int) -> list[int]:
    """Prizes for ``count`` players tied across places ``first_place`` ..
    ``first_place + count - 1`` (1-based). The combined prize money is split
    evenly; odd chips go to the earlier entries of the returned list."""
    pool = sum(prizes[p - 1] for p in range(first_place, first_place + count) if p - 1 < len(prizes))
    base, extra = divmod(pool, count)
    return [base + (1 if i < extra else 0) for i in range(count)]
