"""
Background accumulator for the article-based backtest log — periodically
checks the calendar for high-impact USD events, and for tracked
instruments, runs the REAL article-based scoring pipeline
(scoring/probability_engine.py, not the essence-only dashboard path) and
persists each prediction to scoring/backtest_store.py's log — a genuine,
growing record of real predictions made blind, before the event, to be
confirmed against real outcomes later via scripts/confirm_backtest_outcomes.py.

Also blends in structured precursor data: already-released leading
indicators (e.g. initial claims before NFP — see config.settings'
EVENT_INFLUENCE_LINKS and scoring.probability_engine.get_precursor_events_for())
get passed into score_bundle() alongside article sentiment, read from the
dashboard's persisted event_history — unaffected by any high-impact-only
filter, since precursors are typically Medium impact. Not every event has
a configured precursor, and a precursor with nothing released yet in the
target's pre-event window contributes nothing — both are normal, not a bug.

Deliberately NOT wired into webapp/ — the dashboard is essence-only by
design (no article fetching at all); this accumulator is article-based
and a distinct concern, run as its own standalone process.

CHECKS every instrument for every active (pre-event-window) event on
EVERY cycle — no separate per-pair check budget. Cadence is governed
entirely by the accumulator's own outer loop
(compute_accumulator_interval_seconds, below — its OWN tiers, decoupled
from webapp.scheduler's, see that function for why): hourly baseline once
an event enters its pre-event window, tighter (15min) the day of the
event, tightest (5min) in the final hour. A rolling-24h budget of runs
(DAILY_CHECK_BUDGET_THRESHOLD; see _RunCheck) throttles the hourly/day-of-event
tiers back to a 1-hour floor when runs get too frequent; it limits run
frequency, not Alpha Vantage credits. The final-hour tier is always exempt.
An event more than POST_RELEASE_GRACE_MINUTES past its release sets no tier
at all (2026-12-15). A calendar fetch refused by FF's shared cooldown (or any
other fetch failure) runs on the last good download by ANY process if it is at
most CALENDAR_CACHE_MAX_AGE_SECONDS old, so the 5-minute final tier actually runs.
Whether a check actually gets WRITTEN to scoring/backtest_store.py's log
is a completely separate decision, gated purely by _is_material_change()
— a direction flip (contradicts), or a same-direction move of at least
MATERIAL_CHANGE_THRESHOLD_PROBABILITY (a stronger indication). Supporting
articles that just reinforce the existing read are checked, scored, and
discarded without a write — "current sentiment is the truth until
articles are found to contradict or change it," per explicit product
decision.

**Revised 2026-08-11 (twice)**: first to check every cycle instead of
just twice total per pair — the original design meant a genuine news
shift building over most of a multi-day pre-event window was never
picked up (observed live: CPI predictions sat unchanged with an
identical scored_at_utc for a full 24 hours). Then to add the hourly/
day-of-event/budget-fallback tiering above, once "check every cycle"
alone proved too blunt a knob — the accumulator's own outer loop used to
just reuse webapp.scheduler's 12h/1h/5min tiers, which doesn't match
"hourly baseline, tighter the day of the event, protected from
exhausting the article-fetch budget" on its own.
"""
from __future__ import annotations

import datetime as dt
import threading
import time
from pathlib import Path
from typing import Optional

from config.settings import (
    KALSHI_DATE_TICKETED_SERIES_BY_EVENT_TITLE, KALSHI_RATE_DECISION_SERIES,
    KALSHI_SERIES_BY_EVENT_TITLE,
    MIN_OCCURRENCES_FOR_TREND_PRIOR, POST_RELEASE_GRACE_MINUTES, PRE_EVENT_WINDOW_HOURS,
    EVENT_SURPRISE_DIRECTION, ACCUMULATOR_MEDIUM_ALLOWLIST,
    THIN_SAMPLE_SIGNAL_THRESHOLD, EVENT_INFLUENCE_LINKS,
)
from data_layer.calendar_feed import (
    EconomicEvent, fetch_calendar, filter_relevant_events, events_in_pre_window,
    _parse_numeric, FetchCooldownError, get_last_successful_fetch_age_seconds, seconds_until_cooldown_retry,
    tick_of, load_shared_calendar, CALENDAR_CACHE_MAX_AGE_SECONDS,
)
from data_layer.event_context import build_event_news_bundle
from data_layer.rss_sources import build_all_preview_sources
from ops.state import touch_heartbeat
from data_layer.kalshi_feed import KalshiRead, get_market_read, get_market_read_by_date
from data_layer.macro_backdrop import get_macro_backdrop_read
from data_layer.cot_positioning import get_cot_positioning_read
from scoring.probability_engine import score_bundle, get_precursor_events_for
from scoring.print_direction import score_print_direction
from scoring.backtest_store import (
    get_connection, record_prediction, get_latest_prediction_for_occurrence, record_check, count_recent_checks,
    record_prediction_article_contributions,
    record_print_prediction_if_changed, record_kalshi_read_if_changed,
)
from webapp.store import get_connection as get_dashboard_connection, get_event_history, DB_PATH as DASHBOARD_DB_PATH
from webapp.trend import compute_trend_signal
from webapp.symbols import classify_symbol, UnrecognizedSymbolError

# A same-direction probability move smaller than this is "supporting" the
# current sentiment, not changing it — no write. 0.10 = 10 percentage
# points (e.g. stored BULLISH 65% -> new read BULLISH 71% is NOT material;
# BULLISH 65% -> BULLISH 76% IS). A direction flip is always material,
# regardless of this threshold — see _is_material_change().
MATERIAL_CHANGE_THRESHOLD_PROBABILITY = 0.10
# Used when a calendar fetch fails and there's no fresh event list to
# reason an adaptive interval from — same fallback pattern as
# webapp/scheduler.py's SCHEDULER_INTERVAL_SECONDS. 2026-12-15: an upper
# bound now; a cached calendar's own tier can shorten it (see
# run_accumulator_iteration).
ACCUMULATOR_FALLBACK_INTERVAL_SECONDS = 15 * 60

# 2026-12-15 (PPI day): the last good FF calendar, as (fetched-at UTC, all
# events). FF may be fetched only once per 600 s across every process
# (calendar_feed.MIN_FETCH_INTERVAL_SECONDS), but the final tier wakes every
# 300 s, so every other final-hour fetch raised FetchCooldownError and the
# run was dropped: 2-3 final-hour runs per release instead of ~12. A failed
# fetch now runs on the newer of this list and the shared copy of the last
# download by any process (calendar_feed.load_shared_calendar), while that is
# at most CALENDAR_CACHE_MAX_AGE_SECONDS (30 minutes) old. A last-minute FF
# reschedule can be missed for that long; any good fetch refreshes it at once.
_calendar_cache: Optional[tuple[dt.datetime, list[EconomicEvent]]] = None

# The accumulator's OWN polling cadence — deliberately decoupled from
# webapp.scheduler's adaptive interval, which answers "how urgent is the
# DASHBOARD's calendar polling," a different question from "how often
# should the accumulator re-check ARTICLES for an active event."
FAR_INTERVAL_SECONDS = 12 * 60 * 60      # nothing within any tracked event's pre-event window
HOURLY_INTERVAL_SECONDS = 60 * 60        # baseline once at least one event is active (within its pre-event window)
DAY_OF_EVENT_INTERVAL_SECONDS = 15 * 60  # tighter once an active event is within 24h
FINAL_INTERVAL_SECONDS = 5 * 60          # tightest, within the final hour (or post-release grace)

DAY_OF_EVENT_WINDOW_HOURS = 24
FINAL_WINDOW_HOURS = 1
# Moved to config/settings.py (2026-08-26) so data_layer.calendar_feed's
# events_in_pre_window() can share the exact same constant — it previously
# had no post-release grace period of its own, disagreeing with this
# interval logic's assumption that scoring would continue for
# POST_RELEASE_GRACE_MINUTES after a release. See that constant's comment
# in config/settings.py for the live bug this caused.

# Run-frequency budget: once DAILY_CHECK_BUDGET_THRESHOLD runs have happened in
# the last 24h, hourly/day-of-event checks run no closer together than
# BUDGET_FALLBACK_INTERVAL_SECONDS until the rolling window frees up again.
# Never applied to FINAL_INTERVAL_SECONDS — missing the check right before a
# release is worse than a little extra spend. The floor was 3 hours until
# 2026-12-15 (owner approved): the 15-minute tier spends 20 runs in 5 hours, so
# every release day sat in 3-hour gaps. At 1 hour it equals the hourly tier, so
# only the 15-minute tier is slowed. This is NOT a guard on Alpha Vantage's
# quota: check_log counts runs, not fetches (fix-five, 2026-11-06). The 20 was
# once sized as that 25/day quota less ~20%; the owner kept it.
DAILY_CHECK_BUDGET_THRESHOLD = 20
BUDGET_FALLBACK_INTERVAL_SECONDS = 60 * 60

# How many article contributions get attached to a recorded prediction as
# "why did this call change" context (2026-08-17) — see
# _build_top_contributions() and scoring.backtest_store.record_prediction()'s
# top_contributions param. Requested as "top 3 only".
# B6 (2026-10-22): the FULL article list (every included article with its weight,
# every guard-excluded one with its reason) now lives in the
# prediction_article_contributions table; top_contributions_json is unchanged
# because the History/Stats UI reads it.
TOP_CONTRIBUTIONS_LIMIT = 3


def _build_top_contributions(contributions: list, limit: int = TOP_CONTRIBUTIONS_LIMIT) -> list[dict]:
    """
    The `limit` article contributions with the largest weight share, for
    display context alongside a recorded prediction — "which articles
    actually drove this call." Ranked by combined_weight (trust x time
    decay), which is each article's real, already-computed share of the
    weighted vote — not re-derived or guessed here. weight_pct is that
    article's share of the TOTAL ARTICLE weight specifically (not the
    full aggregate including precursor/Kalshi/trend/macro-backdrop
    contributions — those are structured signals, not "articles", and
    this feature is scoped to "which article changed this call").

    Returns [] — never fabricated — when there are no article
    contributions at all, or their total weight is zero (e.g. every
    article scored exactly neutral, contributing nothing to weigh).
    `contributions` is expected to be ProbabilityResult.contributions
    (scoring/probability_engine.py's ArticleContribution list — already
    post redundancy-discount, R 2026-08-16), passed in rather than
    recomputed, so this stays a pure display-formatting step with no
    scoring logic of its own.
    """
    total_weight = sum(c.combined_weight for c in contributions)
    if total_weight <= 0:
        return []
    ranked = sorted(contributions, key=lambda c: c.combined_weight, reverse=True)[:limit]
    return [
        {
            "title": c.article.title,
            "url": c.article.url,
            "source": c.article.source,
            "published_utc": c.article.published_utc.isoformat(),
            "usd_sentiment": c.usd_sentiment,
            "weight_pct": round(c.combined_weight / total_weight * 100, 1),
        }
        for c in ranked
    ]


def _build_article_contribution_rows(contributions: list, excluded: list[tuple],
                                     same_incident: list = ()) -> list[dict]:
    """
    B6 (2026-10-22): one row dict per article behind a prediction, for
    scoring.backtest_store.record_prediction_article_contributions(). Included
    rows come from ProbabilityResult.contributions (post redundancy-discount),
    weight_pct being each article's share of the total article weight (same
    basis as _build_top_contributions); excluded rows come from
    EventNewsBundle.excluded as (article, reason) with the weight fields None.
    A redundancy-discounted article carries reason "redundancy_discount".

    B7 (2026-10-22): `same_incident` is ProbabilityResult.same_incident_excluded
    (re-coverage of an incident an earlier article already reported). Each is an
    excluded row with reason "same_incident"; its usd_sentiment is kept for
    audit (it was scored, just not counted), every weight field is None and
    it takes no share of weight_pct.
    """
    total_weight = sum(c.combined_weight for c in contributions)
    rows: list[dict] = []
    for c in contributions:
        rows.append({
            "title": c.article.title,
            "url": c.article.url or "",
            "source": c.article.source,
            "source_type": c.article.source_type,
            "published_utc": c.article.published_utc.isoformat(),
            "status": "included",
            "reason": "redundancy_discount" if getattr(c, "redundancy_discounted", False) else None,
            "usd_sentiment": c.usd_sentiment,
            "trust_weight": c.trust_weight,
            "time_weight": c.time_weight,
            "combined_weight": c.combined_weight,
            "weight_pct": round(c.combined_weight / total_weight * 100, 1) if total_weight > 0 else 0.0,
            "matched_terms": list(c.matched_terms),
        })
    for article, reason in excluded:
        rows.append({
            "title": article.title,
            "url": article.url or "",
            "source": article.source,
            "source_type": article.source_type,
            "published_utc": article.published_utc.isoformat(),
            "status": "excluded",
            "reason": reason,
            "usd_sentiment": None,
            "trust_weight": None,
            "time_weight": None,
            "combined_weight": None,
            "weight_pct": None,
            "matched_terms": [],
        })
    for c in same_incident:
        rows.append({
            "title": c.article.title,
            "url": c.article.url or "",
            "source": c.article.source,
            "source_type": c.article.source_type,
            "published_utc": c.article.published_utc.isoformat(),
            "status": "excluded",
            "reason": "same_incident",
            "usd_sentiment": c.usd_sentiment,
            "trust_weight": None,
            "time_weight": None,
            "combined_weight": None,
            "weight_pct": None,
            "matched_terms": [],
        })
    return rows


def _build_confidence_multipliers(result) -> dict:
    """
    Which of ProbabilityResult's confidence-only modifiers fired on this
    exact call (2026-09-11, P2 — fundamental-analysis-review-2026-09-11.md
    #9): without this, the next miss in one of these newer signal paths
    would be as undiagnosable as the August 2026 PPI miss was for
    top_contributions before THAT column existed (that miss's
    top_contributions_json was simply NULL — it predates the column). Only
    includes a key when there's something real to say — a None value
    (no macro backdrop data, not a risk_sentiment instrument, etc.) is
    the overwhelmingly common case and isn't worth a JSON key that's
    always null; a real True/False/True-flag is.
    """
    multipliers = {}
    if result.macro_backdrop_agrees is not None:
        multipliers["macro_backdrop_agrees"] = result.macro_backdrop_agrees
    if result.cot_crowding_flag:
        multipliers["cot_crowding_flag"] = True
    if result.equity_risk_agrees is not None:
        multipliers["equity_risk_agrees"] = result.equity_risk_agrees
    if result.oil_shock_flag:
        multipliers["oil_shock_flag"] = True
    if result.chain_conflict_flag:
        multipliers["chain_conflict_flag"] = True
    return multipliers


def _is_material_change(
    new_direction: str, new_probability: float, new_article_count: int,
    current_direction: str, current_probability: float, current_article_count: int,
) -> bool:
    """
    True if a freshly-scored read is different ENOUGH from the current
    latest recorded prediction to be worth writing a new snapshot for —
    "current sentiment is the truth until articles are found to contradict
    or change it." A direction flip (including into/out of neutral) is
    always material, regardless of magnitude — that's a contradiction of
    the current read, not a matter of degree. Within the same direction,
    only a move of at least MATERIAL_CHANGE_THRESHOLD_PROBABILITY counts —
    supporting articles that just reinforce the existing call add to its
    validity without triggering a rewrite.

    Also material: crossing THIN_SAMPLE_SIGNAL_THRESHOLD in article_count,
    regardless of direction/probability. Real, live-observed case
    (2026-08-17): "FOMC Meeting Minutes" read NEUTRAL 50% on 0 articles,
    then NEUTRAL 51% on 130 articles roughly a day later — the point
    estimate barely moved, but the evidentiary basis for that call went
    from "no real basis at all" to "genuinely covered," and the Dashboard
    kept showing "0 articles" long after real coverage existed because
    article_count alone was never part of this comparison. A read's
    confidence basis changing qualitatively is itself worth a new
    snapshot, even when the direction/probability stayed put.
    """
    if new_direction != current_direction:
        return True
    was_thin = current_article_count < THIN_SAMPLE_SIGNAL_THRESHOLD
    is_thin = new_article_count < THIN_SAMPLE_SIGNAL_THRESHOLD
    if was_thin != is_thin:
        return True
    # 1e-9 tolerance for float imprecision — e.g. 0.75 - 0.65 == 0.09999999999999998
    # in IEEE754, which would otherwise fail an exact-boundary >= comparison
    # for what's really a value AT the threshold.
    return abs(new_probability - current_probability) >= MATERIAL_CHANGE_THRESHOLD_PROBABILITY - 1e-9


def _read_trend_signal(event_title: str):
    """
    Reads webapp/store.py's event_history for this event title via a
    short-lived READ-ONLY connection to the dashboard's own DB — the
    accumulator writes nothing there, mirroring the existing reverse
    precedent (webapp/app.py already reads scoring/backtest_store.py's DB
    read-only for display). Returns None (fail open, never crashes the
    cycle) if the dashboard DB is unreachable OR if the read itself fails
    for any reason, or if fewer than MIN_OCCURRENCES_FOR_TREND_PRIOR
    confirmed occurrences exist yet —
    trusting a thin pattern enough to nudge a live prediction is a bigger
    claim than merely displaying it (see webapp/trend.py's own, looser
    MIN_CONFIRMED_ROWS_FOR_A_TREND=2 display-only gate for contrast).
    """
    conn = None
    try:
        conn = get_dashboard_connection(DASHBOARD_DB_PATH)
        rows = get_event_history(conn, event_title)
    except Exception as exc:  # noqa: BLE001 — ANY dashboard-DB failure (open OR read) must not crash the accumulator cycle
        print(f"[backtest_accumulator] WARNING: could not read dashboard event_history for {event_title}: {exc}")
        return None
    finally:
        if conn is not None:
            conn.close()

    confirmed = [r for r in rows if r.surprise_direction is not None]
    if len(confirmed) < MIN_OCCURRENCES_FOR_TREND_PRIOR:
        return None
    return compute_trend_signal(confirmed)


def _read_precursor_events(event: EconomicEvent) -> list[EconomicEvent]:
    """
    Reads config.settings.EVENT_INFLUENCE_LINKS-linked precursor events
    for `event` via a short-lived READ-ONLY connection to the dashboard's
    own DB — same pattern and same fail-open contract as
    _read_trend_signal() above. Replaces the old in-memory-calendar
    precursor lookup (removed from data_layer/calendar_feed.py), which
    searched the CURRENT WEEK's in-memory calendar fetch instead of the
    persisted event_history table.
    """
    conn = None
    try:
        conn = get_dashboard_connection(DASHBOARD_DB_PATH)
        return get_precursor_events_for(event.title, event.event_time_utc, conn)
    except Exception as exc:  # noqa: BLE001 — ANY dashboard-DB failure (open OR read) must not crash the accumulator cycle
        print(f"[backtest_accumulator] WARNING: could not read precursor events for {event.title}: {exc}")
        return []
    finally:
        if conn is not None:
            conn.close()


def _shift_back_one_month(d: dt.date) -> dt.date:
    """
    Kalshi's month-only-ticker series (CPI, PPI, NFP, ADP, unemployment
    rate, ISM PMI, PCE, retail sales, challenger job cuts, and their
    y/y and core variants) ticket the DATA/REFERENCE month, not the
    release month — confirmed live: the market titled "CPI in July"
    (ticker KXCPI-26JUL) is the market for the report that RELEASES in
    mid-August, one month later. Forex Factory's event_time_utc is the
    release date, so this shifts it back one month before building the
    expected Kalshi ticker suffix. Handles year rollover (January -> prior December).
    """
    if d.month == 1:
        return d.replace(year=d.year - 1, month=12, day=1)
    return d.replace(month=d.month - 1, day=1)


# Fed funds target moves in 25 bp steps: the in-line band of a KXFED read is one step wide,
# not the forecast's printed precision ("3.75%" would otherwise give a 0.01 band).
FED_RATE_STEP = 0.25


def _read_kalshi_signal(event: EconomicEvent) -> tuple[Optional[KalshiRead], Optional[str]]:
    """
    Looks up event.title in three mutually-exclusive dicts, in order:
    KALSHI_SERIES_BY_EVENT_TITLE (month-ticketed numeric events),
    KALSHI_DATE_TICKETED_SERIES_BY_EVENT_TITLE (date-ticketed numeric
    events — R4, docs/fundamental-analysis-swot-2026-08-14.md), then
    KALSHI_RATE_DECISION_SERIES (FOMC/Federal Funds Rate — also
    month-ticketed, see that constant's comment in config.settings for
    the live-verification that corrected its prior "date-ticketed"
    misclassification). Returns (kalshi_read, resolved_direction_value):

    - Numeric event (either ticketing style): resolved_direction_value is
      EVENT_SURPRISE_DIRECTION[event.title] verbatim ('higher_bullish' or
      'higher_bearish') — the standard convention every other structured
      contribution in this module already uses.
    - FOMC/Federal Funds Rate: resolved_direction_value is always
      'higher_bullish' — a HIGHER Fed funds rate is unambiguously
      USD-bullish, the same sign the numeric convention already encodes,
      so this reuses that convention rather than introducing a second
      one. (RATE_DECISION_DIRECTION itself, mapping a decision WORD like
      'hike'/'cut' to a sentiment, isn't used here — Kalshi's KXFED
      market already answers "will the rate be higher than X," the same
      shape as every numeric market, so the decision-word mapping isn't
      needed for this blend; it exists in config.settings for any future
      caller that has a decision word instead of a market read.)

    Returns (None, None) — never crashes the cycle — if no series
    mapping matches this title, the forecast (or, for the FOMC branch,
    forecast/previous fallback) can't be parsed to a strike target, or
    the market fetch fails for any reason.
    """
    month_series_ticker = KALSHI_SERIES_BY_EVENT_TITLE.get(event.title)
    if month_series_ticker is not None:
        surprise_direction_value = EVENT_SURPRISE_DIRECTION.get(event.title)
        if surprise_direction_value is None:
            return None, None
        target_strike = _parse_numeric(event.forecast)
        if target_strike is None:
            return None, None
        # Month-only-ticker series (this branch only — see
        # _shift_back_one_month()'s docstring): Kalshi tickets the
        # data/reference month, one month BEHIND the Forex Factory release
        # date, so the raw release date must be shifted back before it's
        # used to build the expected ticker suffix.
        tick = tick_of(event.forecast)
        if tick is None:
            return None, None
        event_month = _shift_back_one_month(event.event_time_utc.date())
        try:
            read = get_market_read(month_series_ticker, event_month, target_strike, tick)
        except Exception as exc:  # noqa: BLE001 — a failed Kalshi fetch must not crash the accumulator cycle
            print(f"[backtest_accumulator] WARNING: Kalshi fetch failed for {event.title}: {exc}")
            return None, None
        if read is None:
            return None, None
        return read, surprise_direction_value

    date_series_ticker = KALSHI_DATE_TICKETED_SERIES_BY_EVENT_TITLE.get(event.title)
    if date_series_ticker is not None:
        surprise_direction_value = EVENT_SURPRISE_DIRECTION.get(event.title)
        if surprise_direction_value is None:
            return None, None
        target_strike = _parse_numeric(event.forecast)
        tick = tick_of(event.forecast)
        if target_strike is None or tick is None:
            return None, None
        try:
            read = get_market_read_by_date(date_series_ticker, event.event_time_utc.date(), target_strike, tick)
        except Exception as exc:  # noqa: BLE001 — a failed Kalshi fetch must not crash the accumulator cycle
            print(f"[backtest_accumulator] WARNING: Kalshi date-ticketed fetch failed for {event.title}: {exc}")
            return None, None
        if read is None:
            return None, None
        return read, surprise_direction_value

    rate_series_ticker = KALSHI_RATE_DECISION_SERIES.get(event.title)
    if rate_series_ticker is not None:
        surprise_direction_value = "higher_bullish"
        # A HOLD-expected FOMC meeting sometimes carries the current rate
        # only in `previous`, not `forecast`, on Forex Factory — fall back
        # so this branch isn't dead every time forecast is blank.
        target_strike = _parse_numeric(event.forecast)
        if target_strike is None:
            target_strike = _parse_numeric(event.previous)
        if target_strike is None:
            return None, None
        try:
            # Rates move in 25 bp steps, so "below the forecast" means at least one step lower.
            read = get_market_read(rate_series_ticker, event.event_time_utc.date(), target_strike, FED_RATE_STEP)
        except Exception as exc:  # noqa: BLE001 — a failed Kalshi fetch must not crash the accumulator cycle
            print(f"[backtest_accumulator] WARNING: Kalshi fetch failed for {event.title}: {exc}")
            return None, None
        if read is None:
            return None, None
        return read, surprise_direction_value

    return None, None


# Shortest sleep on the way to a final window, in seconds. Only reached when the
# window opens within this long; stops the loop spinning in those last moments.
MIN_WAKE_INTERVAL_SECONDS = 60


def _seconds_until_next_final_window(events: list, now: dt.datetime) -> Optional[float]:
    """
    Seconds until the soonest final window that has yet to open among the
    unresolved events, or None if there is none. A resolved event needs no
    wake-up, and one whose window is already open or long past has no start
    ahead of it (compute_accumulator_interval_seconds() handles an open window
    itself).
    """
    window = dt.timedelta(hours=FINAL_WINDOW_HOURS)
    waits = [(event.event_time_utc - window - now).total_seconds() for event in events if not event.actual]
    return min((wait for wait in waits if wait > 0), default=None)


def compute_accumulator_interval_seconds(
    events: Optional[list],
    now: Optional[dt.datetime] = None,
    recent_check_count: int = 0,
) -> int:
    """
    The accumulator's own polling cadence — how often its outer loop wakes
    up to run a cycle (which checks every tracked instrument for every
    active event that cycle, per the module docstring). `recent_check_count`
    is the rolling-24h check count from scoring.backtest_store.count_recent_checks() —
    see DAILY_CHECK_BUDGET_THRESHOLD above for how it throttles the result.
    Whatever the tier, the loop wakes no later than the start of the next
    unresolved event's final window, so no sleep can carry it past a release
    (2026-11-06: the 3-hour back-off of the time, at 10:36 UTC, slept through a 13:30 UTC print).
    """
    if not events:
        return FAR_INTERVAL_SECONDS

    now = now or dt.datetime.now(dt.timezone.utc)
    tightest = FAR_INTERVAL_SECONDS
    for event in events:
        if event.actual:
            continue  # already resolved — doesn't need tight polling anymore
        hours_until = (event.event_time_utc - now).total_seconds() / 3600.0
        if hours_until < -POST_RELEASE_GRACE_MINUTES / 60.0:
            # 2026-12-15: past its grace window, events_in_pre_window() never
            # scores it again. FF's feed never carries an actual, so the skip
            # above never fired and every past event of the week pinned the
            # 15-minute tier until Sunday's rollover.
            continue
        if -POST_RELEASE_GRACE_MINUTES / 60.0 <= hours_until <= FINAL_WINDOW_HOURS:
            return FINAL_INTERVAL_SECONDS  # tightest possible, always exempt from the budget fallback below
        if hours_until <= DAY_OF_EVENT_WINDOW_HOURS:
            tightest = min(tightest, DAY_OF_EVENT_INTERVAL_SECONDS)
        elif hours_until <= PRE_EVENT_WINDOW_HOURS:
            tightest = min(tightest, HOURLY_INTERVAL_SECONDS)

    if tightest in (DAY_OF_EVENT_INTERVAL_SECONDS, HOURLY_INTERVAL_SECONDS) and recent_check_count >= DAILY_CHECK_BUDGET_THRESHOLD:
        tightest = max(tightest, BUDGET_FALLBACK_INTERVAL_SECONDS)

    wait = _seconds_until_next_final_window(events, now)
    if wait is not None:
        tightest = min(tightest, max(int(wait), MIN_WAKE_INTERVAL_SECONDS))
    return tightest


class _RunCheck:
    """
    The one check_log row of an accumulator run. mark() writes it the first time
    an article fetch succeeds and is a no-op after that, so a run counts once
    however many events it covers (it used to count once per event, which took 4
    active events to the budget threshold in 5 runs), and a run with no successful
    fetch counts nothing, same as before. Written on the first success rather than
    at the end of the run so that a run dying part-way still counts.
    """

    def __init__(self, conn, now: dt.datetime) -> None:
        self._conn = conn
        self._now = now
        self._recorded = False

    def mark(self) -> None:
        if not self._recorded:
            record_check(self._conn, self._now)
            self._recorded = True


def score_and_record_event(
    conn,
    event: EconomicEvent,
    all_events: list[EconomicEvent],
    instruments: list[str],
    sources,
    now: Optional[dt.datetime] = None,
    macro_backdrop=None,  # MacroBackdropRead | None — duck-typed, see scoring/probability_engine.py's _check_macro_backdrop()/_check_equity_risk_sentiment()/_check_oil_shock()
    cot_positioning=None,  # CotPositioningRead | None — duck-typed, see scoring/probability_engine.py's _check_cot_crowding()
    run_check: Optional[_RunCheck] = None,
) -> dict:
    """
    Runs the FULL article-based scoring pipeline for ONE event, across
    every instrument in `instruments` — real article fetch, precursors,
    print call, trend signal, Kalshi read, macro-backdrop cross-check,
    score_bundle() per instrument — recording a new scoring/backtest_store
    row ONLY on a material change (_is_material_change()), same "current
    sentiment is the truth until articles are found to contradict or
    change it" rule the normal windowed cycle already follows. This is
    the shared body extracted from run_accumulator_cycle()'s per-event
    loop (2026-08-16) so a manual once-off check
    (scripts/run_manual_sentiment_check.py) for an event NOT yet in its
    automatic pre-event window can reuse the exact same real pipeline and
    persistence semantics, rather than a parallel/duplicated
    implementation.

    `sources` is passed in (not built here) so a caller scoring multiple
    events in one process only builds the RSS/API source list once — same
    reasoning run_accumulator_cycle()'s own lazy `sources` build already
    used. `macro_backdrop` is passed in for the same reason (R5,
    docs/fundamental-analysis-swot-2026-08-14.md) — it's a USD-level read,
    not event-specific, so a caller scoring multiple events in one cycle
    should fetch it once, not once per event.

    `cot_positioning` is passed in for the same reason as `macro_backdrop`
    — it's a USD-level positioning read (weekly CFTC data, not
    event-specific), so a caller scoring multiple events in one cycle
    should fetch it once, not once per event.

    `run_check` is the caller's run-wide _RunCheck. A caller that omits it
    (scripts/run_manual_sentiment_check.py, one event per process) is its own
    run and logs its own check.

    Returns {instrument: ProbabilityResult} for instruments that were
    actually scored (a failed article fetch for the whole event, or a
    per-instrument scoring exception, is logged and simply absent from
    the returned dict — never crashes the caller).
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    results: dict = {}

    # Hindsight guard (2026-12-15): a prediction exists only if scored strictly
    # before the release. events_in_pre_window() keeps an event active for
    # POST_RELEASE_GRACE_MINUTES after it, and those reads were recorded with
    # the number already public (59 rows, e.g. PPI m/m 2026-11-13 at +21 min).
    # Returns before the fetch, so the print, Kalshi, prediction, evidence and
    # check writes are all skipped and no fetch budget is spent.
    if now >= event.event_time_utc:
        print(f"[backtest_accumulator] {event.title} released at {event.event_time_utc.isoformat()} — not scored after the release")
        return results

    try:
        bundle = build_event_news_bundle(event, sources, query="", mode="live")
    except Exception as exc:  # noqa: BLE001 — a failed fetch must not crash the caller
        print(f"[backtest_accumulator] WARNING: article fetch failed for {event.title}: {exc}")
        return results

    # Logged on a successful fetch only, once per run. Feeds
    # compute_accumulator_interval_seconds()'s budget-fallback check on the
    # NEXT cycle (see module docstring).
    (run_check or _RunCheck(conn, now)).mark()

    # Graph-driven (config.settings.EVENT_INFLUENCE_LINKS) precursor
    # lookup against the dashboard's persisted event_history — replaces
    # the old in-memory calendar search (removed from
    # data_layer/calendar_feed.py). `all_events` is still accepted as a
    # parameter for signature stability (scripts/run_manual_sentiment_check.py
    # still passes it) but is no longer used for precursor lookup.
    precursors = _read_precursor_events(event)
    if precursors:
        print(f"[backtest_accumulator] precursors for {event.title}: {[p.title for p in precursors]}")
    else:
        configured_count = len(EVENT_INFLUENCE_LINKS.get(event.title, []))
        if configured_count:
            print(f"[backtest_accumulator] no resolved in-window precursors for {event.title} ({configured_count} links configured — dashboard event_history may not have caught up)")
        else:
            print(f"[backtest_accumulator] no precursor links configured for {event.title}")

    print_call = score_print_direction(bundle)
    if print_call is not None:
        written = record_print_prediction_if_changed(conn, event.title, event.event_time_utc, print_call, now=now)
        if written:
            print(f"[backtest_accumulator] print call for {event.title}: {print_call.direction} ({print_call.confidence:.0%} confidence, {print_call.article_count} articles)")

    trend_signal = _read_trend_signal(event.title)
    if trend_signal is not None:
        print(f"[backtest_accumulator] trend signal for {event.title}: {trend_signal.direction} (strength {trend_signal.strength:.2f})")

    kalshi_read, kalshi_direction_value = _read_kalshi_signal(event)
    if kalshi_read is not None:
        record_kalshi_read_if_changed(conn, event.title, event.event_time_utc, kalshi_read, now=now)
        print(f"[backtest_accumulator] Kalshi read for {event.title}: {kalshi_read.implied_direction} ({kalshi_read.implied_probability:.0%} implied, {kalshi_read.open_interest:.0f} open interest)")

    for instrument in instruments:
        # An fx_cross instrument (no USD leg — webapp.symbols.classify_symbol()'s
        # usd_relationship=None case) has nothing to score against USD-based
        # news at all; score_bundle() itself refuses it with a ValueError
        # (2026-09-13), which the try/except below would silently swallow
        # anyway — skipped explicitly here instead, with a quiet one-line
        # note rather than a per-cycle "scoring failed" WARNING that would
        # misrepresent a deliberate, permanent skip as a transient error.
        try:
            symbol_class = classify_symbol(instrument)
        except UnrecognizedSymbolError as exc:
            print(f"[backtest_accumulator] WARNING: {instrument!r} is not a recognized symbol shape, skipping: {exc}")
            continue
        if symbol_class.usd_relationship is None:
            continue

        # Fetched BEFORE score_bundle() (not just for the material-change
        # check afterward, as before) so its direction can be passed in as
        # current_direction — enables score_bundle()'s direction hysteresis
        # (see _direction_for_score()), which is what actually stops a
        # flip-flopping read from ever reaching `result.direction` in the
        # first place, rather than filtering it out after the fact.
        # 2026-12-15: scoped to THIS occurrence. The title-wide lookup seeded and
        # gated a new month from last month's newest (often post-release) row, so
        # Core PPI m/m 2026-12-15 never got a row of its own. An occurrence's first
        # read now uses the plain threshold and is always recorded.
        latest = get_latest_prediction_for_occurrence(conn, event.title, instrument, event.event_time_utc)
        try:
            result = score_bundle(
                bundle, instrument, precursor_events=precursors,
                print_call=print_call, trend_signal=trend_signal,
                kalshi_read=kalshi_read, kalshi_direction_override=kalshi_direction_value,
                macro_backdrop=macro_backdrop,
                cot_positioning=cot_positioning,
                current_direction=latest.direction if latest is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 — one pair's failure must not stop the others
            print(f"[backtest_accumulator] WARNING: scoring failed for {instrument}/{event.title}: {exc}")
            continue

        results[instrument] = result
        if latest is not None and not _is_material_change(
            result.direction.value, result.probability, result.article_count,
            latest.direction, latest.probability, latest.article_count,
        ):
            print(
                f"[backtest_accumulator] checked {instrument} / {event.title}: "
                f"{result.summary()} — unchanged from current, not recorded"
            )
            continue

        prediction_id = record_prediction(
            conn, event.title, instrument, event.event_time_utc,
            result.probability, result.direction.value, result.confidence,
            result.article_count, result.contradiction_flag,
            top_contributions=_build_top_contributions(result.contributions),
            confidence_multipliers=_build_confidence_multipliers(result),
        )
        # B6 (2026-10-22): the full article evidence for this prediction. A failure here
        # must never lose the prediction row that was just committed.
        try:
            record_prediction_article_contributions(
                conn, prediction_id, event.title, event.event_time_utc, instrument,
                _build_article_contribution_rows(result.contributions, bundle.excluded, result.same_incident_excluded),
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[backtest_accumulator] WARNING: evidence write failed for {instrument}/{event.title}: {exc}")
        # B7 (2026-10-22): say when same-incident re-coverage was left out of this call.
        same_incident_count = len(result.same_incident_excluded)
        same_incident_note = f" (same_incident excluded: {same_incident_count})" if same_incident_count else ""
        print(f"[backtest_accumulator] recorded {instrument} / {event.title}: {result.summary()}{same_incident_note}")

    return results


def _usable_cached_calendar(
    now: dt.datetime, shared: Optional[tuple[dt.datetime, list[EconomicEvent]]],
) -> Optional[tuple[str, dt.datetime, list[EconomicEvent]]]:
    """
    (where from, fetched at, all events) of the newer of this process's cached calendar and `shared` (already
    age-checked by load_shared_calendar), or None when neither is at most CALENDAR_CACHE_MAX_AGE_SECONDS old.
    """
    cached = _calendar_cache
    if cached is not None and not 0 <= (now - cached[0]).total_seconds() <= CALENDAR_CACHE_MAX_AGE_SECONDS:
        cached = None
    if shared is not None and (cached is None or shared[0] > cached[0]):
        return "shared", *shared
    return None if cached is None else ("cached", *cached)


# 2026-12-15: after two restarts the cold-cache retries (a flat 15 minutes) landed inside the shared FF cooldown
# twice, and nothing was scored for 37 minutes. A refusal is not an outage, so it retries this long after the cooldown
# ends. Far shorter than webapp/scheduler.py's COOLDOWN_RETRY_PAD_SECONDS, so the accumulator gets that slot first.
# Since the shared calendar copy this is only reached when neither copy is usable (the other process's download
# failed, is still running, or could not be saved).
COOLDOWN_RETRY_PAD_SECONDS = 5
_refused_by_cooldown: bool = False  # the last skipped cycle was an FF cooldown refusal, not a failed request


def _fallback_interval_seconds() -> int:
    """Sleep after a skipped cycle: until the FF cooldown ends if that refused it (or briefly, while the other
    process may still be downloading), never later than the tier."""
    tier_seconds = _failed_fetch_interval_seconds()
    if not _refused_by_cooldown:
        return tier_seconds
    return min(tier_seconds, seconds_until_cooldown_retry(
        get_last_successful_fetch_age_seconds(), COOLDOWN_RETRY_PAD_SECONDS))


def _failed_fetch_interval_seconds() -> int:
    """
    Sleep after a failed cycle: the flat fallback, shortened to the tier the
    last cached calendar implies (any age; it only times the retry). A cold
    start inside a final window then retries in 5 minutes, not 15 (2026-12-15).
    """
    if _calendar_cache is None:
        return ACCUMULATOR_FALLBACK_INTERVAL_SECONDS
    events = filter_relevant_events(_calendar_cache[1], extra_titles=ACCUMULATOR_MEDIUM_ALLOWLIST)
    return min(ACCUMULATOR_FALLBACK_INTERVAL_SECONDS, compute_accumulator_interval_seconds(events))


def _set_alpha_vantage_freshness(sources: list, active: list, now: dt.datetime) -> None:
    """
    2026-12-15: Alpha Vantage serves a shared response for up to an hour (its
    25/day quota). While any active event is in its final hour before release,
    ask for one no older than FINAL_WINDOW_FRESH_SECONDS so the last pre-release
    runs see fresh articles; otherwise leave the TTL alone.
    """
    window = dt.timedelta(hours=FINAL_WINDOW_HOURS)
    near_release = any(now < event.event_time_utc <= now + window for event in active)
    # Matched by name, not imported: an extra import line here would shift the
    # line pointers tests/test_b8_deploy_doc.py pins in this file.
    for source in sources:
        if getattr(source, "name", None) == "alpha_vantage_news":
            source.fresh_within_s = type(source).FINAL_WINDOW_FRESH_SECONDS if near_release else None


def run_accumulator_cycle(
    instruments: list[str],
    db_path: Optional[Path] = None,
    now: Optional[dt.datetime] = None,
) -> Optional[list]:
    """
    Returns the fetched high-impact events on success (the caller uses
    this to pick the next adaptive poll interval), or None if the
    calendar fetch failed and neither this process's cached calendar nor the
    shared copy is usable (2026-12-15: see CALENDAR_CACHE_MAX_AGE_SECONDS).
    """
    global _calendar_cache, _refused_by_cooldown
    _refused_by_cooldown = False
    given_now = now  # None live: the shared copy may be stamped after this cycle's own `now`
    now = now or dt.datetime.now(dt.timezone.utc)
    conn = get_connection(db_path)
    try:
        try:
            all_events = fetch_calendar("thisweek")
            _calendar_cache = (now, all_events)
        except Exception as exc:  # noqa: BLE001 — a failed fetch must not crash the loop
            cached = _usable_cached_calendar(
                now, load_shared_calendar(CALENDAR_CACHE_MAX_AGE_SECONDS, now=given_now))
            if cached is None:
                # 2026-12-15 review: say plainly that this wake scored nothing (no
                # heartbeat either), and how stale the cache is, so a run of these
                # before a release is visible in the console, not only as a stale
                # article_accumulator heartbeat.
                if _calendar_cache is None:
                    cache_note = "no cached calendar"
                else:
                    cache_note = f"cached calendar is {(now - _calendar_cache[0]).total_seconds():.0f}s old"
                print(f"[backtest_accumulator] WARNING: calendar fetch failed ({exc}); {cache_note}, "
                      f"no usable shared copy (max {CALENDAR_CACHE_MAX_AGE_SECONDS}s) - cycle skipped, nothing scored")
                _refused_by_cooldown = isinstance(exc, FetchCooldownError)
                return None
            source, fetched_at, all_events = cached
            _calendar_cache = (fetched_at, all_events)
            print(f"[backtest_accumulator] calendar fetch skipped ({type(exc).__name__}); "
                  f"using {source} calendar from {max(0.0, (now - fetched_at).total_seconds()):.0f}s ago")

        # High-impact only (default), plus a curated allowlist of specific
        # Medium-impact titles worth the article-fetch budget (see
        # config.settings.ACCUMULATOR_MEDIUM_ALLOWLIST) — NOT a blanket
        # Medium+ threshold like the dashboard's free essence-only scoring,
        # which would dilute this pipeline's tuned signal budget.
        events = filter_relevant_events(all_events, extra_titles=ACCUMULATOR_MEDIUM_ALLOWLIST)
        active = events_in_pre_window(events, now_utc=now)

        sources = None  # lazily built, only if at least one event is actually active this cycle
        macro_backdrop = None
        macro_backdrop_fetched = False
        cot_positioning = None
        cot_positioning_fetched = False
        run_check = _RunCheck(conn, now)
        for event in active:
            # Every tracked instrument is checked for every active event on
            # every cycle — no per-pair check budget (see module docstring
            # for why, and the real fetch-volume cost of this). The article
            # bundle is still fetched at most once per EVENT, not once per
            # instrument — identical across instruments for a given event.
            if sources is None:
                sources = build_all_preview_sources()
                _set_alpha_vantage_freshness(sources, active, now)
            # R5: fetched once per CYCLE, not once per event — it's a
            # USD-level read (dollar index / real yields), not specific to
            # any one event, same "build once, reuse" reasoning as `sources`
            # above. macro_backdrop_fetched (not `macro_backdrop is None`)
            # is the actual gate — a real fetch that legitimately returns
            # None (e.g. FRED_API_KEY unset) must not retry every event.
            if not macro_backdrop_fetched:
                macro_backdrop = get_macro_backdrop_read()
                macro_backdrop_fetched = True
            # Same once-per-cycle reasoning as macro_backdrop above — COT
            # is weekly data, not event-specific.
            if not cot_positioning_fetched:
                cot_positioning = get_cot_positioning_read()
                cot_positioning_fetched = True
            score_and_record_event(
                conn, event, all_events, instruments, sources, now=now,
                macro_backdrop=macro_backdrop, cot_positioning=cot_positioning, run_check=run_check,
            )

        return events
    finally:
        conn.close()


def run_accumulator_iteration(instruments: list[str]) -> int:
    """One accumulator loop pass. Returns the seconds to sleep before the next one."""
    try:
        events = run_accumulator_cycle(instruments)
        if events is None:
            interval = _fallback_interval_seconds()
        else:
            touch_heartbeat("article_accumulator")  # ops health: a completed cycle (not a failed fetch)
            now = dt.datetime.now(dt.timezone.utc)
            conn = get_connection()
            try:
                recent_checks = count_recent_checks(conn, since=now - dt.timedelta(hours=24))
            finally:
                conn.close()
            interval = compute_accumulator_interval_seconds(events, now=now, recent_check_count=recent_checks)
            # The budget stretched this sleep only if it beats the same call with no
            # checks counted. Interval size can't tell: the final-window cap can cut a
            # back-off below the floor, and the far tier is above it with no budget involved.
            if interval > compute_accumulator_interval_seconds(events, now=now):
                print(f"[backtest_accumulator] check budget: {recent_checks} in the last 24h — backing off to {interval}s")
    except Exception as exc:  # noqa: BLE001 — the loop must survive any unhandled error
        print(f"[backtest_accumulator] ERROR: cycle failed, will retry next interval: {exc}")
        interval = ACCUMULATOR_FALLBACK_INTERVAL_SECONDS
    return interval


def start_accumulator(instruments: list[str]) -> None:
    def _loop():
        while True:
            time.sleep(run_accumulator_iteration(instruments))

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()


if __name__ == "__main__":
    from config.settings import INSTRUMENTS
    tracked = list(INSTRUMENTS.keys())
    print(f"Running one accumulator cycle for: {tracked}")
    run_accumulator_cycle(tracked)
    print("Done. For continuous operation, run scripts/run_accumulator.py instead.")
