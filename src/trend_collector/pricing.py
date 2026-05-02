"""Price bucket + perception labelling per HANDOFF §5.

Bucket layout:
    FREE  : $0 (F2P, no price_overview or is_free=true)
    0~2$  : 0.01 .. 2.99
    3~4$  : 3.00 .. 4.99
    5~8$  : 5.00 .. 8.99
    9~12$ : 9.00 .. 12.99
    13$+  : 13.00 ..

`price_perception` returns the user-facing label (Korean meeting deck).
"""

from __future__ import annotations


def price_bucket(price_usd: float | None) -> str:
    """Map a USD price to one of the 6 bucket labels."""
    if price_usd is None or price_usd <= 0:
        return "FREE"
    if price_usd < 3:
        return "0~2$"
    if price_usd < 5:
        return "3~4$"
    if price_usd < 9:
        return "5~8$"
    if price_usd < 13:
        return "9~12$"
    return "13$+"


def price_perception(price_usd: float | None) -> str:
    """Return the perceived price label (HANDOFF §5)."""
    bucket = price_bucket(price_usd)
    return _PERCEPTION[bucket]


_PERCEPTION: dict[str, str] = {
    "FREE": "공짜",
    "0~2$": "사실상 공짜",
    "3~4$": "$3~5",
    "5~8$": "$5",
    "9~12$": "$9≈$5 / $12≈$10",
    "13$+": "$13≈$15",
}
