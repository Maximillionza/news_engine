# webapp/tier1_market.py
"""
Market-implied Tier 1 calls (B12 T10): for NFP, Retail Sales, PPI, ISM Manufacturing, Advance GDP and the Fed
Funds decision the pre-release call is a fixed rule on Kalshi's public "above strike" ladder, not researched by
hand. The rule, fixed in advance:
  1. Liquid strikes only: open interest >= MIN_OPEN_INTEREST, a quoted ask, ask - bid <= MAX_SPREAD.
  2. Each strike's yes midpoint is P(print above strike); a running minimum makes it non-increasing in the strike.
     Figures are published in fixed steps, so "above X" first pays at X + step: the unrounded threshold is
     X + step/2, and for an "at least X" contract X - step/2 (half-step correction, owner approved 2026-12-15).
     The discrete Fed Funds ladder is read at the strike itself. One method per release: a release that already
     has a Kalshi row written without the correction keeps the old reading until it prints, so its median and
     side never jump only because the method changed (uses_legacy_strikes). Stored rows are never rewritten.
  3. The implied median is where that survival curve crosses 50%: linear between the two strikes around the
     crossing, or the first strike at or below 50% for the discrete Fed Funds ladder (rates move in 25 bp steps,
     so interpolating a priced hike lands between two possible outcomes). No crossing = no call.
  4. The median vs the forecast with the Stats tab's tolerance (one rounding step of the forecast's precision)
     -> hotter / in line / cooler (the band is centred on the forecast, as the corrected median is),
     then per instrument through stats_methods.market_lean (buy -> bullish,
     sell -> bearish, mixed -> neutral).
A forecast far outside the event's listed strikes (a units mismatch) or no readable forecast is also no call.

Everything here is pure except record_market_calls, which appends to tier1_predictions, at most one row per
(title, release, instrument) per distinct (implied median, forecast text) (mirrors webapp/tier1_formula.py): a
revised forecast can flip the side while the median holds, most often on the stepped Fed Funds ladder.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
from dataclasses import dataclass
from typing import Optional

from config.settings import LOCAL_TZ, MIN_KALSHI_OPEN_INTEREST
from data_layer.kalshi_feed import KalshiLadder
from data_layer.tier1_events import TIER1_MARKET_IMPLIED_CONFIDENCE, TIER1_MARKET_IMPLIED_SOURCE
from scoring.backtest_store import (
    get_latest_tier1_prediction_for_occurrence, get_pre_release_tier1_values, record_tier1_prediction,
)
from webapp.stats_methods import market_lean
from webapp.stats_rules import parse_number, side, tolerance
from webapp.tier1_formula import SIDE_LABEL_ALTERNATION, SIDE_LABELS


@dataclass(frozen=True)
class MarketSeries:
    series_ticker: str
    ticketing: str             # kalshi_feed.get_ladder: reference_month | meeting_month | release_date
    strike_divisor: float      # strike / divisor = the forecast's unit (KXPAYROLLS lists jobs, FF prints "50K")
    discrete: bool             # median = first strike at or below 50% instead of interpolating
    surprise_direction: str    # higher_bullish | higher_bearish, passed to market_lean
    outcome_step: float        # smallest step the figure can move by, in the forecast's unit (NFP 1K, Fed 25 bp)


# Live-verified 2026-10-28 (docs/superpowers/plans/2026-10-28-b12-tier1-expansion.md). Federal Funds Rate and
# Advance GDP q/q have no EVENT_SURPRISE_DIRECTION entry: higher = USD-bullish is the accumulator's own Fed
# convention and Prelim GDP's mapped sign. KXFED is the upper bound of the target range.
MARKET_SERIES: dict[str, MarketSeries] = {
    "Non-Farm Employment Change": MarketSeries("KXPAYROLLS", "reference_month", 1000.0, False, "higher_bullish", 1.0),
    "Retail Sales m/m": MarketSeries("KXUSRETAIL", "release_date", 1.0, False, "higher_bullish", 0.1),
    "PPI m/m": MarketSeries("KXUSPPI", "release_date", 1.0, False, "higher_bullish", 0.1),
    "ISM Manufacturing PMI": MarketSeries("KXISMPMI", "reference_month", 1.0, False, "higher_bullish", 0.1),
    "Advance GDP q/q": MarketSeries("KXGDP", "release_date", 1.0, False, "higher_bullish", 0.1),
    "Federal Funds Rate": MarketSeries("KXFED", "meeting_month", 1.0, True, "higher_bullish", 0.25),
}

MIN_OPEN_INTEREST = MIN_KALSHI_OPEN_INTEREST   # 10.0, the same floor get_market_read uses
MAX_SPREAD = 0.25                              # dollars (= probability points) between yes bid and yes ask
NO_FORECAST = "no readable forecast yet"
NO_CROSSING = "no 50% crossing among liquid strikes"
_EPS = 1e-9   # float noise in bid/ask differences (0.60 - 0.35)

# Marks a row whose median was read with the half-step correction; a Kalshi row without it used the old reading.
HALF_STEP_TAG = "half-step corrected"

_LEAN_TO_DIRECTION = {"buy": "bullish", "sell": "bearish", "mixed": "neutral"}
# The stored value text opens with the event ticker and the median at 4 decimals, then the forecast text up to
# ": <side label> ("; these read both back for the dedupe.
_IMPLIED_IN_TEXT = re.compile(r"^Kalshi \S+ implied median (-?\d+\.\d{4}) vs forecast ")
_IMPLIED_KEY_IN_TEXT = re.compile(
    r"^Kalshi \S+ implied median (-?\d+\.\d{4}) vs forecast (.*): (" + SIDE_LABEL_ALTERNATION + r") \(",
    re.DOTALL)
_SIDE_BY_LABEL = {label: stored_side for stored_side, label in SIDE_LABELS.items()}


@dataclass(frozen=True)
class MarketCall:
    event_ticker: str
    implied_value: float   # in the forecast's unit
    side: int              # +1 hotter, 0 in line, -1 cooler vs the forecast
    liquid_strikes: int
    half_step: bool = False   # True when the strikes were read half a published step off (see the module rule 2)


def survival_points(ladder: KalshiLadder, divisor: float, half_step: float = 0.0) -> list[tuple[float, float]]:
    """
    (threshold, P(print above it)) for the liquid strikes, ascending, forced non-increasing. The threshold is
    strike / divisor, moved up by `half_step` for an "above X" contract and down by it for "at least X".
    0.0 reads every strike where it is listed (discrete ladders, and releases captured before the correction).
    """
    liquid = sorted(
        (s.strike / divisor + (-half_step if s.strike_type == "greater_or_equal" else half_step),
         (s.yes_bid + s.yes_ask) / 2.0)
        for s in ladder.strikes
        if s.open_interest >= MIN_OPEN_INTEREST and s.yes_ask > 0 and s.yes_ask - s.yes_bid <= MAX_SPREAD + _EPS
    )
    points: list[tuple[float, float]] = []
    for strike, prob in liquid:
        # P(above) cannot rise with the strike; a crossed quote is noise, so the lower neighbour's value wins.
        points.append((strike, min(prob, points[-1][1]) if points else prob))
    return points


def implied_median(points: list[tuple[float, float]], discrete: bool) -> Optional[float]:
    """The 50% crossing of the survival curve; None with < 2 points or when the curve never crosses 50%."""
    if len(points) < 2 or points[0][1] <= 0.5 or points[-1][1] > 0.5:
        return None
    for (s0, p0), (s1, p1) in zip(points, points[1:]):
        if p0 > 0.5 >= p1:
            if discrete:
                return s1
            return s0 + (s1 - s0) * (p0 - 0.5) / (p0 - p1)
    return None


def uses_legacy_strikes(bt_conn: Optional[sqlite3.Connection], title: str, release_utc: dt.datetime) -> bool:
    """
    True when this release already has a pre-release Kalshi row written without the half-step correction, for any
    instrument: the whole release then keeps the old reading until it prints. None (a dry run) -> False, so a dry
    run always shows the corrected reading.
    """
    if bt_conn is None or MARKET_SERIES[title].discrete:
        return False
    values = get_pre_release_tier1_values(bt_conn, title, release_utc, TIER1_MARKET_IMPLIED_SOURCE)
    return any(implied_in_value_text(value) is not None and HALF_STEP_TAG not in value for value in values)


def units_mismatch(ladder: KalshiLadder, divisor: float, forecast: float,
                   forecast_text: Optional[str]) -> Optional[str]:
    """
    Why a forecast far outside the ladder is a scale mismatch, not a view; None when it fits (same guard as
    get_market_read). It runs on every listed strike, not only the liquid ones: one liquid strike (span 0) or a
    narrow liquid band would otherwise refuse an ordinary forecast as "units" when the real reason is too few
    liquid strikes (which implied_median then reports as no crossing). Under 2 distinct strikes there is no span
    to judge by.
    """
    listed = sorted({s.strike / divisor for s in ladder.strikes})
    if len(listed) < 2:
        return None
    low, high = listed[0], listed[-1]
    span = high - low
    if low - span / 2 <= forecast <= high + span / 2:
        return None
    return (f"forecast {forecast_text} is far outside the strikes [{low:g}, {high:g}] of "
            f"{ladder.event_ticker}: likely a units mismatch")


def market_call(title: str, ladder: KalshiLadder, forecast_text: Optional[str],
                legacy_strikes: bool = False) -> tuple[Optional[MarketCall], Optional[str]]:
    """
    (call, None) or (None, reason): no readable forecast, a units mismatch, or no 50% crossing.
    legacy_strikes reads the strikes without the half-step correction (see uses_legacy_strikes).
    """
    series = MARKET_SERIES[title]
    forecast = parse_number(forecast_text)
    tol = tolerance(forecast_text)
    if forecast is None or tol is None:
        return None, NO_FORECAST
    mismatch = units_mismatch(ladder, series.strike_divisor, forecast, forecast_text)
    if mismatch is not None:
        return None, mismatch
    half_step = 0.0 if series.discrete or legacy_strikes else series.outcome_step / 2.0
    points = survival_points(ladder, series.strike_divisor, half_step)
    median = implied_median(points, series.discrete)
    if median is None:
        return None, NO_CROSSING
    return MarketCall(ladder.event_ticker, median, side(median, forecast, tol), len(points),
                      half_step=half_step > 0), None


def market_direction(title: str, side: int, symbol: str) -> str:
    """bullish / bearish / neutral for one instrument, with the series' own surprise sign."""
    lean = market_lean(title, side, symbol, surprise_direction=MARKET_SERIES[title].surprise_direction)
    return _LEAN_TO_DIRECTION[lean]


def market_value_text(call: MarketCall, forecast_text: str, captured_at_utc: dt.datetime) -> str:
    """The stored Tier 1 value: what the rule read, its verdict, and when (SAST) - readable on the dashboard."""
    method = f"{HALF_STEP_TAG}, " if call.half_step else ""
    return (f"Kalshi {call.event_ticker} implied median {call.implied_value:.4f} vs forecast {forecast_text}: "
            f"{SIDE_LABELS[call.side]} ({call.liquid_strikes} liquid strikes, {method}"
            f"read {captured_at_utc.astimezone(LOCAL_TZ):%Y-%m-%d %H:%M} SAST)")


def implied_in_value_text(text: str) -> Optional[float]:
    """The median a market-implied row was written from; None for any other text (e.g. a FedWatch row)."""
    match = _IMPLIED_IN_TEXT.match(text or "")
    return float(match.group(1)) if match else None


def implied_key_in_value_text(text: str) -> Optional[tuple[float, str]]:
    """(median, forecast text) a market-implied row was written from - the dedupe key; None for any other text."""
    match = _IMPLIED_KEY_IN_TEXT.match(text or "")
    return (float(match.group(1)), match.group(2)) if match else None


def implied_side_in_value_text(text: str) -> Optional[int]:
    """The +1 / 0 / -1 side a market-implied row was written with; None for any other text."""
    match = _IMPLIED_KEY_IN_TEXT.match(text or "")
    return _SIDE_BY_LABEL[match.group(3)] if match else None


def record_market_calls(bt_conn: Optional[sqlite3.Connection], event_title: str, release_utc: dt.datetime,
                        call: MarketCall, forecast_text: str, symbols: list[str], now_utc: dt.datetime,
                        dry_run: bool = False) -> dict:
    """
    Write the market-implied Tier 1 call for each tracked symbol, stamped logged_at_utc = now_utc.
    Returns {"written": [(symbol, direction)], "unchanged": [symbol]}. A symbol is "unchanged" when its latest
    pre-release Kalshi row already carries this median (at the 4 decimals the text stores) against this same
    forecast text; a revised forecast writes a new row even under an unchanged median, since it can change the
    side. A judgment or FedWatch row for the same occurrence does not count. With dry_run every symbol is
    reported as would-write and nothing is read or written (bt_conn may be None).
    """
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError(f"now_utc must be timezone-aware, got naive {now_utc!r}")
    if now_utc >= release_utc:
        # Same rule as record_formula_calls: a call stamped after the print is hindsight.
        raise ValueError(f"now_utc {now_utc.isoformat()} is after the release {release_utc.isoformat()}")
    result: dict = {"written": [], "unchanged": []}
    value = market_value_text(call, forecast_text, now_utc)
    for symbol in symbols:
        direction = market_direction(event_title, call.side, symbol)
        if dry_run:
            result["written"].append((symbol, direction))
            continue
        latest = get_latest_tier1_prediction_for_occurrence(
            bt_conn, event_title, symbol, release_utc, source=TIER1_MARKET_IMPLIED_SOURCE)
        if latest is not None and implied_key_in_value_text(latest.value) == (round(call.implied_value, 4),
                                                                              forecast_text):
            result["unchanged"].append(symbol)
            continue
        record_tier1_prediction(
            bt_conn, event_title, symbol, release_utc, value,
            confidence=TIER1_MARKET_IMPLIED_CONFIDENCE, source=TIER1_MARKET_IMPLIED_SOURCE,
            predicted_direction=direction, logged_at_utc=now_utc,
        )
        result["written"].append((symbol, direction))
    return result
