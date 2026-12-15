"""
Thin, read-only HTTP client for Kalshi's free, unauthenticated public
market-data API (external-api.kalshi.com/trade-api/v2) — confirmed live
this session: no API key needed for GET /events, /markets. Mirrors
data_layer/dukascopy_feed.py's shape: contains the third-party API's
response structure to this one file, callers only ever see KalshiRead
(or, for B12's market-implied Tier 1, a whole KalshiLadder).

READ-ONLY. This module never authenticates, never places or cancels an
order, never touches Kalshi's trading endpoints — only the public market-
data reads (GET /events?series_ticker=..., GET /markets).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Optional

import requests

from config.settings import MIN_KALSHI_OPEN_INTEREST

KALSHI_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"

# A side is called only when the ladder gives it more than this share of the
# probability: 'higher' needs P(print above the forecast) > 0.55, 'lower' needs
# P(print below the forecast) > 0.55, anything else is 'in_line' (no lean).
# Same 0.55 bar the old single-strike read used (its 0.45 'lower' bar was the
# same bar seen from the yes side).
SIDE_THRESHOLD = 0.55

# Liquidity rule for a strike to count, the same three tests webapp/tier1_market.py
# applies to its ladder: open interest at the floor, a quoted ask, ask - bid at most
# MAX_SPREAD (dollars = probability points).
MAX_SPREAD = 0.25
_EPS = 1e-9


@dataclass
class KalshiRead:
    """
    Fix 2026-12-06 (owner said yes): a Kalshi strike is "will the print be
    ABOVE X" (strike_type 'greater': KXU3, KXPAYROLLS, KXCPI, KXUSPPI, ...) or
    "AT LEAST X" ('greater_or_equal': KXISMPMI, KXJOBLESSCLAIMS), live-verified
    2026-12-06. Either way one strike's "no" holds the in-line print AND the
    lower one. The read now uses the whole liquid ladder, every strike put in
    the strict "above" form, to split the outcome three ways around the
    forecast (one published rounding step = `tick`):
      p_higher = P(print > forecast)                = S(forecast)
      p_lower  = P(print < forecast at its precision) = 1 - S(forecast - tick)
      p_in_line = the rest
    where S is the ladder's "above" curve, linear between liquid strikes.
    """
    strike: float               # the forecast the read was taken against, in the market's unit
    implied_direction: str      # 'higher' | 'lower' | 'in_line'
    implied_probability: float  # 0.0-1.0, the probability of implied_direction's own outcome
    open_interest: float        # open interest of the liquid strike nearest the forecast (strict form)
    p_higher: Optional[float] = None
    p_in_line: Optional[float] = None
    p_lower: Optional[float] = None


class KalshiFetchError(RuntimeError):
    """get_ladder could not read Kalshi (HTTP, JSON or response-shape error) - a skip, not a 'no market'."""


@dataclass(frozen=True)
class KalshiStrike:
    strike: float          # floor_strike as Kalshi lists it (KXPAYROLLS in jobs, the rest in the print's unit)
    yes_bid: float         # 0.0-1.0
    yes_ask: float         # 0.0-1.0; 0 means nobody is offering
    open_interest: float
    strike_type: str = "greater"   # 'greater' = "above X" pays, 'greater_or_equal' = "at least X" pays


@dataclass(frozen=True)
class KalshiLadder:
    event_ticker: str
    strikes: tuple[KalshiStrike, ...]   # ascending by strike


# How a series tickets its events (live-verified 2026-10-28, see get_ladder).
LADDER_TICKETING: tuple[str, ...] = ("reference_month", "meeting_month", "release_date")


_MONTH_ABBREVIATIONS = [
    "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
    "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
]


def _resolve_event_ticker(series_ticker: str, event_month: dt.date) -> Optional[str]:
    """
    Finds the series' event ticker for `event_month`. Kalshi's event
    tickers embed the target month (e.g. KXCPI-26AUG for August 2026's CPI
    print) as a 2-digit-year + 3-letter-month suffix after a dash. A
    series can have more than one event open at once (e.g. two months'
    CPI simultaneously) so this filters the /events response for the one
    entry whose ticker ends with the expected `-{YYMON}` suffix rather
    than trusting undocumented response ordering. Returns None if the
    series has no current event, or none of its events match
    `event_month` — fail closed, never guess which occurrence is meant.
    """
    resp = requests.get(f"{KALSHI_BASE_URL}/events", params={"series_ticker": series_ticker}, timeout=15)
    resp.raise_for_status()
    events = resp.json().get("events", [])
    if not events:
        return None

    expected_suffix = f"-{event_month.strftime('%y').upper()}{_MONTH_ABBREVIATIONS[event_month.month - 1]}"
    for event in events:
        ticker = event.get("event_ticker", "")
        if ticker.endswith(expected_suffix):
            return ticker
    return None


def _resolve_event_ticker_by_date(series_ticker: str, event_date: dt.date) -> Optional[str]:
    """
    R4 (docs/fundamental-analysis-swot-2026-08-14.md): companion to
    _resolve_event_ticker() for the series that ticket a specific
    RELEASE DATE rather than a month — live-verified 2026-08-14:
    KXUSRETAIL, KXJOBLESSCLAIMS, KXGDP, KXCHCUTS, KXUSPPI, KXUSMICHCSP all
    genuinely use a `-{yy}{MON}{DD}` suffix (e.g. "KXUSRETAIL-26AUG14"),
    unlike KXFED which this same live check showed is actually
    MONTH-ticketed (see _resolve_event_ticker() instead — config.settings'
    prior "KXFED is date-ticketed" claim was wrong).

    Matches the exact date first; if nothing matches, retries at ±1 day —
    a defensive tolerance for any release-date/ticket-date edge (e.g. a
    late-in-day UTC release landing on the "wrong" calendar date relative
    to Kalshi's own date anchor). Logs which one matched. Returns None —
    fail closed, never guess — if neither the exact date nor either
    adjacent day has a matching event.
    """
    resp = requests.get(f"{KALSHI_BASE_URL}/events", params={"series_ticker": series_ticker}, timeout=15)
    resp.raise_for_status()
    events = resp.json().get("events", [])
    if not events:
        return None

    def _suffix_for(d: dt.date) -> str:
        return f"-{d.strftime('%y').upper()}{_MONTH_ABBREVIATIONS[d.month - 1]}{d.day:02d}"

    for candidate_date, note in (
        (event_date, "exact date"),
        (event_date - dt.timedelta(days=1), "1-day-back tolerance"),
        (event_date + dt.timedelta(days=1), "1-day-forward tolerance"),
    ):
        expected_suffix = _suffix_for(candidate_date)
        for event in events:
            ticker = event.get("event_ticker", "")
            if ticker.upper().endswith(expected_suffix):
                if note != "exact date":
                    print(f"[kalshi_feed] NOTE: {series_ticker} matched via {note} ({ticker})")
                return ticker
    return None


def _strict_strike(market: dict, tick: float) -> Optional[float]:
    """
    The market's strike in "print above X" form. Prints move in `tick` steps, so "at least S"
    (greater_or_equal) is "above S - tick". Any other or missing strike_type is None: the read
    cannot know which side of the strike its yes price covers, so it refuses rather than guesses.
    """
    kind = market.get("strike_type")
    strike = float(market["floor_strike"])
    if kind == "greater":
        return strike
    if kind == "greater_or_equal":
        return strike - tick
    return None


def _survival_points(markets: list[dict], tick: float) -> Optional[list[tuple[float, float, float]]]:
    """
    (strict strike, P(above), open_interest) for the liquid strikes, ascending, with P(above)
    forced non-increasing (a crossed quote is noise; the lower neighbour's value wins), same as
    webapp/tier1_market.survival_points. None when any listed market has an unknown strike_type.
    """
    liquid = []
    for m in markets:
        strike = _strict_strike(m, tick)
        if strike is None:
            print(f"[kalshi_feed] WARNING: strike_type {m.get('strike_type')!r} is not 'greater' or "
                  f"'greater_or_equal'; refusing the read")
            return None
        bid, ask, oi = float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"]), float(m["open_interest_fp"])
        if oi >= MIN_KALSHI_OPEN_INTEREST and ask > 0 and ask - bid <= MAX_SPREAD + _EPS:
            liquid.append((strike, (bid + ask) / 2.0, oi))
    liquid.sort()
    points: list[tuple[float, float, float]] = []
    for strike, prob, oi in liquid:
        points.append((strike, min(prob, points[-1][1]) if points else prob, oi))
    return points


def _survival_at(points: list[tuple[float, float, float]], x: float) -> Optional[float]:
    """P(print above x), linear between the two liquid strikes around x; None outside the liquid strikes."""
    if not points or x < points[0][0] - _EPS or x > points[-1][0] + _EPS:
        return None
    for (s0, p0, _), (s1, p1, _) in zip(points, points[1:]):
        if s0 - _EPS <= x <= s1 + _EPS:
            if abs(s1 - s0) < _EPS:
                return p0
            return p0 + (p1 - p0) * (x - s0) / (s1 - s0)
    return points[0][1]  # a single liquid strike sitting exactly on x


def _read_market_for_event_ticker(event_ticker: str, target_strike: float, tick: float) -> Optional[KalshiRead]:
    """
    Shared tail of get_market_read()/get_market_read_by_date(): given an
    already-resolved event_ticker, fetches its markets and splits the
    outcome three ways around the forecast (`target_strike`, one published
    step `tick`) from the whole liquid ladder (see KalshiRead). Returns
    None, never fabricated, when the market list is empty, the forecast is
    on a different scale from the strikes, or the liquid strikes do not
    reach both forecast - tick and forecast (no interpolation past the
    ladder's ends).
    """
    if not tick or tick <= 0:
        raise ValueError(f"tick must be a positive rounding step, got {tick!r}")
    resp = requests.get(
        f"{KALSHI_BASE_URL}/markets",
        params={"event_ticker": event_ticker, "status": "open"},
        timeout=15,
    )
    resp.raise_for_status()
    markets = resp.json().get("markets", [])
    if not markets:
        return None

    # Unit-mismatch sanity check: if target_strike (parsed from the FF
    # forecast string, e.g. 175000.0 for "175K") falls way outside the
    # range of floor_strike values Kalshi actually lists, the forecast
    # and the market are almost certainly on different scales (e.g.
    # thousands vs raw units): an absent signal, not a confidently wrong
    # one. Tolerance: the listed strike range extended by 50% of its own
    # span on either side.
    floor_strikes = [float(m["floor_strike"]) for m in markets]
    strike_min, strike_max = min(floor_strikes), max(floor_strikes)
    span = strike_max - strike_min
    tolerance = span * 0.5
    if target_strike < strike_min - tolerance or target_strike > strike_max + tolerance:
        print(
            f"[kalshi_feed] WARNING: target_strike={target_strike} is far outside "
            f"the strike range [{strike_min}, {strike_max}] for event {event_ticker} "
            f"— likely a units mismatch, refusing to guess"
        )
        return None

    points = _survival_points(markets, tick)
    if points is None:
        return None
    above_forecast = _survival_at(points, target_strike)
    at_or_above_forecast = _survival_at(points, target_strike - tick)
    if above_forecast is None or at_or_above_forecast is None:
        # Liquidity gate and ladder-edge gate: no liquid strikes on both sides of the
        # in-line band means no honest three-way split, so no read rather than a guess.
        print(f"[kalshi_feed] NOTE: {event_ticker} liquid strikes do not span "
              f"[{target_strike - tick:g}, {target_strike:g}]; no read")
        return None

    p_higher = above_forecast
    p_lower = 1.0 - at_or_above_forecast
    p_in_line = max(0.0, 1.0 - p_higher - p_lower)
    if p_higher > SIDE_THRESHOLD:
        direction, probability = "higher", p_higher
    elif p_lower > SIDE_THRESHOLD:
        direction, probability = "lower", p_lower
    else:
        direction, probability = "in_line", p_in_line

    nearest = min(points, key=lambda pt: (round(abs(pt[0] - target_strike), 10), pt[0]))
    return KalshiRead(
        strike=target_strike,
        implied_direction=direction,
        implied_probability=probability,
        open_interest=nearest[2],
        p_higher=p_higher,
        p_in_line=p_in_line,
        p_lower=p_lower,
    )


def get_market_read(series_ticker: str, event_month: dt.date, target_strike: float,
                    tick: float) -> Optional[KalshiRead]:
    """
    Fetches the series' current MONTH-ticketed event (see
    _resolve_event_ticker()) and reads the ladder around the forecast
    (`tick` = one published rounding step, calendar_feed.tick_of). Returns
    None — never fabricated — if the series/event/market doesn't exist,
    or the request fails for any reason (network error, malformed
    response, unexpected shape).
    """
    try:
        event_ticker = _resolve_event_ticker(series_ticker, event_month)
        if event_ticker is None:
            return None
        return _read_market_for_event_ticker(event_ticker, target_strike, tick)
    except Exception as exc:  # noqa: BLE001 — a failed fetch/parse must degrade to None, never crash the caller
        print(f"[kalshi_feed] WARNING: fetch failed for {series_ticker}: {exc}")
        return None


def get_market_read_by_date(series_ticker: str, event_date: dt.date, target_strike: float,
                            tick: float) -> Optional[KalshiRead]:
    """
    R4: same contract as get_market_read(), for the DATE-ticketed series
    (see _resolve_event_ticker_by_date()'s docstring for which ones those
    are and why they're a separate resolution path from the month-ticketed
    ones).
    """
    try:
        event_ticker = _resolve_event_ticker_by_date(series_ticker, event_date)
        if event_ticker is None:
            return None
        return _read_market_for_event_ticker(event_ticker, target_strike, tick)
    except Exception as exc:  # noqa: BLE001 — a failed fetch/parse must degrade to None, never crash the caller
        print(f"[kalshi_feed] WARNING: date-ticketed fetch failed for {series_ticker}: {exc}")
        return None


def _month_before(release_utc: dt.datetime) -> dt.date:
    """First day of the month before the release's (UTC) month: the reference month of a monthly print."""
    first = release_utc.date().replace(day=1)
    return (first - dt.timedelta(days=1)).replace(day=1)


def get_ladder(series_ticker: str, ticketing: str, release_utc: dt.datetime) -> Optional[KalshiLadder]:
    """
    B12 (T10): the whole open strike ladder of the event that resolves on this release, for the
    market-implied Tier 1 rule (webapp/tier1_market.py). How the event is found depends on how the
    series tickets it (live-verified 2026-10-28):
      reference_month - the month the print measures, i.e. the month before the release
                        (KXPAYROLLS-26OCT settles on the Oct jobs report released 2026-11-06; KXISMPMI);
      meeting_month   - the release's own month (KXFED-26DEC is the 2026-12-09 FOMC decision);
      release_date    - the release date, with _resolve_event_ticker_by_date's +/-1 day tolerance
                        (KXGDP-26OCT30 for a 2026-10-29 release; KXUSPPI, KXUSRETAIL).
    Then GET /markets {event_ticker, status=open}.

    Returns None when no event matches or the event has no open markets (no market = no call). Unlike
    get_market_read it does NOT swallow failures: an HTTP, JSON or response-shape error raises
    KalshiFetchError, because the capture reports an unreadable source as a skip, not as "no market".
    A market whose strike_type is neither "above" nor "at least" is such an error too: the rule could not
    know which side of the strike its price covers.
    """
    if ticketing not in LADDER_TICKETING:
        raise ValueError(f"ticketing={ticketing!r} is not valid -- must be one of: {', '.join(LADDER_TICKETING)}")
    try:
        if ticketing == "reference_month":
            event_ticker = _resolve_event_ticker(series_ticker, _month_before(release_utc))
        elif ticketing == "meeting_month":
            event_ticker = _resolve_event_ticker(series_ticker, release_utc.date())
        else:
            event_ticker = _resolve_event_ticker_by_date(series_ticker, release_utc.date())
        if event_ticker is None:
            return None
        resp = requests.get(
            f"{KALSHI_BASE_URL}/markets",
            params={"event_ticker": event_ticker, "status": "open"},
            timeout=15,
        )
        resp.raise_for_status()
        markets = resp.json().get("markets", [])
        unknown = {m["strike_type"] for m in markets} - {"greater", "greater_or_equal"}
        if unknown:
            raise ValueError(f"unknown strike_type {sorted(map(str, unknown))} in {event_ticker}")
        strikes = [
            KalshiStrike(
                strike=float(m["floor_strike"]),
                yes_bid=float(m["yes_bid_dollars"]),
                yes_ask=float(m["yes_ask_dollars"]),
                open_interest=float(m["open_interest_fp"]),
                strike_type=m["strike_type"],
            )
            for m in markets
        ]
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        # ValueError covers unparseable JSON and non-numeric fields; Key/Type/AttributeError a changed shape.
        raise KalshiFetchError(f"{series_ticker} ({ticketing}) ladder read failed: {exc}") from exc
    if not strikes:
        return None
    return KalshiLadder(event_ticker=event_ticker, strikes=tuple(sorted(strikes, key=lambda s: s.strike)))
