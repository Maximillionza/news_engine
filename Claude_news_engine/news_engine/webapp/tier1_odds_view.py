# webapp/tier1_odds_view.py
"""
How a stored odds row reads on the dashboard (display only, see webapp/tier1_odds.py for the rule behind it).
A separate module because webapp.predictions_service needs it, and webapp.tier1_odds -> tier1_market ->
stats_methods -> history -> predictions_service would be an import cycle.
"""
from __future__ import annotations

import re
from typing import Optional

from data_layer.calendar_feed import _parse_numeric
from data_layer.kalshi_feed import SIDE_THRESHOLD
from data_layer.tier1_events import TIER1_ODDS_ONLY_TITLES
from scoring.backtest_store import Tier1OddsRow

# The stored value (tier1_odds.odds_value_text) opens with the market and the forecast the odds are measured against.
_FORECAST_IN_TEXT = re.compile(r"^Kalshi \S+ odds vs forecast (.*): (?:higher|lower) \d", re.DOTALL)


def odds_forecast_in_value_text(text: Optional[str]) -> Optional[str]:
    """The forecast text an odds row was measured against; None for any other text."""
    match = _FORECAST_IN_TEXT.match(text or "")
    return match.group(1) if match else None


def odds_lean(odds: Tier1OddsRow) -> Optional[str]:
    """'higher' | 'in_line' | 'lower' when that outcome is above SIDE_THRESHOLD, else None. A label, never a call."""
    for name, p in (("higher", odds.p_higher), ("in_line", odds.p_in_line), ("lower", odds.p_lower)):
        if p is not None and p > SIDE_THRESHOLD:
            return name
    return None


# How the card words the outcomes: NFP has no in-line band (a print rarely equals the forecast to the thousand, and
# no band is invented), and "hotter" would misread a higher unemployment rate.
_WORDING = {"Non-Farm Employment Change": "above_below", "Unemployment Rate": "above_at_below"}


def odds_payload(row: Optional[Tier1OddsRow], current_forecast: Optional[str] = None) -> Optional[dict]:
    """
    The card's tier1_odds object. `lean` stays None for an odds-only title: it never gets a direction.
    `forecast_changed` is True when the event's forecast was revised after the odds were read.
    """
    if row is None:
        return None
    odds_only = row.event_title in TIER1_ODDS_ONLY_TITLES
    forecast_text = odds_forecast_in_value_text(row.value)
    now_number, read_number = _parse_numeric(current_forecast), _parse_numeric(forecast_text)
    return {
        "forecast_text": forecast_text,
        "forecast_changed": None not in (now_number, read_number) and now_number != read_number,
        "p_higher": row.p_higher, "p_in_line": row.p_in_line, "p_lower": row.p_lower, "status": row.p_status,
        "lean": None if odds_only else odds_lean(row),
        "wording": _WORDING.get(row.event_title, "hot_cool"),
        "odds_only": odds_only,
        "read_at_utc": row.logged_at_utc,
    }
