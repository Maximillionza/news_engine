# webapp/tier1_odds.py
"""
Display-only odds beside the Tier 1 calls (owner approved 2026-12-15). The same Kalshi ladder the market-implied
rule reads (webapp/tier1_market.py) is split three ways around the forecast, one published step wide:
  p_higher  = P(print > forecast)
  p_in_line = P(print = forecast at its published precision)
  p_lower   = P(print < forecast)
with the same liquidity rules and the same linear reading between liquid strikes as the news score's Kalshi read
(data_layer/kalshi_feed.KalshiRead). The Fed Funds ladder moves in 25 bp steps, so it is read at exact strikes
only. When the liquid strikes reach only one side of the in-line step, only that side is kept ('one_sided'): the
other two outcomes cannot be split and are never extrapolated.

Odds are never a call. They live in their own append-only rows of tier1_predictions (source TIER1_ODDS_SOURCE,
instrument "*", neutral / Guessing), so the call rows are written exactly as without them. No direction is derived
from them, and they feed neither Combined, the conflict flag nor the news score; the Stats tab grades them on their
own line. A new row is stored when the forecast or the status changes or any probability moves 5 points or more from
the last stored row. The last readable odds stand until the release, always shown with their forecast and read time.

Covered: every market-implied title, CPI m/m and Core CPI m/m (the Cleveland rule stays their graded call), and
Unemployment Rate (odds only). CPI y/y, Core CPI y/y and Core PCE ladders are untested and show no odds.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass
from typing import Optional

from config.settings import LOCAL_TZ
from data_layer.kalshi_feed import KalshiLadder, _survival_at
from data_layer.tier1_events import TIER1_ODDS_FULL, TIER1_ODDS_ONE_SIDED
from scoring.backtest_store import (
    KALSHI_READ_MIN_CHANGE, Tier1OddsRow, get_latest_tier1_odds, record_tier1_odds,
)
from webapp.stats_rules import parse_number
from webapp.tier1_market import MARKET_SERIES, survival_points, units_mismatch
from webapp.tier1_odds_view import odds_forecast_in_value_text


@dataclass(frozen=True)
class OddsSeries:
    series_ticker: str
    ticketing: str           # kalshi_feed.get_ladder: reference_month | meeting_month | release_date
    strike_divisor: float    # strike / divisor = the forecast's unit
    outcome_step: float      # smallest step the figure can move by, in the forecast's unit
    discrete: bool = False   # read at exact strikes only, never between them


# Tickers, wording and ticketing of the three extra series live-verified 2026-12-15.
ODDS_SERIES: dict[str, OddsSeries] = {
    **{title: OddsSeries(s.series_ticker, s.ticketing, s.strike_divisor, s.outcome_step, s.discrete)
       for title, s in MARKET_SERIES.items()},
    "CPI m/m": OddsSeries("KXCPI", "reference_month", 1.0, 0.1),
    "Core CPI m/m": OddsSeries("KXCPICORE", "reference_month", 1.0, 0.1),
    "Unemployment Rate": OddsSeries("KXU3", "reference_month", 1.0, 0.1),
}

_EPS = 1e-9


@dataclass(frozen=True)
class LadderOdds:
    event_ticker: str
    p_higher: Optional[float]
    p_in_line: Optional[float]
    p_lower: Optional[float]
    status: str              # 'full' | 'one_sided'


def ladder_odds(title: str, ladder: KalshiLadder, forecast_text: Optional[str]) -> Optional[LadderOdds]:
    """The split around the forecast, or None: no readable forecast, a units mismatch, or neither side is priced."""
    series = ODDS_SERIES[title]
    forecast = parse_number(forecast_text)
    if forecast is None or units_mismatch(ladder, series.strike_divisor, forecast, forecast_text) is not None:
        return None
    # In unrounded terms the print equals the forecast from half a step below it to half a step above it, and the
    # strikes sit on the same half-step grid (tier1_market rule 2), so "above X" and "at least X" read alike.
    half_step = series.outcome_step / 2.0
    points = [(x, p, 0.0) for x, p in survival_points(ladder, series.strike_divisor, half_step)]

    def above(x: float) -> Optional[float]:
        if series.discrete:
            return next((p for strike, p, _ in points if abs(strike - x) < _EPS), None)
        return _survival_at(points, x)

    p_higher, at_or_above = above(forecast + half_step), above(forecast - half_step)
    p_lower = None if at_or_above is None else 1.0 - at_or_above
    if p_higher is None and p_lower is None:
        return None
    if p_higher is None or p_lower is None:
        return LadderOdds(ladder.event_ticker, p_higher, None, p_lower, TIER1_ODDS_ONE_SIDED)
    return LadderOdds(ladder.event_ticker, p_higher, max(0.0, 1.0 - p_higher - p_lower), p_lower, TIER1_ODDS_FULL)


def odds_value_text(odds: LadderOdds, forecast_text: str, read_at_utc: dt.datetime) -> str:
    """The stored value: the market, the forecast the odds are measured against, the split, and when (SAST)."""
    if odds.status == TIER1_ODDS_FULL:
        split = f"higher {odds.p_higher:.0%}, in line {odds.p_in_line:.0%}, lower {odds.p_lower:.0%}"
    elif odds.p_higher is not None:
        split = f"higher {odds.p_higher:.0%}, in line or lower {1 - odds.p_higher:.0%}, cannot be split"
    else:
        split = f"lower {odds.p_lower:.0%}, in line or higher {1 - odds.p_lower:.0%}, cannot be split"
    return (f"Kalshi {odds.event_ticker} odds vs forecast {forecast_text}: {split} "
            f"(read {read_at_utc.astimezone(LOCAL_TZ):%Y-%m-%d %H:%M} SAST)")


def odds_key_in_value_text(text: str) -> Optional[tuple[float, str]]:
    """(unused number, forecast text): the shape _forecast_refresh_due reads to spot a revised forecast."""
    forecast = odds_forecast_in_value_text(text)
    return None if forecast is None else (0.0, forecast)


def _unchanged(latest: Tier1OddsRow, odds: LadderOdds, forecast_text: str) -> bool:
    if latest.p_status != odds.status or odds_forecast_in_value_text(latest.value) != forecast_text:
        return False
    pairs = [(latest.p_higher, odds.p_higher), (latest.p_in_line, odds.p_in_line), (latest.p_lower, odds.p_lower)]
    if any((old is None) != (new is None) for old, new in pairs):
        return False         # one-sided, but the priced side changed
    return all(abs(new - old) < KALSHI_READ_MIN_CHANGE - _EPS for old, new in pairs if new is not None)


def record_odds(bt_conn: Optional[sqlite3.Connection], event_title: str, release_utc: dt.datetime, odds: LadderOdds,
                forecast_text: str, now_utc: dt.datetime, dry_run: bool = False) -> str:
    """
    Append the odds row unless it says the same as the last stored one; returns "written" or "unchanged".
    ValueError at or after the release (the store refuses it). With dry_run nothing is read or written
    (bt_conn may be None) and the row is reported as written.
    """
    if dry_run:
        return "written"
    latest = get_latest_tier1_odds(bt_conn, event_title, release_utc)
    if latest is not None and _unchanged(latest, odds, forecast_text):
        return "unchanged"
    record_tier1_odds(bt_conn, event_title, release_utc, odds_value_text(odds, forecast_text, now_utc),
                      odds.p_higher, odds.p_in_line, odds.p_lower, odds.status, logged_at_utc=now_utc)
    return "written"
