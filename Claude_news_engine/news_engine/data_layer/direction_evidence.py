"""
Where the engine's own direction rule has no support in the measured price moves: US30 on growth releases.

The engine maps strong growth data to a lower US30 (the inverse rule gold also has). Measured over the 2026
releases (5-minute move, one vote per release minute), US30 moved the way the rule says 19 times in 32 (95%
interval 42-74%), and 6 in 13 when the move was larger than usual. Those counts cover a wider 25-title growth family
(also Durable Goods, Housing Starts and others); for the titles the engine itself maps it was 8 in 13 (36-82%). That
supports neither the rule nor its
opposite, so the owner chose a label, not a flip (2026-12-15). Review when growth releases (same wider
family) with a larger-than-usual US30 move reach about 40.

DISPLAY ONLY. The stored direction, the grading, the 70/30 weights and gold never read this module. The server sends
the label and every screen prints it as sent, so the titles, the symbol and the label live only here.
Zero imports on purpose: web, scripts and tests can all use it.
"""
from __future__ import annotations

from typing import Iterable, Optional

# The growth prints among the titles the engine itself maps: the gdp, retail_sales and ism families of
# config.settings.RELEVANCE_FAMILY_BY_TITLE, Final GDP from TIER1_EVENTS and UoM sentiment from
# EVENT_SURPRISE_DIRECTION. tests/test_direction_evidence.py fails when a newly mapped title is in neither this list
# nor its not-growth list.
GROWTH_TITLES: tuple[str, ...] = (
    "Advance GDP q/q",
    "Prelim GDP q/q",
    "Final GDP q/q",
    "GDP q/q",
    "Retail Sales m/m",
    "Core Retail Sales m/m",
    "ISM Manufacturing PMI",
    "ISM Services PMI",
    "Prelim UoM Consumer Sentiment",
)
# Only US30 was measured; the other indices share its rule but have no evidence either way.
UNPROVEN_SYMBOL = "US30"
DIRECTION_UNPROVEN = "direction unproven"


def direction_note(event_title: str, symbol: Optional[str]) -> Optional[str]:
    """The label to print beside this symbol's direction on this release, or None."""
    return DIRECTION_UNPROVEN if symbol == UNPROVEN_SYMBOL and event_title in GROWTH_TITLES else None


def direction_notes(event_title: str, symbols: Iterable[str]) -> dict[str, str]:
    """{symbol: label} for the symbols that need one; {} when none does."""
    notes = {symbol: direction_note(event_title, symbol) for symbol in symbols}
    return {symbol: note for symbol, note in notes.items() if note is not None}


def direction_note_suffix(event_title: str, symbol: Optional[str]) -> str:
    """The label in brackets, ready to end a printed direction; empty when none is needed."""
    note = direction_note(event_title, symbol)
    return f" ({note})" if note else ""
