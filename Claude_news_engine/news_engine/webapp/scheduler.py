"""
Background poll loop — re-fetches the calendar and re-scores every
tracked symbol against every applicable high-impact USD event on an
ADAPTIVE interval (see compute_adaptive_interval_seconds), persisting a
new row only when the score actually changed from the last stored run
(avoids writing identical rows every cycle when nothing new has printed).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from config.settings import EVENT_SURPRISE_DIRECTION
from data_layer.calendar_feed import (
    CALENDAR_CACHE_MAX_AGE_SECONDS, EconomicEvent, FetchCooldownError, classify_surprise, fetch_calendar,
    filter_relevant_events, get_last_successful_fetch_age_seconds, load_shared_calendar, seconds_until_cooldown_retry,
)
from data_layer.fred_actuals import get_actual_from_fred
from ops.state import touch_heartbeat
from scoring.surprise_scale import with_surprise_sigma
from webapp.actuals_backfill import BACKFILL_BUDGET_SECONDS, start_backfill_thread
from webapp.scoring_service import score_event_for_symbol
from webapp.store import (
    get_connection, record_run, get_latest_two, save_calendar_snapshot_if_changed, upsert_event_history,
    confirm_macro_calendar_event, get_calendar_snapshot,
)
from webapp.symbols import classify_symbol, UnrecognizedSymbolError

# Event dates/forecasts are published well ahead of time — nothing
# meaningful changes until close to release (or briefly after, in case
# a release is delayed). Polling flat-interval all week wastes cycles
# for no benefit — and Forex Factory's free feed has a real rate limit
# (observed live: repeated 429s from polling too often) — so the interval
# tightens only as a relevant event actually approaches. Two loops poll FF,
# this one and scoring/backtest_accumulator.py, under one shared cooldown and
# with one shared copy of the last download. webapp/app.py's API routes just
# read whatever's persisted (see save_calendar_snapshot_if_changed below), so
# a live feed outage never blocks a request.
FAR_INTERVAL_SECONDS = 12 * 60 * 60     # baseline: event isn't "today" yet (or no events at all)
RAMP_INTERVAL_SECONDS = 60 * 60         # event IS today, but still more than 1h out
FINAL_INTERVAL_SECONDS = 5 * 60         # final hour before the event, through the post-release grace window
SENSE_CHECK_INTERVAL_SECONDS = 60       # extra-tight check for a just-rescheduled event within its final 15 minutes

RAMP_WINDOW_HOURS = 24              # "ramp up on the day of the event" — approximated as the last 24h
FINAL_WINDOW_HOURS = 1              # "final check 1 hour before the event"
SENSE_CHECK_WINDOW_MINUTES = 15     # "a final sense check 15 min before" — only for a JUST-rescheduled event
POST_RELEASE_GRACE_MINUTES = 30     # keep polling tightly briefly after the scheduled time, in case the release is delayed

SCHEDULER_INTERVAL_SECONDS = RAMP_INTERVAL_SECONDS  # fallback used when a cycle's fetch fails and there's no fresh event list to reason from

# 2026-12-15 (PPI day): a fetch refused by the shared FF cooldown (the article
# accumulator fetched within the last 600 s) runs on the shared copy of that
# download, at the normal interval. Only with no usable copy does it retry once
# the cooldown ends, plus this pad, not after SCHEDULER_INTERVAL_SECONDS (1 h).
# Set by run_scoring_cycle(), consumed by run_scheduler_iteration().
# The pad outlasts the accumulator's 5-minute final tier plus its run time, so
# the accumulator gets the first slot: it matters when the copy cannot be saved,
# where a 5 s pad starved it in the last 30 minutes before a print.
# Guarded by tests/test_ff_cooldown_sharing.py.
COOLDOWN_RETRY_PAD_SECONDS = 7 * 60
_cooldown_retry_seconds: Optional[int] = None
# Download time of the newest calendar processed: an older copy would undo a revised forecast or time.
_last_processed_at: Optional[dt.datetime] = None

# After a macro-calendar refresh that wrote nothing (or raised), wait this
# long before trying FRED again - the refresh script itself is self-gated
# (29 days after a real run), so this only paces the retries of a failing one.
MACRO_RETRY_AFTER_FAILURE = dt.timedelta(hours=6)
_macro_retry_not_before: Optional[dt.datetime] = None


def compute_adaptive_interval_seconds(
    events: Optional[list[EconomicEvent]],
    now: Optional[dt.datetime] = None,
    previous_events: Optional[list[EconomicEvent]] = None,
) -> int:
    """
    Tightest interval any still-unresolved event demands, or
    FAR_INTERVAL_SECONDS if nothing needs urgency (including when
    `events` is None, e.g. after a failed fetch — SCHEDULER_INTERVAL_SECONDS
    is used by callers directly in that case instead). An event with
    `actual` already set is resolved and no longer forces a tight
    interval, regardless of how recently it printed.

    `previous_events` (the prior successful fetch, matched by title) lets
    a just-detected reschedule — this event's event_time_utc shifted
    since it was last seen — trigger SENSE_CHECK_INTERVAL_SECONDS
    specifically in the final SENSE_CHECK_WINDOW_MINUTES before the NEW
    (adjusted) time: tighter than the standard final-hour cadence, since a
    just-moved event deserves closer attention than a stable one. Without
    `previous_events`, reschedule detection is simply skipped — no crash,
    just no extra tightening.
    """
    if not events:
        return FAR_INTERVAL_SECONDS

    now = now or dt.datetime.now(dt.timezone.utc)
    previous_time_by_title = {e.title: e.event_time_utc for e in (previous_events or [])}

    tightest = FAR_INTERVAL_SECONDS
    for event in events:
        if event.actual:
            continue  # already resolved — doesn't need tight polling anymore
        hours_until = (event.event_time_utc - now).total_seconds() / 3600.0
        if hours_until < -POST_RELEASE_GRACE_MINUTES / 60.0:
            # 2026-12-15: past its grace window. FF's feed never carries an
            # actual, so without this every past event of the week kept the
            # hourly ramp tier (and an FF fetch an hour) until Sunday.
            continue

        previous_time = previous_time_by_title.get(event.title)
        was_just_rescheduled = previous_time is not None and previous_time != event.event_time_utc
        if was_just_rescheduled and 0 <= hours_until <= SENSE_CHECK_WINDOW_MINUTES / 60.0:
            return SENSE_CHECK_INTERVAL_SECONDS  # tightest possible — stop scanning, nothing beats it

        if -POST_RELEASE_GRACE_MINUTES / 60.0 <= hours_until <= FINAL_WINDOW_HOURS:
            tightest = min(tightest, FINAL_INTERVAL_SECONDS)
            continue

        if hours_until <= RAMP_WINDOW_HOURS:
            # 2026-12-15: never sleep past the start of the final hour. Waking 60 s into it, not on the dot, finds
            # the download the accumulator makes at that instant instead of racing it for the slot.
            until_final_window = int((hours_until - FINAL_WINDOW_HOURS) * 3600) + 60
            tightest = min(tightest, RAMP_INTERVAL_SECONDS, until_final_window)
    return tightest


def release_window_near(events: Optional[list[EconomicEvent]], now: dt.datetime) -> bool:
    """
    True while any unresolved scoring event is inside its FINAL-cadence window
    (from the post-release grace period up to FINAL_WINDOW_HOURS ahead), widened
    by BACKFILL_BUDGET_SECONDS so a background backfill pass started now has
    finished before that window opens. The B8 actuals backfill is not started
    while this holds.
    """
    horizon_seconds = FINAL_WINDOW_HOURS * 3600 + BACKFILL_BUDGET_SECONDS
    for event in events or []:
        if event.actual:
            continue  # resolved: no release cycle left to protect
        seconds_until = (event.event_time_utc - now).total_seconds()
        if -POST_RELEASE_GRACE_MINUTES * 60 <= seconds_until <= horizon_seconds:
            return True
    return False


def _scores_equal(prob_a: Optional[float], dir_a: str, prob_b: Optional[float], dir_b: str) -> bool:
    """
    True when a newly-computed score is indistinguishable from the most
    recently persisted one, so scheduler cycles don't write duplicate rows.
    Direction must match, and probabilities must either both be None
    (pending == pending) or both be present and within float tolerance —
    a None vs. a real number (pending -> released) is always a change.
    """
    if dir_a != dir_b:
        return False
    if prob_a is None or prob_b is None:
        return prob_a is None and prob_b is None
    return abs(prob_a - prob_b) < 1e-6


def run_scoring_cycle(tracked_symbols: list[str], db_path: Optional[Path] = None) -> Optional[list[EconomicEvent]]:
    """
    Returns the fetched Medium+ impact, USD scoring-relevant events on
    success (the same list this always returned — Low-impact events are
    tracked for context but never drive scoring or the adaptive poll
    interval), or None if the calendar fetch failed and there is no usable
    shared copy — the caller (start_scheduler's loop) uses this to pick the
    next adaptive poll interval; None means "no fresh info to reason from,"
    not "nothing is urgent."
    """
    global _cooldown_retry_seconds, _last_processed_at
    _cooldown_retry_seconds = None
    conn = get_connection(db_path)
    fetched_at = dt.datetime.now(dt.timezone.utc)  # before the download, so never later than its shared copy's stamp
    try:
        all_events = fetch_calendar("thisweek")
    except Exception as exc:  # noqa: BLE001 — a failed fetch must not crash the loop or wipe existing data
        shared = _usable_shared_calendar(conn)
        if shared is None:
            _cooldown_retry_seconds = _note_skipped_cycle(exc)
            conn.close()
            return None
        fetched_at, all_events = shared
        print(f"[scheduler] calendar not downloaded ({type(exc).__name__}); using the shared copy from {fetched_at:%H:%M:%S} UTC")
    _last_processed_at = fetched_at

    # Two distinct thresholds, deliberately not one list (design doc:
    # docs/superpowers/specs/2026-08-31-low-impact-context-tracking-design.md):
    #
    # calendar_events (USD, Low+) — drives the persisted calendar snapshot
    # (Calendar tab) AND the history-writing loop below. Low-impact events
    # get real actual/forecast/previous data for context and the macro-
    # backdrop cross-check, but deliberately never reach the scoring loop.
    #
    # scoring_events (USD, Medium+) — unchanged threshold from before this
    # change. Drives symbol scoring (dashboard cards/gauges) and is what
    # this function returns for the adaptive-interval calculation. A
    # Low-impact event approaching must never tighten the poll interval,
    # since nothing about it is ever traded.
    calendar_events = filter_relevant_events(all_events, min_impact="Low")
    scoring_events = filter_relevant_events(all_events, min_impact="Medium")

    # This loop is the SOLE writer of the dashboard's calendar snapshot,
    # stamped with the download time. Persist at once so /api/calendar and
    # /api/predictions (webapp/app.py) can answer instantly from storage,
    # never blocking a request on a live fetch or a live feed's rate limit.
    # No-ops (returns False) if this fetch matches what's already stored —
    # "store and use as current until new information supersedes this."
    save_calendar_snapshot_if_changed(conn, calendar_events, fetched_at)

    now_for_history = dt.datetime.now(dt.timezone.utc)
    # USD-only (any impact tier) — NOT all_events. all_events is the full,
    # unfiltered global FF feed (every country, every impact tier);
    # writing history for foreign-country events was a pre-existing gap
    # (see the design doc's "Problem" section, point 2) — nothing in this
    # codebase ever scores a non-USD instrument, so those rows were pure
    # bloat and, worse, could leak into webapp/app.py's recently-resolved
    # backfill. calendar_events is exactly "USD, Low+" — the correct scope.
    for event in calendar_events:
        upsert_event_history(conn, event, classify_surprise(event), now_for_history)
        # "Micro lens" reconciliation (docs/macro-calendar-design-2026-08-16.md):
        # every real event FF's feed returns gets a chance to confirm a
        # macro_calendar row (scripts/refresh_macro_calendar.py's FRED-sourced
        # month-ahead estimate) with FF's real exact time. No-ops (returns
        # False) if no macro row exists for this occurrence — normal, not
        # every FF event necessarily has a prior FRED-sourced entry.
        confirm_macro_calendar_event(conn, event.title, event.event_time_utc, now_for_history)

        # FRED actuals fallback (docs/superpowers/specs/2026-08-26-fred-actuals-fallback-design.md):
        # FF's own `actual` is frequently missing or posts hours late,
        # confirmed recurring — only attempted for events that have
        # already released (a future event obviously has no actual yet
        # regardless of source) and only when FF hasn't supplied one
        # already. get_actual_from_fred() itself is a cheap no-op (a dict
        # lookup, no request) for any title outside its ~10-title
        # coverage, so this is safe to call unconditionally here.
        if event.actual is None and event.event_time_utc <= now_for_history:
            fred_actual = get_actual_from_fred(event.title, event.event_time_utc)
            if fred_actual is not None:
                fred_event = dataclasses.replace(event, actual=fred_actual)
                upsert_event_history(
                    conn, fred_event, classify_surprise(fred_event), now_for_history,
                    source="fred",
                )

    # B8 (2026-10-27): attach each event's standardized-surprise sigma (its
    # title's PRIOR USD surprises only; the history rows just written above
    # for this release are excluded by the strict "before" bound) so
    # score_event_for_symbol() measures the miss in sigmas. Fails open per
    # event to the percent method; fewer than 6 priors -> percent method too.
    scoring_events = [with_surprise_sigma(conn, e) for e in scoring_events]

    try:
        for ticker in tracked_symbols:
            try:
                symbol_class = classify_symbol(ticker)
            except UnrecognizedSymbolError as exc:
                print(f"[scheduler] WARNING: skipping unrecognized symbol {ticker!r}: {exc}")
                continue

            for event in scoring_events:
                result = score_event_for_symbol(event, symbol_class)
                if not result.applicable:
                    continue  # fx_cross — no USD exposure, never scored at all

                if result.pending:
                    # pending=True fires for two different reasons: (a) the event
                    # genuinely hasn't printed an actual yet (will resolve later), or
                    # (b) the event's title isn't in EVENT_SURPRISE_DIRECTION at all
                    # (will NEVER resolve). Only persist+track (a) — persisting (b)
                    # would create a dashboard card stuck on "Awaiting next tracked
                    # event" forever, since events[0] in /api/predictions picks
                    # whichever event is soonest and this one can never score.
                    if event.title not in EVENT_SURPRISE_DIRECTION:
                        continue
                    new_probability: Optional[float] = None
                    new_direction = "pending"
                    new_raw_score: Optional[float] = None
                else:
                    new_probability = result.probability
                    new_direction = result.direction.value
                    new_raw_score = result.raw_score

                existing = get_latest_two(conn, ticker, event.title)
                if existing and _scores_equal(existing[0].probability, existing[0].direction, new_probability, new_direction):
                    continue  # unchanged since last cycle, don't write a duplicate row

                record_run(
                    conn, ticker, event.title, event.event_time_utc,
                    new_probability, new_direction, new_raw_score,
                )
                if result.pending:
                    print(f"[scheduler] recorded {ticker} / {event.title}: pending")
                else:
                    print(f"[scheduler] recorded {ticker} / {event.title}: {new_probability:.0%} {new_direction}")

        # B8 (2026-10-27): hourly FRED/ALFRED backfill of Medium/Low (and any other
        # mapped) USD rows whose actual FF never supplies. Self-throttled and
        # fail-open: an error here must never cost the scoring cycle. It runs on
        # its own daemon thread + connection (this call returns at once), so a
        # slow or hanging FRED pass can never push back the next cycle; and it
        # is not even started near a release window, so it never competes with
        # the same-day FRED fast path for FRED's rate limit or with the release
        # cycle for the DB write lock. Skipping does not start the hourly gate.
        try:
            if not release_window_near(scoring_events, now_for_history):
                start_backfill_thread(db_path, now_for_history)
        except Exception as exc:  # noqa: BLE001
            print(f"[actuals_backfill] WARNING: backfill error, continuing: {type(exc).__name__}")
    finally:
        conn.close()

    return scoring_events


def _usable_shared_calendar(conn) -> Optional[tuple[dt.datetime, list[EconomicEvent]]]:
    """
    (fetched at, all events) of the shared copy of the last FF download, or None
    if it is missing, over 30 minutes old, or older than a calendar the dashboard
    already has. The stored snapshot's stamp covers a restart; the same download
    again is fine.
    """
    shared = load_shared_calendar(CALENDAR_CACHE_MAX_AGE_SECONDS)
    if shared is None or (_last_processed_at is not None and shared[0] < _last_processed_at):
        return None
    snapshot = get_calendar_snapshot(conn)
    if snapshot is not None and shared[0] < dt.datetime.fromisoformat(snapshot.fetched_at_utc):
        return None
    return shared


def _note_skipped_cycle(exc: Exception) -> Optional[int]:
    """Logs a cycle with no calendar at all; the seconds to wait after a cooldown refusal, None after a real failure."""
    if not isinstance(exc, FetchCooldownError):
        print(f"[scheduler] WARNING: calendar fetch failed, keeping existing data: {exc}")
        return None
    retry = min(SCHEDULER_INTERVAL_SECONDS, seconds_until_cooldown_retry(
        get_last_successful_fetch_age_seconds(), COOLDOWN_RETRY_PAD_SECONDS))
    print(f"[scheduler] calendar fetch refused by the FF cooldown and no usable shared copy, keeping existing data; "
          f"retrying in {retry}s")
    return retry


def maybe_refresh_macro_calendar(now: Optional[dt.datetime] = None) -> Optional[int]:
    """
    Calls scripts/refresh_macro_calendar.run() (self-gated: only does real
    work every ~29 days). Root cause of the macro calendar going stale
    (2026-08-16 manual run, never scheduled) - the scheduler is now its
    caller. Returns run()'s result, or None while waiting out a retry delay
    or after an exception. A result of 0 (nothing written) or an exception
    delays the next attempt by MACRO_RETRY_AFTER_FAILURE; -1 (no FRED key — not-due
    is filtered by is_due() before run()) leaves the gate alone.
    """
    global _macro_retry_not_before
    now = now or dt.datetime.now(dt.timezone.utc)
    if _macro_retry_not_before is not None and now < _macro_retry_not_before:
        return None
    try:
        import scripts.refresh_macro_calendar as refresh_macro_calendar  # lazy: pulls in FRED settings
        if not refresh_macro_calendar.is_due():
            return None  # gate checked here too, so a not-due iteration prints nothing
        result = refresh_macro_calendar.run()
    except Exception as exc:  # noqa: BLE001 — display-only data must never stop the scheduler
        print(f"[scheduler] WARNING: macro calendar refresh failed: {exc}")
        _macro_retry_not_before = now + MACRO_RETRY_AFTER_FAILURE
        return None
    if result == 0:
        _macro_retry_not_before = now + MACRO_RETRY_AFTER_FAILURE
    return result


def run_scheduler_iteration(
    tracked_symbols_provider: Callable[[], list[str]],
    previous_events: Optional[list[EconomicEvent]],
) -> tuple[int, Optional[list[EconomicEvent]]]:
    """One scheduler loop pass. Returns (seconds to sleep, previous_events for the next pass)."""
    global _cooldown_retry_seconds
    try:
        events = run_scoring_cycle(tracked_symbols_provider())
        if events is None:
            # fetch failed — retry at the moderate default, not too
            # aggressive against a possibly-down feed, not too sparse
            # either. previous_events is deliberately left as-is (not
            # cleared) so a reschedule detected before this failure
            # is still comparable against once a fetch succeeds again.
            # A cooldown refusal with no usable shared copy retries when
            # the cooldown ends (2026-12-15).
            interval = _cooldown_retry_seconds or SCHEDULER_INTERVAL_SECONDS
            _cooldown_retry_seconds = None
        else:
            interval = compute_adaptive_interval_seconds(events, previous_events=previous_events)
            previous_events = events
            # ops health: a completed cycle, even if nothing changed. A shared copy is at most 30 minutes old,
            # so with nobody downloading this stops within 30 minutes (the health line warns at 13 h).
            touch_heartbeat("calendar_refresh")
    except Exception as exc:  # noqa: BLE001 — the loop must survive any unhandled error
        print(f"[scheduler] ERROR: scoring cycle failed, will retry next interval: {exc}")
        interval = SCHEDULER_INTERVAL_SECONDS
    try:
        maybe_refresh_macro_calendar()
    except Exception as exc:  # noqa: BLE001 — never let the macro refresh break the loop
        print(f"[scheduler] WARNING: macro calendar refresh step failed: {exc}")
    return interval, previous_events


def start_scheduler(tracked_symbols_provider: Callable[[], list[str]]) -> None:
    """
    tracked_symbols_provider: a zero-arg callable returning the current
    list of tracked tickers (called fresh each cycle, so symbols added/
    removed via the API take effect without restarting the scheduler).
    """
    def _loop():
        previous_events: Optional[list[EconomicEvent]] = None
        while True:
            interval, previous_events = run_scheduler_iteration(tracked_symbols_provider, previous_events)
            time.sleep(interval)

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    # ACT: the release-time actuals poller (60 s to T+15 min) runs on its own daemon thread. Imported here,
    # lazily, so importing the scheduler does not load the publisher adapters, and so this append leaves
    # the line pointers of docs/b8-deploy.md valid. A no-op under pytest (tests/conftest.py).
    from webapp.release_poller import start_release_poller
    start_release_poller()
