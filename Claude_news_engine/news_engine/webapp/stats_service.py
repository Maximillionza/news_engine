# webapp/stats_service.py
"""
Read-only join behind the Stats tab (spec 2026-10-15 §4, §4.1, §7, §9). Writes nothing. Per-row failures
degrade to a not-scoreable row instead of breaking the page (same fail-open stance as webapp/history.py).

No lookahead: every input is the latest row stamped AT OR BEFORE the release time. Nowcast snapshots use
get_scored_nowcast_snapshot (as_of_utc <= release); print calls and accumulator predictions use
scored_at_utc <= release; hand-logged Tier 1 calls use logged_at_utc <= release. The backtest_store
"latest for occurrence" helpers are deliberately NOT used here, because they return the newest row even
if it was written after the number came out (Phase 0 found 9 such accumulator rows in the live DB).
Occurrence keys and time bounds are compared as instants via SQLite julianday(), not as strings, so an
equivalent stored form ('Z', a space separator, another offset) neither drops a row nor slips past the
bound. julianday() resolves to the millisecond, so a stamp under 1 ms after the release counts as at it.

A market-implied Tier 1 call is graded by direction only. Its implied number is shown and charted (MethodCall.implied)
but never graded: it stays out of `predicted`, so miss, mean_miss, Combined and the brief card do not see it.

Market odds (StatsRow.odds, 2026-12-15) are graded apart from every call: a Brier score against the title's own
base rate, on their own line. Nothing else in this module reads them.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from config.settings import EVENT_SURPRISE_DIRECTION
from data_layer import brent_feed
from data_layer.subject_rules import news_low_trust
from data_layer.tier1_events import (
    TIER1_FORMULA, TIER1_MARKET_IMPLIED, TIER1_MARKET_IMPLIED_SOURCE, TIER1_ODDS_FULL, TIER1_ODDS_ONLY_TITLES,
    TIER1_ODDS_SOURCE, tier1_row_tier, tier1_titles,
)
from scoring.backtest_store import get_latest_tier1_odds, get_scored_nowcast_snapshot
from webapp.history import _implied_surprise_direction
from webapp.reaction_rules import impact_info, title_tag_counts
from webapp.stats_methods import (
    NEWS_WEIGHT, TIER1_WEIGHT, combine, market_lean, news_call_decision, news_lean, news_scale, news_surprise,
    tier1_surprise,
)
from webapp.stats_rules import judge, miss_size, parse_number, side, tolerance
from webapp.tier1_market import MARKET_SERIES, implied_in_value_text, implied_side_in_value_text
from webapp.tier1_odds import ODDS_SERIES
from webapp.tier1_odds_view import odds_forecast_in_value_text

logger = logging.getLogger(__name__)

NOWCAST_EVENTS = frozenset(tier1_titles(TIER1_FORMULA))
NEWS_START_UTC = dt.datetime(2026, 8, 12, tzinfo=dt.timezone.utc)   # first release day with a news prediction (articles exist from 2026-08-10)
MIN_SCORED_FOR_PERCENT = 20                                          # below this, accuracy % is hidden
TRACKED_SYMBOLS = ("XAUUSD", "US30")
METHODS = ("tier1", "news", "combined")
NEWS_INSTRUMENT = "XAUUSD"     # accumulator and hand-logged Tier 1 calls are read from the gold rows
SIDE_WORDS = {1: "hotter", 0: "in line", -1: "cooler"}   # a market-implied call's side, as the Stats cell says it


@dataclass(frozen=True)
class MethodCall:
    predicted: Optional[float]
    surprise: Optional[float]
    side: Optional[int]
    verdict: Optional[str]
    miss: Optional[float]
    leans: dict[str, str] = field(default_factory=dict)
    note: Optional[str] = None      # 'hand-logged' | 'scaled' | 'unsized' (News side, no scale) | 'news_missing'
    kind: Optional[str] = None      # 'live' | 'reconstructed' for Tier 1 snapshots
    # FIX 5, market-implied rows only, display only: the side stays the only thing graded, so the number lives
    # here and not in `predicted`, which feeds miss, mean_miss and the brief card.
    implied: Optional[float] = None         # the median stored on the row, in the forecast's unit
    direction_word: Optional[str] = None    # 'hotter' | 'in line' | 'cooler', else the stored direction


@dataclass(frozen=True)
class OddsReading:
    """The last market odds read before a release and, when they can be graded, their Brier score."""
    p_higher: Optional[float]
    p_in_line: Optional[float]
    p_lower: Optional[float]
    status: str                              # 'full' | 'one_sided'
    forecast_text: Optional[str]             # the forecast the odds were measured against
    read_at_utc: str
    outcome: Optional[int] = None            # +1 / 0 / -1 vs the forecast; None unless graded
    brier: Optional[float] = None            # sum of squared errors over the three outcomes: 0 best, 2 worst
    base_brier: Optional[float] = None       # the same score for the base rate (_base_rate) on this release
    # Why there is no score: 'pending' | 'odds_only' | 'one_sided' | 'forecast_changed'; None = graded.
    ungraded: Optional[str] = None


@dataclass(frozen=True)
class RowDetail:
    """
    The readings behind a row's calls, for the click-through panel and the News table (spec §5).
    Every value is one the service already computed for the calls; nothing here is scored.
    """
    forecast_text: Optional[str]
    nowcast_value: Optional[float] = None
    nowcast_as_of_utc: Optional[str] = None
    tier1_surprise: Optional[float] = None
    news_lean: Optional[float] = None           # None for a title with no surprise map (ruling 3)
    news_scale: Optional[float] = None
    news_surprise: Optional[float] = None
    combined_surprise: Optional[float] = None
    news_article_count: Optional[int] = None    # signal-bearing articles behind the bounded XAUUSD accumulator row (FIX A3)
    hand_logged: Optional[dict] = None          # {"value", "confidence", "source"} of the hand-logged Tier 1 call
    weights: dict = field(default_factory=lambda: {"tier1": TIER1_WEIGHT, "news": NEWS_WEIGHT})
    # Brent crude beside the nowcast snapshot: information only, 0% weight, never part of any call.
    # None, or {"snapshot_price", "snapshot_price_date", "release_price", "release_price_date", "change_pct", "source"}.
    brent: Optional[dict] = None


@dataclass(frozen=True)
class StatsRow:
    event_title: str
    event_time_utc: dt.datetime
    forecast_text: Optional[str]
    actual_text: Optional[str]
    forecast: Optional[float]
    actual: Optional[float]
    tol: Optional[float]
    status: str                      # scored | pending | not_scoreable
    tier1_tracked: bool
    tier1: Optional[MethodCall]
    news: Optional[MethodCall]
    combined: Optional[MethodCall]
    nowcast_as_of_utc: Optional[str]
    pre_news_period: bool
    detail: Optional[RowDetail] = None
    # Impact (market-reaction spec §5), set by build_rows from webapp.reaction_rules.impact_info: the row's own
    # tag, the effective tag (own, else the title's most common tag, else 'Unrated'), whether it was inferred,
    # and the filter chip it falls under ('Unrated' for every untagged row, even when inferred High).
    # The defaults equal impact_info(None, {}) for a row built outside build_rows.
    impact: Optional[str] = None
    impact_effective: str = "Unrated"
    impact_inferred: bool = True
    impact_bucket: str = "Unrated"
    # Informational only, never read by scoring: whether Tier 1 and News lean the same way, which Tier 1
    # tier produced the Tier 1 call actually used (None = no Tier 1 call), and the News call word (B9 ST1).
    agreement: Optional[str] = None   # 'agree' | 'disagree' | None
    tier1_tier: Optional[str] = None  # TIER1_FORMULA | TIER1_MARKET_IMPLIED | TIER1_JUDGMENT of the call used
    news_call: Optional[str] = None   # 'higher' | 'lower' | 'no_call' when a News MethodCall exists, else None
    news_no_call_reason: Optional[str] = None   # why 'no_call': weak lean, or the evidence floor (FIX A3)
    news_low_trust: bool = False      # FOMC / CPI families: News is article tone, not policy stance (FIX B1)
    odds: Optional[OddsReading] = None   # display-only market odds, graded on their own line only (2026-12-15)


def _parse_time(value: str) -> dt.datetime:
    """Always tz-aware UTC (naive stored values are taken as UTC), as the snapshot store requires."""
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


# --- point-in-time lookups (no lookahead) ------------------------------------------------------

def _print_call_before(bt_conn: sqlite3.Connection, title: str, release_iso: str) -> Optional[sqlite3.Row]:
    return bt_conn.execute(
        "SELECT predicted_vs_forecast, confidence, article_count FROM print_predictions "
        "WHERE event_title = ? AND julianday(event_time_utc) = julianday(?) "
        "AND julianday(scored_at_utc) <= julianday(?) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT 1",
        (title, release_iso, release_iso),
    ).fetchone()


def _accumulator_call_before(bt_conn: sqlite3.Connection, title: str, release_iso: str) -> Optional[sqlite3.Row]:
    return bt_conn.execute(
        "SELECT id, direction, probability, article_count, top_contributions_json FROM predictions "
        "WHERE event_title = ? AND instrument = ? AND julianday(event_time_utc) = julianday(?) "
        "AND julianday(scored_at_utc) <= julianday(?) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT 1",
        (title, NEWS_INSTRUMENT, release_iso, release_iso),
    ).fetchone()


def _signal_article_count(bt_conn: sqlite3.Connection, acc_row: Optional[sqlite3.Row]) -> Optional[int]:
    """
    FIX A3: how many signal-bearing articles (included, non-zero USD sentiment) stand behind the accumulator row,
    or None when that cannot be recovered. predictions.article_count is not used: it counts zero-sentiment
    articles and leaves out the Kalshi, print, trend and precursor components. Rows from before the evidence table
    (2026-10-22) fall back to the non-zero entries of top_contributions_json, a lower bound capped at 3, which is
    enough for a floor of 3. Unknown fails closed in news_call_decision.
    """
    if acc_row is None:
        return None
    if acc_row["article_count"] == 0:
        return 0
    prediction_id = acc_row["id"]
    has_evidence = bt_conn.execute(
        "SELECT 1 FROM prediction_article_contributions WHERE prediction_id = ? LIMIT 1", (prediction_id,),
    ).fetchone()
    if has_evidence:
        return bt_conn.execute(
            "SELECT COUNT(*) FROM prediction_article_contributions WHERE prediction_id = ? AND status = 'included' "
            "AND usd_sentiment IS NOT NULL AND usd_sentiment != 0", (prediction_id,),
        ).fetchone()[0]
    try:
        top = json.loads(acc_row["top_contributions_json"] or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(top, list) or not top:
        return None
    return sum(1 for c in top if isinstance(c, dict) and c.get("usd_sentiment") not in (None, 0, 0.0))


def _hand_logged_tier1_before(bt_conn: sqlite3.Connection, title: str, release_iso: str) -> Optional[sqlite3.Row]:
    """The call of record. Display-only odds rows are not calls and are left out."""
    return bt_conn.execute(
        "SELECT predicted_direction, value, confidence, source FROM tier1_predictions "
        "WHERE event_title = ? AND instrument = ? AND julianday(event_time_utc) = julianday(?) "
        "AND julianday(logged_at_utc) <= julianday(?) AND source != ? "
        "ORDER BY julianday(logged_at_utc) DESC, id DESC LIMIT 1",
        (title, NEWS_INSTRUMENT, release_iso, release_iso, TIER1_ODDS_SOURCE),
    ).fetchone()


# --- market odds (their own score, never part of a call) ------------------------------------------

def _outcome(title: str, actual: float, forecast: float, tol: float) -> int:
    """+1 / 0 / -1 at the precision the odds use: 0 only when the print equals the forecast."""
    step = ODDS_SERIES[title].outcome_step if title in ODDS_SERIES else tol
    return side(actual, forecast, min(tol, step))


def _base_rate(prior_outcomes: list[int]) -> dict[int, float]:
    """How often this title came in higher / in line / lower in EARLIER releases, with one added to each count."""
    return {o: (prior_outcomes.count(o) + 1) / (len(prior_outcomes) + 3) for o in (1, 0, -1)}


def _brier(probabilities: dict[int, float], outcome: int) -> float:
    return sum((p - (1.0 if o == outcome else 0.0)) ** 2 for o, p in probabilities.items())


def _odds_reading(bt_conn: sqlite3.Connection, row: StatsRow, prior_outcomes: list[int]) -> Optional[OddsReading]:
    """
    The last odds read before this release, graded only when all three outcomes were priced against the forecast
    that stood at the release. Odds-only titles (Unemployment Rate) are shown and never graded.
    """
    stored = get_latest_tier1_odds(bt_conn, row.event_title, row.event_time_utc)
    if stored is None:
        return None
    forecast_text = odds_forecast_in_value_text(stored.value)
    reading = OddsReading(stored.p_higher, stored.p_in_line, stored.p_lower, stored.p_status, forecast_text,
                          stored.logged_at_utc)
    if row.actual is None or row.forecast is None or row.tol is None:
        return replace(reading, ungraded="pending")
    if row.event_title in TIER1_ODDS_ONLY_TITLES:
        return replace(reading, ungraded="odds_only")
    if stored.p_status != TIER1_ODDS_FULL:
        return replace(reading, ungraded="one_sided")
    if parse_number(forecast_text) != row.forecast:
        return replace(reading, ungraded="forecast_changed")
    outcome = _outcome(row.event_title, row.actual, row.forecast, row.tol)
    odds = {1: stored.p_higher, 0: stored.p_in_line, -1: stored.p_lower}
    return replace(reading, outcome=outcome, brier=_brier(odds, outcome),
                   base_brier=_brier(_base_rate(prior_outcomes), outcome))


# --- Brent crude beside the nowcast (information only) -------------------------------------------

class _LazySeries:
    """
    Calls the Brent lookup at most once per build_rows, and only if a row has a nowcast snapshot to
    compare against. Any failure becomes "no series": Brent is information and must never break a row.
    """

    def __init__(self, fn: Optional[Callable[[], Optional[list]]]):
        self._fn = fn
        self._done = False
        self._series: Optional[list] = None

    def __call__(self) -> Optional[list]:
        if not self._done:
            self._done = True
            try:
                fn = self._fn or brent_feed.get_brent_series     # looked up now, so a test can swap the module attr
                self._series = fn()
            except Exception:  # noqa: BLE001 -- fail open
                logger.warning("stats: Brent lookup failed", exc_info=True)
                self._series = None
        return self._series


def _brent_detail(series: Optional[list], snapshot_as_of: dt.datetime, release: dt.datetime) -> Optional[dict]:
    """
    Brent at the nowcast snapshot vs just before the release. The release price is the latest observation
    on or before the day BEFORE the release day, so neither the release day nor anything later is ever
    read; the snapshot price is capped at that same day (a snapshot taken on the release day itself must
    not see that day's price either). None when the series is missing or neither side has a price.
    """
    if not series:
        return None
    last_allowed = release.date() - dt.timedelta(days=1)
    snap = brent_feed.brent_on_or_before(series, min(snapshot_as_of.date(), last_allowed))
    rel = brent_feed.brent_on_or_before(series, last_allowed)
    if snap is None and rel is None:
        return None
    change = None
    if snap is not None and rel is not None and snap[1] != 0:
        change = round((rel[1] / snap[1] - 1.0) * 100.0, 2)
    return {
        "snapshot_price": None if snap is None else snap[1],
        "snapshot_price_date": None if snap is None else snap[0].isoformat(),
        "release_price": None if rel is None else rel[1],
        "release_price_date": None if rel is None else rel[0].isoformat(),
        "change_pct": change,
        "source": brent_feed.SOURCE_LABEL,
    }


# --- row building -----------------------------------------------------------------------------

def _market_implied_sign(title: str, source: Optional[str]) -> Optional[str]:
    """The series' own surprise sign for a Kalshi market-implied row, else None (use the shared map)."""
    if source != TIER1_MARKET_IMPLIED_SOURCE or title not in MARKET_SERIES:
        return None
    return MARKET_SERIES[title].surprise_direction


def _market_reading(tier: Optional[str], logged: sqlite3.Row, call_side: Optional[int]) -> tuple[Optional[float], Optional[str]]:
    """
    (implied number, direction word) for a market-implied row; (None, None) for any other tier. Nothing is inferred:
    the number and the 'in line' word come only from the text a Kalshi row was written with. kalshi_reads is not
    consulted, its rows hold one strike's probability, not a median. Without readable text the word is the graded
    side, else the stored direction itself: a neutral row is no call, so it is never relabelled 'in line'.
    """
    if tier != TIER1_MARKET_IMPLIED:
        return None, None
    implied = stored_side = None
    if logged["source"] == TIER1_MARKET_IMPLIED_SOURCE:
        implied = implied_in_value_text(logged["value"])
        stored_side = implied_side_in_value_text(logged["value"])
    shown_side = call_side if stored_side is None else stored_side
    return implied, SIDE_WORDS.get(shown_side, logged["predicted_direction"])


def _call(predicted: Optional[float], surprise: Optional[float], forecast: float, tol: float,
          actual: Optional[float], title: str, note: Optional[str] = None, kind: Optional[str] = None,
          explicit_side: Optional[int] = None, side_fixed: bool = False,
          surprise_direction: Optional[str] = None) -> MethodCall:
    """
    One method's call, judged by side vs the forecast. explicit_side is for direction-only calls.
    side_fixed=True makes explicit_side the side even when it is None (a News abstention), so the number
    never decides the side; the default path is unchanged. surprise_direction overrides the shared map for
    the per-instrument leans (a Kalshi row's own sign, see _market_implied_sign); None keeps the map.
    """
    if side_fixed or explicit_side is not None:
        predicted_side = explicit_side
    else:
        predicted_side = None if predicted is None else side(predicted, forecast, tol)
    actual_side = None if actual is None else side(actual, forecast, tol)
    leans = {} if predicted_side is None else {
        s: market_lean(title, predicted_side, s, surprise_direction=surprise_direction) for s in TRACKED_SYMBOLS}
    return MethodCall(
        predicted=predicted, surprise=surprise, side=predicted_side,
        verdict=judge(predicted_side, actual_side), miss=miss_size(predicted, actual),
        leans=leans, note=note, kind=kind,
    )


def agreement_for(tier1_side: Optional[int], news_side: Optional[int]) -> Optional[str]:
    """
    'agree' / 'disagree' when Tier 1 and News both lean (non-zero) the same / opposite way, else None.
    A 0 ('in line') or missing side is never a disagreement (the webapp/conflict.py neutral rule). Owner
    decision 2026-10-20: this is an informational marker only; Combined stays 70/30 and nothing reads it.
    """
    if not tier1_side or not news_side:
        return None
    return "agree" if tier1_side == news_side else "disagree"


def build_rows(dash_conn: sqlite3.Connection, bt_conn: sqlite3.Connection, year: Optional[int] = None,
               month: Optional[int] = None, event_title: Optional[str] = None,
               brent_series_fn: Optional[Callable[[], Optional[list]]] = None,
               impacts: Optional[frozenset[str]] = None) -> list[StatsRow]:
    """
    Every USD event_history occurrence, ascending by time. Filters are applied AFTER computing so each
    title's scale history (prior |actual - forecast|) is complete regardless of the filter.

    brent_series_fn: returns the daily Brent series [(date, price)] or None; defaults to
    data_layer.brent_feed.get_brent_series (cached, fail-open). Tests inject a stub so nothing hits the network.

    impacts: keep only rows whose impact_bucket is in this set ('High', 'Medium', 'Low', 'Unrated');
    None = no impact filtering, an empty set = no rows. Effective impact is inferred from the tags of ALL
    USD rows of the title (market-reaction spec §5), so no filter changes what a row inherits.

    USD only (spec D2): country NULL rows are non-USD or unattributed prints that reuse US titles (e.g.
    an 01:30Z "CPI m/m"); left in, they would add bogus rows and pollute the US scale history.
    """
    raw = dash_conn.execute(
        "SELECT * FROM event_history WHERE country = 'USD' "
        "ORDER BY event_time_utc, event_title"   # UNIQUE(title, time): no duplicates
    ).fetchall()
    title_tags = title_tag_counts((r["event_title"], _own_impact(r)) for r in raw)

    brent_series = _LazySeries(brent_series_fn)
    history: dict[str, list[float]] = {}
    outcomes: dict[str, list[int]] = {}      # earlier prints vs forecast per title: the odds' base rate
    out: list[StatsRow] = []
    for r in raw:
        title = r["event_title"]
        try:
            when = _parse_time(r["event_time_utc"])
        except (TypeError, ValueError):
            logger.warning("stats: skipping %s with unreadable time %r", title, r["event_time_utc"])
            continue
        try:
            row = _build_one(bt_conn, r, title, when, list(history.get(title, [])), brent_series)
        except Exception:  # noqa: BLE001 -- one bad row must not break the tab
            logger.warning("stats row failed for %s %s", title, when, exc_info=True)
            row = _not_scoreable(r, title, when)
        if row.status != "not_scoreable":
            try:
                row = replace(row, odds=_odds_reading(bt_conn, row, outcomes.get(title, [])))
            except Exception:  # noqa: BLE001 -- odds are display only and must not cost the row its calls
                logger.warning("stats: odds lookup failed for %s %s", title, when, exc_info=True)
        own = _own_impact(r)
        info = impact_info(own, title_tags.get(title, {}))
        out.append(replace(row, impact=own, impact_effective=info["effective"],
                           impact_inferred=info["inferred"], impact_bucket=info["bucket"]))
        # Added only after this row is built, so the scale never sees its own (or a later) surprise.
        f, a = parse_number(r["forecast"]), parse_number(r["actual"])
        if f is not None and a is not None:
            history.setdefault(title, []).append(abs(a - f))
            outcomes.setdefault(title, []).append(_outcome(title, a, f, tolerance(r["forecast"])))

    def keep(row: StatsRow) -> bool:
        return ((year is None or row.event_time_utc.year == year)
                and (month is None or row.event_time_utc.month == month)
                and (event_title is None or row.event_title == event_title)
                and (impacts is None or row.impact_bucket in impacts))
    return [row for row in out if keep(row)]


def _own_impact(r: sqlite3.Row) -> Optional[str]:
    """The row's own impact tag, None when untagged (empty text counts as untagged)."""
    return r["impact"] or None


def _not_scoreable(r: sqlite3.Row, title: str, when: dt.datetime) -> StatsRow:
    return StatsRow(title, when, r["forecast"], r["actual"], None, None, None, "not_scoreable",
                    False, None, None, None, None, when < NEWS_START_UTC, RowDetail(forecast_text=r["forecast"]))


def _build_one(bt_conn: sqlite3.Connection, r: sqlite3.Row, title: str, when: dt.datetime,
               prior: list[float], brent_series: Optional[Callable[[], Optional[list]]] = None) -> StatsRow:
    forecast, actual = parse_number(r["forecast"]), parse_number(r["actual"])
    tol = tolerance(r["forecast"])
    if forecast is None or tol is None:
        return _not_scoreable(r, title, when)
    status = "pending" if actual is None else "scored"
    pre_news = when < NEWS_START_UTC
    release_iso = when.isoformat()      # already UTC, so "+00:00" like every stored stamp

    # Tier 1: the scored nowcast snapshot for the CPI family, else a hand-logged direction call.
    tier1: Optional[MethodCall] = None
    tier1_tracked = False
    nowcast_as_of = None
    nowcast_value: Optional[float] = None
    brent: Optional[dict] = None
    hand_logged: Optional[dict] = None
    tier1_tier: Optional[str] = None
    s1 = None
    snapshot = get_scored_nowcast_snapshot(bt_conn, title, when) if title in NOWCAST_EVENTS else None
    if snapshot is not None:
        nowcast_value = snapshot["nowcast_value"]
        s1 = tier1_surprise(nowcast_value, forecast)
        nowcast_as_of = snapshot["as_of_utc"]
        if brent_series is not None:
            try:
                brent = _brent_detail(brent_series(), _parse_time(nowcast_as_of), when)
            except Exception:  # noqa: BLE001 -- a malformed series degrades only the Brent line
                logger.warning("stats: Brent detail failed for %s %s", title, when, exc_info=True)
                brent = None
        tier1 = _call(nowcast_value, s1, forecast, tol, actual, title, kind=snapshot["kind"])
        tier1_tracked = True
        tier1_tier = TIER1_FORMULA          # the snapshot is the Cleveland formula input
    else:
        logged = _hand_logged_tier1_before(bt_conn, title, release_iso)
        if logged is not None:
            direction = logged["predicted_direction"]
            # 'neutral' is NO call (backtest_store tier1_comparisons convention), never an 'in line' call;
            # so is any direction without a surprise map. side None -> verdict None -> not scored.
            # B12: a Kalshi row is read back with the sign it was written with (MARKET_SERIES), not the shared
            # map, which leaves out Federal Funds Rate and Advance GDP q/q (adding them there would switch on
            # News calls under Ruling 3). Every other row keeps the shared map.
            row_sign = _market_implied_sign(title, logged["source"])
            logged_side: Optional[int] = None
            if direction in ("bullish", "bearish"):
                implied = _implied_surprise_direction(title, NEWS_INSTRUMENT, direction, surprise_direction=row_sign)
                logged_side = {"higher": 1, "lower": -1}.get(implied)
            tier1 = _call(None, None, forecast, tol, actual, title, note="hand-logged", explicit_side=logged_side,
                          surprise_direction=row_sign)
            hand_logged = {"value": logged["value"], "confidence": logged["confidence"], "source": logged["source"]}
            tier1_tracked = True
            tier1_tier = tier1_row_tier(logged["source"], logged["value"], title)   # B12/T6: a FedWatch citation -> market_implied, unless the registry makes the title judgment
            implied, direction_word = _market_reading(tier1_tier, logged, logged_side)
            tier1 = replace(tier1, implied=implied, direction_word=direction_word)
        else:
            tier1_tracked = title in NOWCAST_EVENTS      # tracked but no snapshot yet: row shows no call

    # News: rule R3 lean (print call first, accumulator fallback). B9 ST1: the side comes from the pre-registered
    # rule alone (sign of the lean when |lean| >= 0.2, else no call; never 'in line'); the number is still only
    # forecast + lean x the prior-only median scale, drawn when a scale exists and never used for the side.
    print_row = _print_call_before(bt_conn, title, release_iso)
    acc_row = _accumulator_call_before(bt_conn, title, release_iso)
    lean = news_lean(
        title,
        None if print_row is None else print_row["predicted_vs_forecast"],
        None if print_row is None else print_row["confidence"],
        None if acc_row is None else acc_row["direction"],
        None if acc_row is None else acc_row["probability"],
    )
    scale = news_scale(prior)
    if title not in EVENT_SURPRISE_DIRECTION:
        # Ruling 3: an unmapped title never gets a news call. news_lean's print-call branch does not check
        # the map, so it is enforced here; the lean is cleared too, so Combined treats it as news missing.
        lean = None
    sn = news_surprise(lean, scale)
    news: Optional[MethodCall] = None
    news_call: Optional[str] = None
    news_no_call_reason: Optional[str] = None
    n_signal = _signal_article_count(bt_conn, acc_row)
    if lean is not None:
        decision = news_call_decision(lean, n_signal)
        nside = decision.side
        news_no_call_reason = decision.reason
        news = _call(None if sn is None else forecast + sn, sn, forecast, tol, actual, title,
                     note="scaled" if sn is not None else "unsized", explicit_side=nside, side_fixed=True)
        news_call = {1: "higher", -1: "lower", None: "no_call"}[nside]

    agreement = agreement_for(None if tier1 is None else tier1.side, None if news is None else news.side)

    # Combined: 70/30 blend; Tier 1 only (flagged news_missing) when there is no news; n/a without Tier 1.
    # It carries the Tier 1 snapshot's kind, so the scoreboard keeps live and reconstructed apart.
    combined = None
    blended = combine(s1, sn)
    if blended is not None:
        combined = _call(forecast + blended.surprise, blended.surprise, forecast, tol, actual, title,
                         note="news_missing" if blended.news_missing else None,
                         kind=None if tier1 is None else tier1.kind)

    detail = RowDetail(
        forecast_text=r["forecast"], nowcast_value=nowcast_value, nowcast_as_of_utc=nowcast_as_of,
        tier1_surprise=s1, news_lean=lean, news_scale=scale, news_surprise=sn,
        combined_surprise=None if blended is None else blended.surprise,
        news_article_count=n_signal, hand_logged=hand_logged, brent=brent,
    )
    return StatsRow(title, when, r["forecast"], r["actual"], forecast, actual, tol, status,
                    tier1_tracked, tier1, news, combined, nowcast_as_of, pre_news, detail,
                    agreement=agreement, tier1_tier=tier1_tier, news_call=news_call,
                    news_no_call_reason=news_no_call_reason, news_low_trust=news_low_trust(title))


# --- payloads ---------------------------------------------------------------------------------

def _unit(rows: list[StatsRow]) -> str:
    """First non-digit trailing character of a numeric forecast: '0.3%' -> '%', '89K' -> 'K' ('N/A' skipped)."""
    for row in rows:
        if parse_number(row.forecast_text) is None:
            continue
        text = row.forecast_text.strip()
        if not text[-1].isdigit():
            return text[-1]
    return ""


def build_chart(rows: list[StatsRow], method: str) -> dict:
    """
    One point per scoreable occurrence; a month with no call has predicted/verdict None (a gap, not 0).
    `label` is the x-axis text: 'YYYY-MM' when every month has at most one point, otherwise 'YYYY-MM-DD'
    on every point (weekly titles such as Unemployment Claims would otherwise repeat a month label).
    A market-implied Tier 1 call plots its implied number; only MethodCall.implied of a Tier 1 call is ever set.
    """
    if method not in METHODS:
        raise ValueError(f"method must be one of {METHODS}")
    points = []
    for row in rows:
        if row.status == "not_scoreable":
            continue
        call = getattr(row, method)
        points.append({
            "month": row.event_time_utc.strftime("%Y-%m"), "event_time_utc": row.event_time_utc.isoformat(),
            "forecast": row.forecast, "actual": row.actual,
            "predicted": None if call is None else (call.implied if call.predicted is None else call.predicted),
            "verdict": None if call is None else call.verdict,
        })
    months = [p["month"] for p in points]
    label_format = "%Y-%m" if len(months) == len(set(months)) else "%Y-%m-%d"
    for point in points:
        point["label"] = dt.datetime.fromisoformat(point["event_time_utc"]).strftime(label_format)
    return {"method": method, "unit": _unit(rows), "points": points}


def _actual_side(row: StatsRow) -> Optional[int]:
    """Which way the release actually came in versus the forecast (+1 higher, -1 lower, 0 in line); None if unknown."""
    if row.actual is None or row.forecast is None or row.tol is None:
        return None
    return side(row.actual, row.forecast, row.tol)


def _rate(scored: int, right: int) -> dict:
    """A count pair plus its accuracy; the percentage stays hidden under MIN_SCORED_FOR_PERCENT, the counts never are."""
    shown = scored >= MIN_SCORED_FOR_PERCENT
    return {"scored": scored, "right": right,
            "accuracy": (right / scored) if shown else None, "accuracy_shown": shown}


def build_odds_score(rows: list[StatsRow]) -> dict:
    """
    The market odds' own line: mean Brier score of the graded prints beside the base rate's on the same prints
    (lower is better). Both stay None under MIN_SCORED_FOR_PERCENT prints; the counts are always served.
    """
    graded = [row.odds for row in rows if row.odds is not None and row.odds.brier is not None]
    shown = len(graded) >= MIN_SCORED_FOR_PERCENT

    def ungraded(reason: str) -> int:
        return sum(1 for row in rows if row.odds is not None and row.odds.ungraded == reason)

    return {
        "prints": len(graded), "min_prints": MIN_SCORED_FOR_PERCENT, "shown": shown,
        "brier": sum(o.brier for o in graded) / len(graded) if shown else None,
        "base_brier": sum(o.base_brier for o in graded) / len(graded) if shown else None,
        "one_sided": ungraded("one_sided"), "forecast_changed": ungraded("forecast_changed"),
    }


def build_scoreboard(rows: list[StatsRow]) -> dict:
    """
    Per method: calls with a verdict, how many were right, accuracy (hidden under MIN_SCORED_FOR_PERCENT)
    and mean miss. A news_missing Combined call counts for Combined (it is the Tier 1 call); News counts
    only rows where a news call exists, since a row without one has news = None.

    The spec keeps populations apart, so each method also carries `by_kind` (live vs reconstructed, from
    MethodCall.kind; None counts as live) and Combined carries `with_news` (rows that really blended news,
    i.e. note != 'news_missing'). The percentage threshold still applies to the total.

    Mean miss is only reported when every scored call belongs to ONE event title: titles carry their own
    units (% vs K), so averaging across them is meaningless. Counts and accuracy are still reported.

    B9 ST2 (honest baselines, each with n, % hidden under 20), over the SAME graded calls as above:
    `directional` is accuracy on releases whose actual came in higher or lower (in-line actuals left out);
    top-level `in_line_baseline[name]` is how often an "always in line" guess would have been right on that
    method's graded releases; `methods.news.no_call` counts scored releases where News abstained, split into
    `no_call_weak_lean` (|lean| under the pre-registered threshold) and `no_call_floor` (fewer signal-bearing
    articles than the evidence floor). An abstention is never graded, so it is in none of the other counts.
    """
    methods = {}
    in_line_baseline = {}
    for name in METHODS:
        scored = right = 0
        by_kind = {"live": {"scored": 0, "right": 0}, "reconstructed": {"scored": 0, "right": 0}}
        with_news = {"scored": 0, "right": 0}
        misses: list[float] = []
        titles: set[str] = set()
        dir_scored = dir_right = base_right = 0
        for row in rows:
            call = getattr(row, name)
            if call is None or call.verdict is None:
                continue
            is_right = call.verdict == "right"
            scored += 1
            right += is_right
            bucket = by_kind["reconstructed" if call.kind == "reconstructed" else "live"]
            bucket["scored"] += 1
            bucket["right"] += is_right
            if call.note != "news_missing":
                with_news["scored"] += 1
                with_news["right"] += is_right
            a_side = _actual_side(row)
            if a_side == 0:
                base_right += 1
            elif a_side is not None:
                dir_scored += 1
                dir_right += is_right
            titles.add(row.event_title)
            if call.miss is not None:
                misses.append(call.miss)
        shown = scored >= MIN_SCORED_FOR_PERCENT
        one_title = len(titles) == 1
        methods[name] = {
            "scored": scored, "right": right,
            "accuracy": (right / scored) if shown else None, "accuracy_shown": shown,
            "mean_miss": (sum(misses) / len(misses)) if misses and one_title else None,
            "by_kind": by_kind,
            "directional": _rate(dir_scored, dir_right),
        }
        in_line_baseline[name] = _rate(scored, base_right)
        if name == "combined":
            methods[name]["with_news"] = with_news
    abstained = [r for r in rows if r.status == "scored" and r.news is not None and r.news.side is None]
    floor = sum(1 for r in abstained if str(r.news_no_call_reason or "").startswith("too few"))
    methods["news"]["no_call"] = len(abstained)
    methods["news"]["no_call_floor"] = floor                       # abstained on the evidence floor (FIX A3)
    methods["news"]["no_call_weak_lean"] = len(abstained) - floor  # abstained on |lean| under the threshold
    return {"methods": methods, "min_for_percent": MIN_SCORED_FOR_PERCENT, "in_line_baseline": in_line_baseline,
            "odds": build_odds_score(rows)}
