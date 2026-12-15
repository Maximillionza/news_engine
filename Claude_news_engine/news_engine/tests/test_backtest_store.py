"""
Tests for scoring/backtest_store.py — uses a temp SQLite file, no network needed.
"""
import sys
import os
import tempfile
import datetime as dt
import sqlite3
from pathlib import Path
from dataclasses import dataclass

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import UTC_TZ
from scoring.print_direction import PrintCall
import scoring.backtest_store as store
from scoring.backtest_store import (
    get_connection, record_prediction, count_predictions,
    get_predictions_awaiting_outcome, record_outcome, get_all_confirmed_cases,
    record_dismissal, get_latest_prediction, get_latest_two_predictions,
    record_check, count_recent_checks, get_prediction_history, get_last_check_utc,
    record_tier1_prediction, get_latest_tier1_prediction_for_occurrence,
    get_latest_tier1_predictions_bulk, record_tier1_late_check, get_tier1_late_checks_for_occurrence,
    get_latest_tier1_late_checks_bulk,
    record_prediction_article_contributions, get_prediction_article_contributions,
    get_final_pre_event_article_contributions, PredictionArticleContribution,
)


@dataclass
class _FakeKalshiRead:
    strike: float
    implied_direction: str
    implied_probability: float
    open_interest: float
    p_higher: Optional[float] = None
    p_in_line: Optional[float] = None
    p_lower: Optional[float] = None


def test_record_and_count_predictions():
    print("=== backtest_store: record_prediction + count_predictions round-trip ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=dt.timezone.utc)

        assert count_predictions(conn, "CPI m/m", "XAUUSD", event_time) == 0
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.71, "bullish", 0.55, 12, False)
        assert count_predictions(conn, "CPI m/m", "XAUUSD", event_time) == 1
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.68, "bullish", 0.60, 15, False)
        assert count_predictions(conn, "CPI m/m", "XAUUSD", event_time) == 2
        conn.close()
    print("PASS\n")


def test_count_predictions_scoped_to_event_occurrence_not_just_title():
    print("=== backtest_store: count_predictions is scoped to (title, instrument, event_time_utc), not title alone ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        august_time = dt.datetime(2026, 8, 7, 12, 30, tzinfo=dt.timezone.utc)
        september_time = dt.datetime(2026, 9, 4, 12, 30, tzinfo=dt.timezone.utc)

        # August occurrence of a recurring title consumes its full 2-snapshot budget.
        record_prediction(conn, "Non-Farm Employment Change", "XAUUSD", august_time, 0.71, "bullish", 0.55, 12, False)
        record_prediction(conn, "Non-Farm Employment Change", "XAUUSD", august_time, 0.68, "bullish", 0.60, 15, False)
        assert count_predictions(conn, "Non-Farm Employment Change", "XAUUSD", august_time) == 2

        # September's occurrence of the SAME title/instrument must start fresh at 0 —
        # this is the exact scenario that was broken when the query only filtered on
        # (event_title, instrument) and ignored event_time_utc.
        assert count_predictions(conn, "Non-Farm Employment Change", "XAUUSD", september_time) == 0
        record_prediction(conn, "Non-Farm Employment Change", "XAUUSD", september_time, 0.65, "bearish", 0.50, 9, False)
        assert count_predictions(conn, "Non-Farm Employment Change", "XAUUSD", september_time) == 1
        # August's count must remain unaffected by September's new row.
        assert count_predictions(conn, "Non-Farm Employment Change", "XAUUSD", august_time) == 2
        conn.close()
    print("PASS\n")


def test_awaiting_outcome_uses_latest_snapshot_and_excludes_confirmed():
    print("=== backtest_store: awaiting-outcome list uses latest snapshot, excludes already-confirmed pairs ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        past_event = dt.datetime(2026, 8, 1, 12, 30, tzinfo=dt.timezone.utc)   # already passed
        future_event = dt.datetime(2026, 8, 20, 12, 30, tzinfo=dt.timezone.utc)  # not yet
        now = dt.datetime(2026, 8, 10, tzinfo=dt.timezone.utc)

        t1 = dt.datetime(2026, 7, 30, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 7, 31, tzinfo=dt.timezone.utc)
        record_prediction(conn, "NFP", "XAUUSD", past_event, 0.5, "neutral", 0.1, 3, False, scored_at_utc=t1)
        record_prediction(conn, "NFP", "XAUUSD", past_event, 0.7, "bullish", 0.4, 8, False, scored_at_utc=t2)
        record_prediction(conn, "CPI", "US30", future_event, 0.6, "bullish", 0.3, 5, False)

        awaiting = get_predictions_awaiting_outcome(conn, now=now)
        assert len(awaiting) == 1, f"expected only the past NFP event, got {len(awaiting)}"
        assert awaiting[0].event_title == "NFP"
        assert awaiting[0].probability == 0.7, "should surface the LATEST snapshot, not the first"

        record_outcome(conn, "NFP", "XAUUSD", past_event, "bullish", "real outcome confirmed")
        awaiting_after = get_predictions_awaiting_outcome(conn, now=now)
        assert len(awaiting_after) == 0, "confirmed pair should no longer be awaiting"
        conn.close()
    print("PASS\n")


def test_record_outcome_rejects_invalid_actual_direction():
    print("=== backtest_store: record_outcome validates actual_direction at the data layer ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 1, 12, 30, tzinfo=dt.timezone.utc)
        # Scored before the release (2026-12-15 hindsight guard: a post-release row is never a prediction).
        record_prediction(conn, "NFP", "XAUUSD", event_time, 0.7, "bullish", 0.4, 8, False,
                          scored_at_utc=event_time - dt.timedelta(hours=1))

        # A capitalization typo — exactly the case the interactive CLI's own
        # lowercase-then-check catches, but nothing stopped a non-CLI caller
        # (or a future script) from persisting it straight into the DB, where
        # it would later crash build_real_backtest_report()'s Direction(...).
        try:
            record_outcome(conn, "NFP", "XAUUSD", event_time, "Bullish", "typo'd case")
            raise AssertionError("expected ValueError for invalid actual_direction, none raised")
        except ValueError as e:
            assert "Bullish" in str(e), f"error message should name the bad value, got: {e}"

        # Nothing should have been persisted by the rejected call.
        awaiting = get_predictions_awaiting_outcome(conn, now=dt.datetime(2026, 8, 10, tzinfo=dt.timezone.utc))
        assert len(awaiting) == 1, "rejected outcome must not be recorded — prediction should still be awaiting"
        conn.close()
    print("PASS\n")


def test_dismissed_prediction_stops_appearing_in_awaiting_outcome():
    print("=== backtest_store: a dismissed prediction (rescheduled/canceled event) leaves the awaiting-outcome queue for good ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        past_event = dt.datetime(2026, 8, 1, 12, 30, tzinfo=dt.timezone.utc)
        now = dt.datetime(2026, 8, 10, tzinfo=dt.timezone.utc)
        record_prediction(conn, "CPI m/m", "XAUUSD", past_event, 0.7, "bullish", 0.4, 8, False,
                          scored_at_utc=past_event - dt.timedelta(hours=1))  # pre-release, see the 2026-12-15 hindsight guard

        awaiting = get_predictions_awaiting_outcome(conn, now=now)
        assert len(awaiting) == 1, "prediction should be awaiting an outcome before any dismissal"

        # The event never actually happened at this time — Forex Factory
        # rescheduled/canceled it — so a real outcome will never arrive.
        # Without dismissal this row would surface on every single future
        # --list / interactive run, forever.
        record_dismissal(conn, "CPI m/m", "XAUUSD", past_event, "rescheduled to next week per FF calendar")

        awaiting_after = get_predictions_awaiting_outcome(conn, now=now)
        assert len(awaiting_after) == 0, "dismissed prediction must no longer appear as awaiting outcome"

        # A dismissed pair must not show up as a confirmed case either — it
        # was never actually resolved, never fabricate a result for it.
        cases = get_all_confirmed_cases(conn)
        assert len(cases) == 0, "a dismissed (not confirmed) pair must not appear in confirmed cases"
        conn.close()
    print("PASS\n")


def test_dismissing_an_already_confirmed_pair_is_rejected():
    print("=== backtest_store: record_dismissal refuses a pair that already has a real confirmed outcome ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 1, 12, 30, tzinfo=dt.timezone.utc)
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.7, "bullish", 0.4, 8, False,
                          scored_at_utc=event_time - dt.timedelta(hours=1))  # pre-release, see the 2026-12-15 hindsight guard
        record_outcome(conn, "CPI m/m", "XAUUSD", event_time, "bullish", "confirmed real move")

        try:
            record_dismissal(conn, "CPI m/m", "XAUUSD", event_time, "mistaken dismissal attempt")
            raise AssertionError("expected a ValueError, dismissing an already-confirmed pair silently succeeded")
        except ValueError:
            pass

        # The real confirmed outcome must be untouched by the rejected dismissal.
        cases = get_all_confirmed_cases(conn)
        assert len(cases) == 1
        conn.close()
    print("PASS\n")


def test_get_latest_prediction_returns_most_recent_snapshot():
    print("=== backtest_store: get_latest_prediction returns the most recent snapshot for a pair, confirmed or not ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 8, 10, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 8, 11, tzinfo=dt.timezone.utc)
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.5, "neutral", 0.1, 3, False, scored_at_utc=t1)
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.7, "bullish", 0.4, 9, False, scored_at_utc=t2)

        latest = get_latest_prediction(conn, "CPI m/m", "XAUUSD")
        assert latest is not None
        assert latest.article_count == 9, "should return the LATEST snapshot (9 articles), not the first (3)"
        conn.close()
    print("PASS\n")


def test_get_latest_prediction_breaks_scored_at_ties_by_id():
    print("=== backtest_store: get_latest_prediction breaks identical scored_at_utc ties by id, not undefined SQLite order ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=dt.timezone.utc)
        tied_time = dt.datetime(2026, 8, 10, tzinfo=dt.timezone.utc)
        record_prediction(conn, "NFP", "US30", event_time, 0.5, "bullish", 0.1, 4, False, scored_at_utc=tied_time)
        record_prediction(conn, "NFP", "US30", event_time, 0.6, "bullish", 0.2, 6, False, scored_at_utc=tied_time)

        latest = get_latest_prediction(conn, "NFP", "US30")
        assert latest.article_count == 6, "the LATER-inserted row must win the tie"
        conn.close()
    print("PASS\n")


def test_get_latest_prediction_returns_none_when_nothing_recorded():
    print("=== backtest_store: get_latest_prediction returns None when no prediction exists for the pair ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        assert get_latest_prediction(conn, "Nonexistent Event", "XAUUSD") is None
        conn.close()
    print("PASS\n")


def test_get_latest_two_predictions_returns_most_recent_first():
    print("=== backtest_store: get_latest_two_predictions returns the 2 most recent recorded snapshots, most recent first ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 8, 10, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 8, 11, tzinfo=dt.timezone.utc)
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.55, "bullish", 0.3, 40, False, scored_at_utc=t1)
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.30, "bearish", 0.4, 127, False, scored_at_utc=t2)

        latest_two = get_latest_two_predictions(conn, "CPI m/m", "XAUUSD")
        assert len(latest_two) == 2
        assert latest_two[0].probability == 0.30, "most recent (t2) must come first"
        assert latest_two[1].probability == 0.55
        conn.close()
    print("PASS\n")


def test_get_latest_two_predictions_returns_one_row_when_only_one_recorded():
    print("=== backtest_store: get_latest_two_predictions returns just 1 row when only 1 snapshot has ever been recorded ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=dt.timezone.utc)
        record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.55, "bullish", 0.3, 40, False)

        latest_two = get_latest_two_predictions(conn, "CPI m/m", "XAUUSD")
        assert len(latest_two) == 1
        conn.close()
    print("PASS\n")


def test_get_latest_two_predictions_empty_when_nothing_recorded():
    print("=== backtest_store: get_latest_two_predictions returns an empty list, not an error, when nothing exists ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        assert get_latest_two_predictions(conn, "Nonexistent Event", "XAUUSD") == []
        conn.close()
    print("PASS\n")


def test_confirmed_cases_joins_latest_prediction_with_outcome():
    print("=== backtest_store: get_all_confirmed_cases joins the latest snapshot with its outcome ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 1, 12, 30, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 7, 30, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 7, 31, tzinfo=dt.timezone.utc)
        record_prediction(conn, "NFP", "XAUUSD", event_time, 0.5, "neutral", 0.1, 3, False, scored_at_utc=t1)
        record_prediction(conn, "NFP", "XAUUSD", event_time, 0.7, "bullish", 0.4, 8, False, scored_at_utc=t2)
        record_prediction(conn, "CPI", "US30", event_time, 0.6, "bullish", 0.3, 5, True)  # never confirmed

        record_outcome(conn, "NFP", "XAUUSD", event_time, "bullish", "confirmed real move")

        cases = get_all_confirmed_cases(conn)
        assert len(cases) == 1, "only the confirmed NFP/XAUUSD pair should appear, not the unconfirmed CPI/US30 one"
        prediction, outcome = cases[0]
        assert prediction.probability == 0.7, "should join the LATEST prediction snapshot"
        assert outcome.actual_direction == "bullish"
        conn.close()
    print("PASS\n")


def test_record_check_and_count_recent_checks():
    print("=== backtest_store: record_check + count_recent_checks round-trip, scoped to the rolling window ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        now = dt.datetime(2026, 8, 11, 12, 0, tzinfo=dt.timezone.utc)

        assert count_recent_checks(conn, since=now - dt.timedelta(hours=24)) == 0

        record_check(conn, now - dt.timedelta(hours=30))  # outside the 24h window
        record_check(conn, now - dt.timedelta(hours=10))  # inside
        record_check(conn, now - dt.timedelta(hours=1))   # inside

        count = count_recent_checks(conn, since=now - dt.timedelta(hours=24))
        assert count == 2, f"expected only the 2 checks inside the last 24h, got {count}"
        conn.close()
    print("PASS\n")


def test_get_last_check_utc_returns_none_with_no_checks_logged():
    print("=== backtest_store: get_last_check_utc is None (not fabricated) before the accumulator has ever run ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        assert get_last_check_utc(conn) is None
        conn.close()
    print("PASS\n")


def test_get_last_check_utc_returns_the_most_recent_timestamp():
    print("=== backtest_store: get_last_check_utc returns the MOST RECENT check, regardless of insert order ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        now = dt.datetime(2026, 8, 19, 12, 0, tzinfo=dt.timezone.utc)

        record_check(conn, now - dt.timedelta(hours=2))
        record_check(conn, now)                          # most recent — inserted last too, but that's incidental
        record_check(conn, now - dt.timedelta(hours=5))   # inserted last, but NOT the most recent by timestamp

        assert get_last_check_utc(conn) == now
        conn.close()
    print("PASS\n")


def test_record_print_prediction_if_changed_writes_first_call():
    print("=== backtest_store: record_print_prediction_if_changed writes a row when nothing exists yet ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        call = PrintCall(direction="higher", confidence=0.6, article_count=3)

        written = store.record_print_prediction_if_changed(conn, "CPI m/m", event_time, call, now=dt.datetime(2026, 8, 10, 9, 0, tzinfo=UTC_TZ))
        assert written is True

        latest = store.get_latest_print_prediction(conn, "CPI m/m", event_time)
        assert latest is not None
        assert latest.predicted_vs_forecast == "higher"
        assert latest.confidence == 0.6
        assert latest.article_count == 3
        conn.close()
    print("PASS\n")


def test_record_print_prediction_if_changed_skips_identical_call():
    print("=== backtest_store: an identical predicted_vs_forecast call does not write a new row ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        first = PrintCall(direction="higher", confidence=0.6, article_count=3)
        store.record_print_prediction_if_changed(conn, "CPI m/m", event_time, first, now=dt.datetime(2026, 8, 10, 9, 0, tzinfo=UTC_TZ))

        second = PrintCall(direction="higher", confidence=0.7, article_count=4)
        written = store.record_print_prediction_if_changed(conn, "CPI m/m", event_time, second, now=dt.datetime(2026, 8, 10, 10, 0, tzinfo=UTC_TZ))
        assert written is False

        latest = store.get_latest_print_prediction(conn, "CPI m/m", event_time)
        assert latest.confidence == 0.6  # unchanged — the second call was never written
        conn.close()
    print("PASS\n")


def test_record_print_prediction_if_changed_writes_on_direction_flip():
    print("=== backtest_store: a direction flip (higher -> lower) always writes a new row ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        first = PrintCall(direction="higher", confidence=0.6, article_count=3)
        store.record_print_prediction_if_changed(conn, "CPI m/m", event_time, first, now=dt.datetime(2026, 8, 10, 9, 0, tzinfo=UTC_TZ))

        flipped = PrintCall(direction="lower", confidence=0.55, article_count=5)
        written = store.record_print_prediction_if_changed(conn, "CPI m/m", event_time, flipped, now=dt.datetime(2026, 8, 11, 9, 0, tzinfo=UTC_TZ))
        assert written is True

        latest = store.get_latest_print_prediction(conn, "CPI m/m", event_time)
        assert latest.predicted_vs_forecast == "lower"
        conn.close()
    print("PASS\n")


def test_get_latest_print_prediction_none_when_nothing_recorded():
    print("=== backtest_store: get_latest_print_prediction returns None when nothing has been recorded for this event ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        assert store.get_latest_print_prediction(conn, "CPI m/m", event_time) is None
        conn.close()
    print("PASS\n")


def test_get_latest_print_prediction_is_scoped_to_occurrence_not_title():
    print("=== backtest_store: get_latest_print_prediction does NOT leak a prior occurrence's call onto a different event_time_utc ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        july_time = dt.datetime(2026, 7, 12, 12, 30, tzinfo=UTC_TZ)
        august_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        july_call = PrintCall(direction="higher", confidence=0.6, article_count=3)
        store.record_print_prediction_if_changed(conn, "CPI m/m", july_time, july_call, now=july_time)

        # August has never been scored — must NOT inherit July's call.
        assert store.get_latest_print_prediction(conn, "CPI m/m", august_time) is None

        # And an identical-direction call for August must still WRITE its own row
        # (not get silently skipped as "unchanged" against July's stored call).
        august_call = PrintCall(direction="higher", confidence=0.55, article_count=4)
        written = store.record_print_prediction_if_changed(conn, "CPI m/m", august_time, august_call, now=august_time)
        assert written is True

        august_latest = store.get_latest_print_prediction(conn, "CPI m/m", august_time)
        assert august_latest.confidence == 0.55  # August's own row, not July's
        conn.close()
    print("PASS\n")


def test_get_latest_prediction_for_occurrence_scoped_not_title_leak():
    print("=== backtest_store: get_latest_prediction_for_occurrence does NOT leak a prior occurrence's prediction onto a different one ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        july_time = dt.datetime(2026, 7, 30, 18, 0, tzinfo=UTC_TZ)
        august_time = dt.datetime(2026, 9, 17, 18, 0, tzinfo=UTC_TZ)
        store.record_prediction(
            conn, "FOMC Statement", "XAUUSD", july_time,
            0.6, "bullish", 0.5, 40, False, scored_at_utc=july_time,
        )

        assert store.get_latest_prediction_for_occurrence(conn, "FOMC Statement", "XAUUSD", august_time) is None

        latest = store.get_latest_prediction_for_occurrence(conn, "FOMC Statement", "XAUUSD", july_time)
        assert latest is not None
        assert latest.probability == 0.6
        conn.close()
    print("PASS\n")


def test_get_outcome_returns_none_when_unconfirmed():
    print("=== backtest_store: get_outcome returns None when no outcome has been confirmed yet, not an error ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 7, 30, 18, 0, tzinfo=UTC_TZ)
        assert store.get_outcome(conn, "FOMC Statement", "XAUUSD", event_time) is None
        conn.close()
    print("PASS\n")


def test_get_outcome_returns_confirmed_outcome():
    print("=== backtest_store: get_outcome returns the confirmed outcome for this exact occurrence ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 7, 30, 18, 0, tzinfo=UTC_TZ)
        store.record_outcome(conn, "FOMC Statement", "XAUUSD", event_time, "bullish", "gold rallied on dovish tone")

        outcome = store.get_outcome(conn, "FOMC Statement", "XAUUSD", event_time)
        assert outcome is not None
        assert outcome.actual_direction == "bullish"
        conn.close()
    print("PASS\n")


def test_record_kalshi_read_if_changed_writes_first_read():
    print("=== backtest_store: record_kalshi_read_if_changed writes a row when nothing exists yet ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        read = _FakeKalshiRead(strike=0.3, implied_direction="higher", implied_probability=0.62, open_interest=100.0)

        written = store.record_kalshi_read_if_changed(conn, "CPI m/m", event_time, read, now=dt.datetime(2026, 8, 10, 9, 0, tzinfo=UTC_TZ))
        assert written is True

        latest = store.get_latest_kalshi_read(conn, "CPI m/m", event_time)
        assert latest is not None
        assert latest.implied_direction == "higher"
        assert latest.implied_probability == 0.62
        assert latest.strike == 0.3
        assert latest.open_interest == 100.0
        conn.close()
    print("PASS\n")


def test_record_kalshi_read_if_changed_skips_identical_direction():
    print("=== backtest_store: an identical implied_direction does not write a new row ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        first = _FakeKalshiRead(strike=0.3, implied_direction="higher", implied_probability=0.62, open_interest=100.0)
        store.record_kalshi_read_if_changed(conn, "CPI m/m", event_time, first, now=dt.datetime(2026, 8, 10, 9, 0, tzinfo=UTC_TZ))

        second = _FakeKalshiRead(strike=0.3, implied_direction="higher", implied_probability=0.71, open_interest=150.0)
        written = store.record_kalshi_read_if_changed(conn, "CPI m/m", event_time, second, now=dt.datetime(2026, 8, 10, 10, 0, tzinfo=UTC_TZ))
        assert written is False

        latest = store.get_latest_kalshi_read(conn, "CPI m/m", event_time)
        assert latest.implied_probability == 0.62  # unchanged — the second read was never written
        conn.close()
    print("PASS\n")


def test_record_kalshi_read_if_changed_writes_on_direction_flip():
    print("=== backtest_store: a direction flip (higher -> lower) always writes a new row ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        first = _FakeKalshiRead(strike=0.3, implied_direction="higher", implied_probability=0.62, open_interest=100.0)
        store.record_kalshi_read_if_changed(conn, "CPI m/m", event_time, first, now=dt.datetime(2026, 8, 10, 9, 0, tzinfo=UTC_TZ))

        flipped = _FakeKalshiRead(strike=0.3, implied_direction="lower", implied_probability=0.3, open_interest=90.0)
        written = store.record_kalshi_read_if_changed(conn, "CPI m/m", event_time, flipped, now=dt.datetime(2026, 8, 11, 9, 0, tzinfo=UTC_TZ))
        assert written is True

        latest = store.get_latest_kalshi_read(conn, "CPI m/m", event_time)
        assert latest.implied_direction == "lower"
        conn.close()
    print("PASS\n")


def test_record_kalshi_read_replaces_an_old_single_strike_row_on_the_same_direction():
    print("=== backtest_store: a three-way read replaces an old single-strike latest row even with the same direction, once ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "test.db")
        event_time = dt.datetime(2026, 12, 4, 13, 30, tzinfo=UTC_TZ)
        old = _FakeKalshiRead(strike=4.1, implied_direction="lower", implied_probability=0.355, open_interest=4331.7)
        assert store.record_kalshi_read_if_changed(conn, "Unemployment Rate", event_time, old,
                                                   now=dt.datetime(2026, 12, 1, 15, 50, tzinfo=UTC_TZ))
        assert store.get_latest_kalshi_read(conn, "Unemployment Rate", event_time).p_in_line is None

        new = _FakeKalshiRead(strike=4.1, implied_direction="lower", implied_probability=0.6, open_interest=500.0,
                              p_higher=0.1, p_in_line=0.3, p_lower=0.6)
        assert store.record_kalshi_read_if_changed(conn, "Unemployment Rate", event_time, new,
                                                   now=dt.datetime(2026, 12, 2, 9, 0, tzinfo=UTC_TZ)) is True
        latest = store.get_latest_kalshi_read(conn, "Unemployment Rate", event_time)
        assert (latest.p_higher, latest.p_in_line, latest.p_lower) == (0.1, 0.3, 0.6)
        assert latest.implied_probability == 0.6

        # From then on the normal rule holds: same direction, no new row.
        again = _FakeKalshiRead(strike=4.1, implied_direction="lower", implied_probability=0.62, open_interest=510.0,
                                p_higher=0.1, p_in_line=0.28, p_lower=0.62)
        assert store.record_kalshi_read_if_changed(conn, "Unemployment Rate", event_time, again,
                                                   now=dt.datetime(2026, 12, 2, 10, 0, tzinfo=UTC_TZ)) is False
        bulk = store.get_latest_kalshi_reads_bulk(conn, ["Unemployment Rate"])
        assert list(bulk.values())[0].p_in_line == 0.3
        conn.close()
    print("PASS\n")


# --- 2026-12-15 (next-fixes): same direction, but the odds or the forecast moved ---

_KX_EVENT = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)


def _split_read(p_higher, p_in_line, p_lower, strike=0.2, direction="higher"):
    return _FakeKalshiRead(
        strike=strike, implied_direction=direction, open_interest=500.0,
        implied_probability={"higher": p_higher, "in_line": p_in_line, "lower": p_lower}[direction],
        p_higher=p_higher, p_in_line=p_in_line, p_lower=p_lower)


def _written(*reads):
    """Records the reads one hour apart in a fresh DB; returns what each call returned and the stored p_higher values."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "test.db")
        start = dt.datetime(2026, 12, 14, 0, 0, tzinfo=UTC_TZ)
        flags = [store.record_kalshi_read_if_changed(conn, "PPI m/m", _KX_EVENT, read, now=start + dt.timedelta(hours=i))
                 for i, read in enumerate(reads)]
        stored = [row["p_higher"] for row in conn.execute("SELECT p_higher FROM kalshi_reads ORDER BY id")]
        conn.close()
    return flags, stored


def test_kalshi_read_small_move_or_identical_read_is_skipped():
    print("=== backtest_store: same direction and strike, odds identical or moved 4 points -> no new row ===")
    assert store.KALSHI_READ_MIN_CHANGE == 0.05
    base = _split_read(0.60, 0.25, 0.15)
    flags, _ = _written(base, _split_read(0.60, 0.25, 0.15), _split_read(0.64, 0.21, 0.15))
    assert flags == [True, False, False]
    print("PASS\n")


def test_kalshi_read_five_point_move_is_written():
    print("=== backtest_store: any one of the three odds moving exactly 5 points writes a row ===")
    base = _split_read(0.60, 0.25, 0.15)
    for moved in (_split_read(0.65, 0.22, 0.13), _split_read(0.58, 0.30, 0.12), _split_read(0.57, 0.23, 0.20),
                  _split_read(0.55, 0.28, 0.17)):
        flags, _ = _written(base, moved)
        assert flags == [True, True], moved
    print("PASS\n")


def test_kalshi_read_changed_strike_is_written():
    print("=== backtest_store: the same odds against a new forecast write a row; float noise in the strike does not ===")
    base = _split_read(0.60, 0.25, 0.15, strike=0.3)
    assert _written(base, _split_read(0.60, 0.25, 0.15, strike=0.2))[0] == [True, True]
    assert _written(base, _split_read(0.60, 0.25, 0.15, strike=0.1 + 0.2))[0] == [True, False]
    print("PASS\n")


def test_kalshi_read_direction_flip_is_written_below_the_minimum_change():
    print("=== backtest_store: a direction flip writes a row even when no odds moved 5 points ===")
    flags, _ = _written(_split_read(0.41, 0.40, 0.19), _split_read(0.40, 0.41, 0.19, direction="in_line"))
    assert flags == [True, True]
    print("PASS\n")


def test_kalshi_read_slow_drift_is_measured_from_the_last_stored_row():
    print("=== backtest_store: several sub-5-point moves write one row once they total 5 from the last STORED row ===")
    flags, stored = _written(*(_split_read(p, 0.85 - p, 0.15) for p in (0.60, 0.62, 0.64, 0.65, 0.67, 0.69, 0.70)))
    assert flags == [True, False, False, True, False, False, True]
    assert stored == [0.60, 0.65, 0.70]
    print("PASS\n")


def test_kalshi_read_without_odds_keeps_the_direction_only_rule():
    print("=== backtest_store: a new read without the three-way odds is compared on direction only, whatever its strike ===")
    plain = _FakeKalshiRead(strike=0.4, implied_direction="higher", implied_probability=0.9, open_interest=10.0)
    assert _written(_split_read(0.60, 0.25, 0.15), plain)[0] == [True, False]
    assert _written(plain, _split_read(0.60, 0.25, 0.15))[0] == [True, True]  # legacy row replaced once, as before
    print("PASS\n")


def test_kalshi_split_columns_are_added_to_an_old_database():
    print("=== backtest_store: an existing kalshi_reads table without the split columns gets them, old rows read as NULL ===")
    import sqlite3
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "old.db"
        raw = sqlite3.connect(path)
        raw.execute("CREATE TABLE kalshi_reads (id INTEGER PRIMARY KEY AUTOINCREMENT, event_title TEXT NOT NULL, "
                    "event_time_utc TEXT NOT NULL, strike REAL NOT NULL, implied_direction TEXT NOT NULL, "
                    "implied_probability REAL NOT NULL, open_interest REAL NOT NULL, read_at_utc TEXT NOT NULL)")
        raw.execute("INSERT INTO kalshi_reads (event_title, event_time_utc, strike, implied_direction, implied_probability, "
                    "open_interest, read_at_utc) VALUES ('CPI m/m', '2026-12-10T13:30:00+00:00', 0.3, 'in_line', 0.5, 10, "
                    "'2026-12-01T00:00:00+00:00')")
        raw.commit()
        raw.close()
        conn = store.get_connection(path)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(kalshi_reads)")}
        assert {"p_higher", "p_in_line", "p_lower"} <= columns
        latest = store.get_latest_kalshi_read(conn, "CPI m/m", dt.datetime(2026, 12, 10, 13, 30, tzinfo=UTC_TZ))
        assert latest.implied_probability == 0.5 and latest.p_in_line is None
        conn.close()
    print("PASS\n")


def test_get_latest_kalshi_read_scoped_to_occurrence_not_title():
    print("=== backtest_store: get_latest_kalshi_read does NOT leak a prior occurrence's read onto a different event_time_utc ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        july_time = dt.datetime(2026, 7, 12, 12, 30, tzinfo=UTC_TZ)
        august_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        read = _FakeKalshiRead(strike=0.3, implied_direction="higher", implied_probability=0.6, open_interest=100.0)
        store.record_kalshi_read_if_changed(conn, "CPI m/m", july_time, read, now=july_time)

        assert store.get_latest_kalshi_read(conn, "CPI m/m", august_time) is None
        conn.close()
    print("PASS\n")


def test_get_latest_kalshi_read_none_when_nothing_recorded():
    print("=== backtest_store: get_latest_kalshi_read returns None when nothing has been recorded for this event ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        assert store.get_latest_kalshi_read(conn, "CPI m/m", event_time) is None
        conn.close()
    print("PASS\n")


def test_record_prediction_defaults_to_live_source():
    print("=== backtest_store: record_prediction defaults source='live' ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        store.record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.7, "bullish", 0.6, 3, False)
        rows = conn.execute("SELECT source FROM predictions ORDER BY id DESC LIMIT 1").fetchall()
        assert rows[0]["source"] == "live"
        conn.close()
    print("PASS\n")


def test_record_prediction_accepts_explicit_seeded_source():
    print("=== backtest_store: record_prediction(source='seeded') round-trips ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 1, 13, 12, 30, tzinfo=UTC_TZ)
        store.record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.7, "bullish", 0.6, 5, False, source="seeded")
        rows = conn.execute("SELECT source FROM predictions ORDER BY id DESC LIMIT 1").fetchall()
        assert rows[0]["source"] == "seeded"
        conn.close()
    print("PASS\n")


def test_record_print_prediction_if_changed_source_param():
    print("=== backtest_store: record_print_prediction_if_changed accepts and stores source ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 1, 13, 12, 30, tzinfo=UTC_TZ)
        store.record_print_prediction_if_changed(conn, "CPI m/m", event_time, PrintCall(direction="higher", confidence=0.5, article_count=3), now=event_time, source="seeded")
        rows = conn.execute("SELECT source FROM print_predictions ORDER BY id DESC LIMIT 1").fetchall()
        assert rows[0]["source"] == "seeded"
        conn.close()
    print("PASS\n")


def test_record_outcome_source_param():
    print("=== backtest_store: record_outcome accepts and stores source ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = store.get_connection(db_path)
        event_time = dt.datetime(2026, 1, 13, 12, 30, tzinfo=UTC_TZ)
        store.record_outcome(conn, "CPI m/m", "XAUUSD", event_time, "bullish", "Dukascopy: +0.30% in 30min (auto)", source="seeded")
        rows = conn.execute("SELECT source FROM outcomes ORDER BY id DESC LIMIT 1").fetchall()
        assert rows[0]["source"] == "seeded"
        conn.close()
    print("PASS\n")


def test_get_connection_migrates_all_four_source_columns():
    print("=== backtest_store: get_connection() adds source to predictions/print_predictions/outcomes on a pre-existing DB ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        raw_conn = sqlite3.connect(db_path)
        raw_conn.execute("""
            CREATE TABLE predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, event_title TEXT NOT NULL, instrument TEXT NOT NULL,
                event_time_utc TEXT NOT NULL, scored_at_utc TEXT NOT NULL, probability REAL NOT NULL,
                direction TEXT NOT NULL, confidence REAL NOT NULL, article_count INTEGER NOT NULL,
                contradiction_flag INTEGER NOT NULL
            )
        """)
        raw_conn.commit()
        raw_conn.close()

        conn = store.get_connection(db_path)  # must not raise, must add source to predictions
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(predictions)").fetchall()}
        assert "source" in cols
        conn.close()
    print("PASS\n")


def test_record_prediction_stores_and_round_trips_top_contributions():
    print("=== backtest_store: record_prediction stores top_contributions, round-trips via .top_contributions ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 19, 18, 0, tzinfo=UTC_TZ)
        contributions = [
            {"title": "Fed hawkish, rate hike bets surge", "url": "https://example.test/1",
             "source": "Reuters", "published_utc": "2026-08-17T12:00:00+00:00",
             "usd_sentiment": 0.8, "weight_pct": 64.2},
            {"title": "Dollar firms ahead of minutes", "url": "https://example.test/2",
             "source": "CNBC", "published_utc": "2026-08-17T10:00:00+00:00",
             "usd_sentiment": 0.5, "weight_pct": 35.8},
        ]
        record_prediction(
            conn, "FOMC Meeting Minutes", "XAUUSD", event_time,
            0.52, "bearish", 0.4, 130, False, top_contributions=contributions,
        )
        latest = get_latest_prediction(conn, "FOMC Meeting Minutes", "XAUUSD")
        assert latest.top_contributions == contributions
        conn.close()
    print("PASS\n")


def test_record_prediction_without_top_contributions_round_trips_empty_list():
    print("=== backtest_store: record_prediction without top_contributions -> .top_contributions is [] (not None, not a crash) ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 19, 18, 0, tzinfo=UTC_TZ)
        record_prediction(conn, "FOMC Meeting Minutes", "XAUUSD", event_time, 0.5, "neutral", 0.3, 0, False)
        latest = get_latest_prediction(conn, "FOMC Meeting Minutes", "XAUUSD")
        assert latest.top_contributions == []
        conn.close()
    print("PASS\n")


def test_record_prediction_stores_and_round_trips_confidence_multipliers():
    print("=== backtest_store: record_prediction stores confidence_multipliers, round-trips via .confidence_multipliers (P2, fundamental-analysis-review-2026-09-11.md #9) ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 19, 18, 0, tzinfo=UTC_TZ)
        multipliers = {"macro_backdrop_agrees": False, "oil_shock_flag": True}
        record_prediction(
            conn, "FOMC Meeting Minutes", "XAUUSD", event_time,
            0.52, "bearish", 0.4, 130, False, confidence_multipliers=multipliers,
        )
        latest = get_latest_prediction(conn, "FOMC Meeting Minutes", "XAUUSD")
        assert latest.confidence_multipliers == multipliers
        conn.close()
    print("PASS\n")


def test_record_prediction_without_confidence_multipliers_round_trips_empty_dict():
    print("=== backtest_store: record_prediction without confidence_multipliers -> .confidence_multipliers is {} (not None, not a crash) ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 19, 18, 0, tzinfo=UTC_TZ)
        record_prediction(conn, "FOMC Meeting Minutes", "XAUUSD", event_time, 0.5, "neutral", 0.3, 0, False)
        latest = get_latest_prediction(conn, "FOMC Meeting Minutes", "XAUUSD")
        assert latest.confidence_multipliers == {}
        conn.close()
    print("PASS\n")


def test_get_prediction_history_returns_full_progression_most_recent_first():
    print("=== backtest_store: get_prediction_history returns every recorded snapshot, most recent first ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 19, 18, 0, tzinfo=UTC_TZ)
        t1 = dt.datetime(2026, 8, 16, 10, 0, tzinfo=UTC_TZ)
        t2 = dt.datetime(2026, 8, 17, 10, 0, tzinfo=UTC_TZ)
        t3 = dt.datetime(2026, 8, 17, 20, 0, tzinfo=UTC_TZ)
        record_prediction(conn, "FOMC Meeting Minutes", "XAUUSD", event_time, 0.50, "neutral", 0.0, 0, False, scored_at_utc=t1)
        record_prediction(conn, "FOMC Meeting Minutes", "XAUUSD", event_time, 0.51, "neutral", 0.3, 130, False, scored_at_utc=t2)
        record_prediction(conn, "FOMC Meeting Minutes", "XAUUSD", event_time, 0.52, "bearish", 0.4, 140, False, scored_at_utc=t3)

        history = get_prediction_history(conn, "FOMC Meeting Minutes", "XAUUSD")
        assert len(history) == 3
        assert [h.direction for h in history] == ["bearish", "neutral", "neutral"]  # most recent first
        assert [h.probability for h in history] == [0.52, 0.51, 0.50]
        conn.close()
    print("PASS\n")


def test_get_prediction_history_respects_limit():
    print("=== backtest_store: get_prediction_history caps at `limit`, still most recent first ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 8, 19, 18, 0, tzinfo=UTC_TZ)
        for i in range(5):
            record_prediction(
                conn, "FOMC Meeting Minutes", "XAUUSD", event_time, 0.5 + i * 0.01, "neutral", 0.3, i, False,
                scored_at_utc=dt.datetime(2026, 8, 16, i, 0, tzinfo=UTC_TZ),
            )
        history = get_prediction_history(conn, "FOMC Meeting Minutes", "XAUUSD", limit=2)
        assert len(history) == 2
        assert history[0].article_count == 4  # the most recent of the 5
        assert history[1].article_count == 3
        conn.close()
    print("PASS\n")


def test_record_and_get_tier1_prediction_round_trip():
    print("=== backtest_store: record_tier1_prediction + get_latest_tier1_prediction_for_occurrence round-trip ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 9, 10, 12, 30, tzinfo=dt.timezone.utc)

        assert get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", event_time) is None

        record_tier1_prediction(
            conn, "PPI m/m", "XAUUSD", event_time,
            value="Muted, non-reaccelerating call", confidence="Certain",
            source="BLS July 2026 PPI release; ISM Manufacturing Prices Paid Aug 2026",
            predicted_direction="bullish",
            logged_at_utc=event_time - dt.timedelta(days=1),
        )

        row = get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", event_time)
        assert row is not None
        assert row.event_title == "PPI m/m"
        assert row.instrument == "XAUUSD"
        assert row.value == "Muted, non-reaccelerating call"
        assert row.confidence == "Certain"
        assert row.source == "BLS July 2026 PPI release; ISM Manufacturing Prices Paid Aug 2026"
        assert row.predicted_direction == "bullish"
        conn.close()
    print("PASS\n")


def test_get_tier1_prediction_returns_none_when_never_logged():
    print("=== backtest_store: get_latest_tier1_prediction_for_occurrence returns None for an occurrence with no logged row, not an error ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 9, 11, 12, 30, tzinfo=dt.timezone.utc)
        assert get_latest_tier1_prediction_for_occurrence(conn, "CPI m/m", "XAUUSD", event_time) is None
        conn.close()
    print("PASS\n")


def test_record_tier1_prediction_rejects_invalid_confidence():
    print("=== backtest_store: record_tier1_prediction rejects a confidence tag outside Certain/Likely/Guessing ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 9, 10, 12, 30, tzinfo=dt.timezone.utc)
        try:
            record_tier1_prediction(
                conn, "PPI m/m", "XAUUSD", event_time,
                value="v", confidence="High", source="s", predicted_direction="bullish",
            )
            assert False, "expected a ValueError for an invalid confidence tag"
        except ValueError as exc:
            assert "High" in str(exc)
        conn.close()
    print("PASS\n")


def test_record_tier1_prediction_rejects_invalid_direction():
    print("=== backtest_store: record_tier1_prediction rejects a predicted_direction outside the Direction enum's values ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 9, 10, 12, 30, tzinfo=dt.timezone.utc)
        try:
            record_tier1_prediction(
                conn, "PPI m/m", "XAUUSD", event_time,
                value="v", confidence="Certain", source="s", predicted_direction="up",
            )
            assert False, "expected a ValueError for an invalid predicted_direction"
        except ValueError as exc:
            assert "up" in str(exc)
        conn.close()
    print("PASS\n")


def test_tier1_prediction_scoped_per_instrument():
    print("=== backtest_store: two instruments for the same event/occurrence get independent rows, neither overwrites the other ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 9, 11, 12, 30, tzinfo=dt.timezone.utc)

        record_tier1_prediction(
            conn, "CPI m/m", "XAUUSD", event_time,
            value="v", confidence="Guessing", source="s", predicted_direction="neutral",
            logged_at_utc=event_time - dt.timedelta(days=1),
        )
        record_tier1_prediction(
            conn, "CPI m/m", "US30", event_time,
            value="v", confidence="Guessing", source="s", predicted_direction="bearish",
            logged_at_utc=event_time - dt.timedelta(days=1),
        )

        xauusd_row = get_latest_tier1_prediction_for_occurrence(conn, "CPI m/m", "XAUUSD", event_time)
        us30_row = get_latest_tier1_prediction_for_occurrence(conn, "CPI m/m", "US30", event_time)
        assert xauusd_row.predicted_direction == "neutral"
        assert us30_row.predicted_direction == "bearish"
        conn.close()
    print("PASS\n")


def test_tier1_prediction_scoped_per_occurrence_not_just_title():
    print("=== backtest_store: get_latest_tier1_prediction_for_occurrence scopes to the exact event_time_utc, same reasoning as get_latest_prediction_for_occurrence ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        july_time = dt.datetime(2026, 8, 13, 12, 30, tzinfo=dt.timezone.utc)
        sept_time = dt.datetime(2026, 9, 10, 12, 30, tzinfo=dt.timezone.utc)

        record_tier1_prediction(
            conn, "PPI m/m", "XAUUSD", july_time,
            value="July call", confidence="Certain", source="s", predicted_direction="bullish",
        )
        # No row logged yet for the September occurrence.
        row = get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", sept_time)
        assert row is None, "must not leak the July occurrence's row onto an unrelated later one"
        conn.close()
    print("PASS\n")


def test_latest_tier1_prediction_wins_on_multiple_logs():
    print("=== backtest_store: get_latest_tier1_prediction_for_occurrence returns the most recently logged row when the same occurrence is logged twice (a revised call) ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        conn = get_connection(db_path)
        event_time = dt.datetime(2026, 9, 10, 12, 30, tzinfo=dt.timezone.utc)

        record_tier1_prediction(
            conn, "PPI m/m", "XAUUSD", event_time,
            value="first pass", confidence="Likely", source="s", predicted_direction="neutral",
            logged_at_utc=dt.datetime(2026, 9, 6, 9, 0, tzinfo=dt.timezone.utc),
        )
        record_tier1_prediction(
            conn, "PPI m/m", "XAUUSD", event_time,
            value="revised after ISM confirmed", confidence="Certain", source="s2", predicted_direction="bullish",
            logged_at_utc=dt.datetime(2026, 9, 7, 10, 0, tzinfo=dt.timezone.utc),
        )

        row = get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", event_time)
        assert row.value == "revised after ISM confirmed"
        assert row.confidence == "Certain"
        assert row.predicted_direction == "bullish"
        conn.close()
    print("PASS\n")


def test_get_connection_skips_migration_on_second_open_of_same_path():
    print("=== dashboard-review-2026-09-11.md: backtest_store.get_connection() only runs executescript+migrations ONCE per resolved path ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        event_time = dt.datetime(2026, 9, 11, 12, 30, tzinfo=dt.timezone.utc)
        path_key = str(db_path.resolve())
        assert path_key not in store._schema_ready_paths
        conn1 = store.get_connection(db_path)
        assert path_key in store._schema_ready_paths
        conn1.close()
        conn2 = store.get_connection(db_path)
        # Second open must still be a fully usable connection — round-trip
        # a real write/read to prove the cache only skips schema/migration,
        # never the connect() itself.
        record_prediction(
            conn2, "CPI m/m", "XAUUSD", event_time,
            probability=0.5, direction="neutral", confidence=0.3,
            article_count=1, contradiction_flag=False,
        )
        assert count_predictions(conn2, "CPI m/m", "XAUUSD", event_time) == 1
        conn2.close()
    print("PASS\n")


def test_get_connection_memory_path_never_cached_stays_isolated_per_call():
    print("=== backtest_store.get_connection(':memory:') must NEVER be cached — every call is a genuinely separate, empty database ===")
    event_time = dt.datetime(2026, 9, 11, 12, 30, tzinfo=dt.timezone.utc)
    conn1 = store.get_connection(":memory:")
    record_prediction(
        conn1, "CPI m/m", "XAUUSD", event_time,
        probability=0.5, direction="neutral", confidence=0.3,
        article_count=1, contradiction_flag=False,
    )
    assert count_predictions(conn1, "CPI m/m", "XAUUSD", event_time) == 1
    conn1.close()
    conn2 = store.get_connection(":memory:")
    assert count_predictions(conn2, "CPI m/m", "XAUUSD", event_time) == 0
    conn2.close()
    print("PASS\n")


def _tier1_conn(tmp: str):
    return get_connection(Path(tmp) / "test.db")


_RELEASE = dt.datetime(2026, 11, 12, 13, 30, tzinfo=dt.timezone.utc)


def _log_tier1(conn, direction: str, logged_at: dt.datetime, event_time: dt.datetime = _RELEASE) -> int:
    return record_tier1_prediction(
        conn, "PPI m/m", "XAUUSD", event_time, value="v", confidence="Likely", source="BLS",
        predicted_direction=direction, logged_at_utc=logged_at,
    )


def test_tier1_bulk_ignores_a_row_logged_after_the_release():
    key = ("PPI m/m", "XAUUSD", _RELEASE.isoformat())
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        _log_tier1(conn, "bullish", dt.datetime(2026, 11, 10, 8, 0, tzinfo=dt.timezone.utc))
        _log_tier1(conn, "bearish", dt.datetime(2026, 11, 12, 14, 0, tzinfo=dt.timezone.utc))
        assert get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"])[key].predicted_direction == "bullish"
        conn.close()
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        _log_tier1(conn, "bearish", dt.datetime(2026, 11, 12, 14, 0, tzinfo=dt.timezone.utc))
        assert get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"]) == {}
        _log_tier1(conn, "neutral", _RELEASE)   # exactly at the release is kept
        assert get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"])[key].predicted_direction == "neutral"
        conn.close()


def test_tier1_bulk_compares_naive_and_offset_stamps_as_instants():
    naive_event = dt.datetime(2026, 11, 12, 13, 30)
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        _log_tier1(conn, "bearish", dt.datetime(2026, 11, 12, 13, 31, tzinfo=dt.timezone.utc), naive_event)
        assert get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"]) == {}
        _log_tier1(conn, "bullish",
                   dt.datetime(2026, 11, 12, 15, 29, tzinfo=dt.timezone(dt.timedelta(hours=2))), naive_event)
        rows = get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"])
        assert [r.predicted_direction for r in rows.values()] == ["bullish"]
        conn.close()


def test_single_tier1_getter_has_the_same_as_of_guard_and_a_source_filter():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        before = dt.datetime(2026, 11, 10, 8, 0, tzinfo=dt.timezone.utc)
        record_tier1_prediction(conn, "PPI m/m", "XAUUSD", _RELEASE, "v", "Likely", "src-a", "bullish", before)
        record_tier1_prediction(conn, "PPI m/m", "XAUUSD", _RELEASE, "v", "Likely", "src-b", "bearish",
                                before + dt.timedelta(hours=1))
        record_tier1_prediction(conn, "PPI m/m", "XAUUSD", _RELEASE, "v", "Likely", "src-a", "neutral",
                                _RELEASE + dt.timedelta(minutes=5))
        got = get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", _RELEASE)
        assert got.predicted_direction == "bearish"
        got_a = get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", _RELEASE, source="src-a")
        assert got_a.predicted_direction == "bullish"
        assert get_latest_tier1_prediction_for_occurrence(conn, "PPI m/m", "XAUUSD", _RELEASE, source="nope") is None
        conn.close()


def test_record_late_check_outcome_same_and_changed():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        call_id = _log_tier1(conn, "bullish", dt.datetime(2026, 11, 2, 6, 0, tzinfo=dt.timezone.utc))
        when = dt.datetime(2026, 11, 9, 6, 6, tzinfo=dt.timezone.utc)
        record_tier1_late_check(conn, "PPI m/m", "XAUUSD", _RELEASE, "v", "Likely", "bullish", "BLS",
                                "stale_call", when)
        record_tier1_late_check(conn, "PPI m/m", "XAUUSD", _RELEASE, "v2", "Likely", "bearish", "BLS",
                                "release_within_24h", when + dt.timedelta(days=2))
        checks = get_tier1_late_checks_for_occurrence(conn, "PPI m/m", "XAUUSD", _RELEASE)
        assert [c.outcome for c in checks] == ["same", "changed"]
        assert [c.reason for c in checks] == ["stale_call", "release_within_24h"]
        assert all(c.call_of_record_id == call_id and c.call_direction == "bullish" for c in checks)
        conn.close()


def test_record_late_check_never_writes_tier1_predictions():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        _log_tier1(conn, "bullish", dt.datetime(2026, 11, 2, 6, 0, tzinfo=dt.timezone.utc))
        before = get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"])
        for minute in (0, 5):
            record_tier1_late_check(conn, "PPI m/m", "XAUUSD", _RELEASE, "v", "Likely", "bearish", "BLS",
                                    "stale_call", dt.datetime(2026, 11, 9, 6, minute, tzinfo=dt.timezone.utc))
        assert conn.execute("SELECT COUNT(*) FROM tier1_predictions").fetchone()[0] == 1
        assert get_latest_tier1_predictions_bulk(conn, ["PPI m/m"], ["XAUUSD"]) == before
        conn.close()


def test_record_late_check_refuses_no_call_naive_or_post_release_time_and_bad_values():
    import pytest
    ok = dt.datetime(2026, 11, 9, 6, 6, tzinfo=dt.timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)

        def late(**kw):
            args = dict(new_value="v", new_confidence="Likely", new_direction="bullish", source="BLS",
                        reason="stale_call", checked_at_utc=ok)
            args.update(kw)
            return record_tier1_late_check(conn, "PPI m/m", "XAUUSD", _RELEASE, **args)

        with pytest.raises(ValueError):
            late()                                    # no call of record yet
        _log_tier1(conn, "bullish", dt.datetime(2026, 11, 2, 6, 0, tzinfo=dt.timezone.utc))
        with pytest.raises(ValueError):
            late(checked_at_utc=dt.datetime(2026, 11, 9, 6, 6))             # naive
        with pytest.raises(ValueError):
            late(checked_at_utc=_RELEASE + dt.timedelta(minutes=1))         # after the release
        with pytest.raises(ValueError):
            late(new_confidence="Sure")
        with pytest.raises(ValueError):
            late(new_direction="sideways")
        with pytest.raises(ValueError):
            late(reason="boredom")
        assert conn.execute("SELECT COUNT(*) FROM tier1_late_checks").fetchone()[0] == 0
        conn.close()


def test_latest_late_checks_bulk_newest_wins_per_occurrence():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _tier1_conn(tmp)
        _log_tier1(conn, "bullish", dt.datetime(2026, 11, 2, 6, 0, tzinfo=dt.timezone.utc))
        first = dt.datetime(2026, 11, 9, 6, 6, tzinfo=dt.timezone.utc)
        record_tier1_late_check(conn, "PPI m/m", "XAUUSD", _RELEASE, "a", "Likely", "bullish", "BLS",
                                "stale_call", first)
        record_tier1_late_check(conn, "PPI m/m", "XAUUSD", _RELEASE, "b", "Likely", "bearish", "BLS",
                                "release_within_24h", first + dt.timedelta(days=2))
        got = get_latest_tier1_late_checks_bulk(conn, ["PPI m/m", "CPI m/m"], ["XAUUSD", "US30"])
        assert list(got) == [("PPI m/m", "XAUUSD", _RELEASE.isoformat())]
        assert got[("PPI m/m", "XAUUSD", _RELEASE.isoformat())].new_value == "b"
        assert get_latest_tier1_late_checks_bulk(conn, [], ["XAUUSD"]) == {}
        conn.close()



# --- B6 (2026-10-22): append-only per-prediction article evidence table. ---

def _evidence_rows():
    base = dict(source="Wire", source_type="test", published_utc="2026-08-12T10:00:00+00:00")
    return [
        dict(base, title="A", url="https://a.test/1", status="included", reason=None, usd_sentiment=0.4,
             trust_weight=0.8, time_weight=0.9, combined_weight=0.72, weight_pct=60.0, matched_terms=["<native_sentiment>"]),
        dict(base, title="B", url="https://a.test/2", status="included", reason="redundancy_discount", usd_sentiment=-0.2,
             trust_weight=0.8, time_weight=0.6, combined_weight=0.48, weight_pct=40.0, matched_terms=[]),
        dict(base, title="C", url="https://a.test/3", status="excluded", reason="foreign_cb", usd_sentiment=None,
             trust_weight=None, time_weight=None, combined_weight=None, weight_pct=None, matched_terms=[]),
    ]


def test_contributions_table_created_additively():
    print("=== backtest_store: B6 -- evidence table is added to an old DB without touching existing rows ===")
    schema = store._SCHEMA
    start = schema.index("CREATE TABLE IF NOT EXISTS prediction_article_contributions")
    old_schema = schema[:start]
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "old.db"
        raw = sqlite3.connect(db_path)
        raw.executescript(old_schema)
        raw.execute(
            "INSERT INTO predictions (event_title, instrument, event_time_utc, scored_at_utc, probability, direction, "
            "confidence, article_count, contradiction_flag) VALUES ('CPI m/m','XAUUSD','2026-08-12T12:30:00+00:00',"
            "'2026-08-12T10:00:00+00:00',0.6,'bullish',0.5,3,0)"
        )
        raw.commit()
        raw.close()
        store._schema_ready_paths.discard(str(db_path.resolve()))
        conn = get_connection(db_path)
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        indexes = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert "prediction_article_contributions" in tables
        assert "idx_pac_occurrence" in indexes
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 1
        conn.close()
    print("PASS\n")


def test_record_contributions_idempotent():
    print("=== backtest_store: B6 -- recording the same evidence twice inserts nothing the second time ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        pid = record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.6, "bullish", 0.5, 2, False)
        rows = _evidence_rows()
        assert record_prediction_article_contributions(conn, pid, "CPI m/m", event_time, "XAUUSD", rows) == 3
        assert record_prediction_article_contributions(conn, pid, "CPI m/m", event_time, "XAUUSD", rows) == 0
        assert conn.execute("SELECT COUNT(*) FROM prediction_article_contributions").fetchone()[0] == 3
        bad = dict(rows[0], title="Z", status="maybe")
        try:
            record_prediction_article_contributions(conn, pid, "CPI m/m", event_time, "XAUUSD", [bad])
            raise AssertionError("invalid status should raise")
        except sqlite3.IntegrityError:
            pass
        conn.close()
    print("PASS\n")


def test_final_pre_event_ignores_post_release_prediction():
    print("=== backtest_store: B6 -- the final pre-event evidence is the last prediction at or before the release ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        ids = {}
        for label, delta in (("a", -120), ("b", -10), ("c", 5)):
            ids[label] = record_prediction(
                conn, "CPI m/m", "XAUUSD", event_time, 0.6, "bullish", 0.5, 2, False,
                scored_at_utc=event_time + dt.timedelta(minutes=delta),
            )
            row = dict(_evidence_rows()[0], title=f"row-{label}", url=f"https://a.test/{label}")
            record_prediction_article_contributions(conn, ids[label], "CPI m/m", event_time, "XAUUSD", [row])
        final = get_final_pre_event_article_contributions(conn, "CPI m/m", "XAUUSD", event_time)
        assert [r.title for r in final] == ["row-b"]
        assert final[0].prediction_id == ids["b"]
        assert get_final_pre_event_article_contributions(conn, "CPI m/m", "US30", event_time) == []
        conn.close()
    print("PASS\n")


def test_contribution_row_dataclass_fields():
    print("=== backtest_store: B6 -- evidence rows expose matched_terms as a list and NULL weights as None ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        event_time = dt.datetime(2026, 8, 12, 12, 30, tzinfo=UTC_TZ)
        pid = record_prediction(conn, "CPI m/m", "XAUUSD", event_time, 0.6, "bullish", 0.5, 2, False)
        record_prediction_article_contributions(conn, pid, "CPI m/m", event_time, "XAUUSD", _evidence_rows())
        got = get_prediction_article_contributions(conn, pid)
        assert [r.title for r in got] == ["A", "B", "C"]   # included by weight desc, then excluded
        assert isinstance(got[0], PredictionArticleContribution)
        assert got[0].matched_terms == ["<native_sentiment>"]
        assert got[1].reason == "redundancy_discount"
        excl = got[2]
        assert excl.status == "excluded" and excl.reason == "foreign_cb"
        assert excl.usd_sentiment is None and excl.combined_weight is None and excl.weight_pct is None
        assert excl.matched_terms == []
        assert excl.event_title == "CPI m/m" and excl.instrument == "XAUUSD"
        assert excl.event_time_utc == event_time.isoformat()
        conn.close()
    print("PASS\n")


def test_pre_release_prediction_is_the_last_row_strictly_before_the_release():
    print("=== backtest_store: get_pre_release_prediction_for_occurrence returns the last row strictly before the release ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "test.db")
        event_time = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC_TZ)
        for hours, probability, direction in ((-6, 0.6, "bullish"), (-1, 0.7, "bullish"), (0, 0.4, "bearish"), (1, 0.3, "bearish")):
            record_prediction(conn, "AHE", "XAUUSD", event_time, probability, direction, 0.5, 40, False,
                              scored_at_utc=event_time + dt.timedelta(hours=hours))

        pre_release = store.get_pre_release_prediction_for_occurrence(conn, "AHE", "XAUUSD", event_time)

        assert pre_release is not None and pre_release.probability == 0.7 and pre_release.direction == "bullish"
        # The unbounded reader is unchanged: anything that wants the newest row still gets it.
        assert store.get_latest_prediction_for_occurrence(conn, "AHE", "XAUUSD", event_time).probability == 0.3
        conn.close()
    print("PASS\n")


def test_pre_release_prediction_compares_instants_not_strings():
    print("=== backtest_store: the pre-release cut compares instants, so another stored offset cannot slip past it ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "test.db")
        event_time = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC_TZ)
        sast = dt.timezone(dt.timedelta(hours=2))
        # 15:00+02:00 is 13:00 UTC: before the release as an instant, after it as text.
        record_prediction(conn, "AHE", "XAUUSD", event_time, 0.6, "bullish", 0.5, 40, False,
                          scored_at_utc=dt.datetime(2026, 11, 6, 15, 0, tzinfo=sast))
        record_prediction(conn, "AHE", "XAUUSD", event_time, 0.3, "bearish", 0.5, 40, False,
                          scored_at_utc=dt.datetime(2026, 11, 6, 15, 36, tzinfo=sast))

        pre_release = store.get_pre_release_prediction_for_occurrence(conn, "AHE", "XAUUSD", event_time)

        assert pre_release is not None and pre_release.direction == "bullish"
        conn.close()
    print("PASS\n")


def test_pre_release_prediction_is_none_without_a_pre_release_row_and_stays_on_its_occurrence():
    print("=== backtest_store: no pre-release row means None, and an earlier occurrence never fills the gap ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "test.db")
        october = dt.datetime(2026, 10, 2, 12, 30, tzinfo=UTC_TZ)
        november = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC_TZ)
        record_prediction(conn, "AHE", "XAUUSD", october, 0.6, "bullish", 0.5, 40, False,
                          scored_at_utc=october - dt.timedelta(hours=1))
        record_prediction(conn, "AHE", "XAUUSD", november, 0.3, "bearish", 0.5, 40, False,
                          scored_at_utc=november + dt.timedelta(minutes=6))

        assert store.get_pre_release_prediction_for_occurrence(conn, "AHE", "XAUUSD", november) is None
        conn.close()
    print("PASS\n")


def test_pre_release_print_prediction_is_the_last_row_strictly_before_the_release():
    print("=== backtest_store: get_pre_release_print_prediction returns the last print call strictly before the release ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "test.db")
        event_time = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC_TZ)
        assert store.get_pre_release_print_prediction(conn, "AHE", event_time) is None

        store.record_print_prediction_if_changed(conn, "AHE", event_time, PrintCall(direction="lower", confidence=0.6, article_count=30),
                                                 now=event_time - dt.timedelta(hours=1))
        store.record_print_prediction_if_changed(conn, "AHE", event_time, PrintCall(direction="higher", confidence=0.7, article_count=31),
                                                 now=event_time)

        assert store.get_pre_release_print_prediction(conn, "AHE", event_time).predicted_vs_forecast == "lower"
        # The write gate must keep comparing against the true latest row, or an unchanged call would rewrite.
        assert store.get_latest_print_prediction(conn, "AHE", event_time).predicted_vs_forecast == "higher"
        conn.close()
    print("PASS\n")


def test_pre_release_prediction_history_is_one_occurrence_most_recent_first():
    print("=== backtest_store: get_pre_release_prediction_history is this occurrence's pre-release rows only, newest first ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "test.db")
        october = dt.datetime(2026, 10, 2, 12, 30, tzinfo=UTC_TZ)
        november = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC_TZ)
        record_prediction(conn, "AHE", "XAUUSD", october, 0.55, "bullish", 0.5, 40, False,
                          scored_at_utc=october - dt.timedelta(hours=1))
        for hours, probability, direction in ((-6, 0.6, "bullish"), (-1, 0.7, "bullish"), (1, 0.3, "bearish")):
            record_prediction(conn, "AHE", "XAUUSD", november, probability, direction, 0.5, 40, False,
                              scored_at_utc=november + dt.timedelta(hours=hours))

        progression = store.get_pre_release_prediction_history(conn, "AHE", "XAUUSD", november)

        assert [p.probability for p in progression] == [0.7, 0.6]
        conn.close()
    print("PASS\n")


# --- Hindsight guard (2026-12-15): a news prediction for an occurrence exists only if
# it was scored strictly before the release. Every reader below returns the last such
# row for that exact occurrence, or nothing -- never a post-release (hindsight) row. ---

_NOV = dt.datetime(2026, 11, 13, 13, 30, tzinfo=UTC_TZ)
_DEC = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)


def _at(event_time, minutes):
    return event_time + dt.timedelta(minutes=minutes)


def test_pre_release_latest_two_bulk_is_occurrence_keyed_and_drops_hindsight():
    print("=== backtest_store: hindsight -- pre-release bulk read keys by occurrence and never returns a post-release row ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        # Core PPI: only last month's rows exist, the newest of them post-release.
        record_prediction(conn, "Core PPI m/m", "XAUUSD", _NOV, 0.55, "bullish", 0.3, 4, False, scored_at_utc=_at(_NOV, -1440))
        record_prediction(conn, "Core PPI m/m", "XAUUSD", _NOV, 0.50, "neutral", 0.1, 3, False, scored_at_utc=_at(_NOV, -40))
        record_prediction(conn, "Core PPI m/m", "XAUUSD", _NOV, 0.60, "bullish", 0.2, 0, False, scored_at_utc=_at(_NOV, 21))
        # PPI: this month, a naive row stamped exactly at the release (a string compare
        # would call it "earlier" than the +00:00 event time) and one a second before.
        naive_release = _DEC.replace(tzinfo=None)
        record_prediction(conn, "PPI m/m", "XAUUSD", _DEC, 0.40, "bearish", 0.3, 6, False,
                          scored_at_utc=naive_release - dt.timedelta(seconds=1))
        record_prediction(conn, "PPI m/m", "XAUUSD", _DEC, 0.70, "bullish", 0.3, 6, False, scored_at_utc=naive_release)

        bulk = store.get_pre_release_latest_two_predictions_bulk(conn, ["Core PPI m/m", "PPI m/m"], ["XAUUSD"])

        assert ("Core PPI m/m", "XAUUSD", _DEC.isoformat()) not in bulk, "last month's row must never stand in for this month"
        nov = bulk[("Core PPI m/m", "XAUUSD", _NOV.isoformat())]
        assert [p.direction for p in nov] == ["neutral", "bullish"], "the post-release bullish row must be dropped"
        assert [p.probability for p in nov] == [0.50, 0.55]
        dec = bulk[("PPI m/m", "XAUUSD", _DEC.isoformat())]
        assert [p.direction for p in dec] == ["bearish"], "a row stamped exactly at the release is hindsight, naive or not"
        assert store.get_pre_release_latest_two_predictions_bulk(conn, [], ["XAUUSD"]) == {}
        conn.close()
    print("PASS\n")


def test_print_predictions_bulk_drops_post_release_row():
    print("=== backtest_store: hindsight -- the print-call bulk read ignores a row scored after the release ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        store.record_print_prediction_if_changed(conn, "Core PCE Price Index m/m", _NOV, PrintCall("higher", 0.6, 5), now=_at(_NOV, -60))
        store.record_print_prediction_if_changed(conn, "Core PCE Price Index m/m", _NOV, PrintCall("lower", 0.6, 5), now=_at(_NOV, 90))
        bulk = store.get_latest_print_predictions_bulk(conn, ["Core PCE Price Index m/m"])
        assert bulk[("Core PCE Price Index m/m", _NOV.isoformat())].predicted_vs_forecast == "higher"

        store.record_print_prediction_if_changed(conn, "Retail Sales m/m", _NOV, PrintCall("lower", 0.6, 5), now=_at(_NOV, 0))
        assert store.get_latest_print_predictions_bulk(conn, ["Retail Sales m/m"]) == {}, "post-release only -> no call"
        conn.close()
    print("PASS\n")


def test_kalshi_reads_bulk_drops_post_release_row():
    print("=== backtest_store: hindsight -- the Kalshi bulk read ignores a read taken after the release ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        before = _FakeKalshiRead(strike=0.2, implied_direction="higher", implied_probability=0.6, open_interest=100.0)
        after = _FakeKalshiRead(strike=0.2, implied_direction="lower", implied_probability=0.9, open_interest=100.0)
        store.record_kalshi_read_if_changed(conn, "PPI m/m", _NOV, before, now=_at(_NOV, -30))
        store.record_kalshi_read_if_changed(conn, "PPI m/m", _NOV, after, now=_at(_NOV, 5))
        bulk = store.get_latest_kalshi_reads_bulk(conn, ["PPI m/m"])
        assert bulk[("PPI m/m", _NOV.isoformat())].implied_direction == "higher"
        conn.close()
    print("PASS\n")


def test_prediction_history_drops_post_release_rows_of_every_occurrence():
    print("=== backtest_store: hindsight -- the title-wide progression keeps every occurrence's pre-release rows, no post-release ones ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        record_prediction(conn, "PPI m/m", "XAUUSD", _NOV, 0.50, "neutral", 0.1, 3, False, scored_at_utc=_at(_NOV, -40))
        record_prediction(conn, "PPI m/m", "XAUUSD", _NOV, 0.60, "bullish", 0.2, 0, False, scored_at_utc=_at(_NOV, 21))
        record_prediction(conn, "PPI m/m", "XAUUSD", _DEC, 0.70, "bullish", 0.3, 2, False, scored_at_utc=_at(_DEC, -2000))
        record_prediction(conn, "PPI m/m", "XAUUSD", _DEC, 0.30, "bearish", 0.3, 2, False, scored_at_utc=_at(_DEC, 10))
        history = get_prediction_history(conn, "PPI m/m", "XAUUSD")
        assert [(p.event_time_utc, p.probability) for p in history] == [
            (_DEC.isoformat(), 0.70), (_NOV.isoformat(), 0.50),
        ]
        conn.close()
    print("PASS\n")


def test_confirmed_cases_grade_the_pre_release_call_not_hindsight():
    print("=== backtest_store: hindsight -- the report grades the last pre-release call; post-only occurrences are not graded; seeded rows at the release still count ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        # Pre-release call bullish, a later post-release row bearish, outcome bearish:
        # graded on the bullish call (wrong), not the hindsight row (right).
        record_prediction(conn, "Core CPI y/y", "XAUUSD", _NOV, 0.62, "bullish", 0.3, 9, False, scored_at_utc=_at(_NOV, -30))
        record_prediction(conn, "Core CPI y/y", "XAUUSD", _NOV, 0.35, "bearish", 0.3, 9, False, scored_at_utc=_at(_NOV, 15))
        record_outcome(conn, "Core CPI y/y", "XAUUSD", _NOV, "bearish", "gold fell")
        # Only a post-release row: never a prediction, so never graded.
        record_prediction(conn, "Retail Sales m/m", "XAUUSD", _NOV, 0.60, "bullish", 0.3, 4, False, scored_at_utc=_at(_NOV, 5))
        record_outcome(conn, "Retail Sales m/m", "XAUUSD", _NOV, "bullish", "gold rose")
        # Seeded rows are stamped exactly at the release and keep counting (owner ruling).
        record_prediction(conn, "NFP", "XAUUSD", _NOV, 0.40, "bearish", 0.3, 4, False, scored_at_utc=_NOV, source="seeded")
        record_outcome(conn, "NFP", "XAUUSD", _NOV, "bearish", "gold fell")

        cases = {p.event_title: (p, o) for p, o in get_all_confirmed_cases(conn)}
        assert set(cases) == {"Core CPI y/y", "NFP"}
        assert cases["Core CPI y/y"][0].direction == "bullish"
        assert cases["NFP"][0].source == "seeded"
        conn.close()
    print("PASS\n")


def test_awaiting_outcome_surfaces_pre_release_row_and_skips_post_only():
    print("=== backtest_store: hindsight -- the outcome queue shows the pre-release call, skips post-only occurrences, keeps seeded ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        now = _at(_NOV, 600)
        record_prediction(conn, "Core CPI y/y", "XAUUSD", _NOV, 0.62, "bullish", 0.3, 9, False, scored_at_utc=_at(_NOV, -30))
        record_prediction(conn, "Core CPI y/y", "XAUUSD", _NOV, 0.35, "bearish", 0.3, 9, False, scored_at_utc=_at(_NOV, 15))
        record_prediction(conn, "Retail Sales m/m", "XAUUSD", _NOV, 0.60, "bullish", 0.3, 4, False, scored_at_utc=_at(_NOV, 5))
        record_prediction(conn, "NFP", "XAUUSD", _NOV, 0.40, "bearish", 0.3, 4, False, scored_at_utc=_NOV, source="seeded")

        awaiting = {p.event_title: p for p in get_predictions_awaiting_outcome(conn, now=now)}
        assert set(awaiting) == {"Core CPI y/y", "NFP"}
        assert awaiting["Core CPI y/y"].direction == "bullish"
        conn.close()
    print("PASS\n")


def test_final_pre_event_evidence_is_strict_and_instant_based():
    print("=== backtest_store: hindsight -- final pre-event evidence excludes a row stamped exactly at the release, naive or offset ===")
    with tempfile.TemporaryDirectory() as tmp:
        conn = get_connection(Path(tmp) / "t.db")
        naive_release = _NOV.replace(tzinfo=None)
        before = record_prediction(conn, "CPI m/m", "XAUUSD", _NOV, 0.6, "bullish", 0.5, 2, False,
                                   scored_at_utc=naive_release - dt.timedelta(minutes=1))
        at_release = record_prediction(conn, "CPI m/m", "XAUUSD", _NOV, 0.6, "bearish", 0.5, 2, False, scored_at_utc=naive_release)
        for pid, label in ((before, "before"), (at_release, "at")):
            row = dict(_evidence_rows()[0], title=f"row-{label}", url=f"https://a.test/{label}")
            record_prediction_article_contributions(conn, pid, "CPI m/m", _NOV, "XAUUSD", [row])
        final = get_final_pre_event_article_contributions(conn, "CPI m/m", "XAUUSD", _NOV)
        assert [r.title for r in final] == ["row-before"]
        conn.close()
    print("PASS\n")


if __name__ == "__main__":
    test_record_and_count_predictions()
    test_count_predictions_scoped_to_event_occurrence_not_just_title()
    test_awaiting_outcome_uses_latest_snapshot_and_excludes_confirmed()
    test_record_outcome_rejects_invalid_actual_direction()
    test_dismissed_prediction_stops_appearing_in_awaiting_outcome()
    test_dismissing_an_already_confirmed_pair_is_rejected()
    test_get_latest_prediction_returns_most_recent_snapshot()
    test_get_latest_prediction_breaks_scored_at_ties_by_id()
    test_get_latest_prediction_returns_none_when_nothing_recorded()
    test_get_latest_two_predictions_returns_most_recent_first()
    test_get_latest_two_predictions_returns_one_row_when_only_one_recorded()
    test_get_latest_two_predictions_empty_when_nothing_recorded()
    test_confirmed_cases_joins_latest_prediction_with_outcome()
    test_record_check_and_count_recent_checks()
    test_get_last_check_utc_returns_none_with_no_checks_logged()
    test_get_last_check_utc_returns_the_most_recent_timestamp()
    test_record_print_prediction_if_changed_writes_first_call()
    test_record_print_prediction_if_changed_skips_identical_call()
    test_record_print_prediction_if_changed_writes_on_direction_flip()
    test_get_latest_print_prediction_none_when_nothing_recorded()
    test_get_latest_print_prediction_is_scoped_to_occurrence_not_title()
    test_get_latest_prediction_for_occurrence_scoped_not_title_leak()
    test_pre_release_prediction_is_the_last_row_strictly_before_the_release()
    test_pre_release_prediction_compares_instants_not_strings()
    test_pre_release_prediction_is_none_without_a_pre_release_row_and_stays_on_its_occurrence()
    test_pre_release_print_prediction_is_the_last_row_strictly_before_the_release()
    test_pre_release_prediction_history_is_one_occurrence_most_recent_first()
    test_get_outcome_returns_none_when_unconfirmed()
    test_get_outcome_returns_confirmed_outcome()
    test_record_kalshi_read_if_changed_writes_first_read()
    test_record_kalshi_read_if_changed_skips_identical_direction()
    test_record_kalshi_read_if_changed_writes_on_direction_flip()
    test_kalshi_read_small_move_or_identical_read_is_skipped()
    test_kalshi_read_five_point_move_is_written()
    test_kalshi_read_changed_strike_is_written()
    test_kalshi_read_direction_flip_is_written_below_the_minimum_change()
    test_kalshi_read_slow_drift_is_measured_from_the_last_stored_row()
    test_kalshi_read_without_odds_keeps_the_direction_only_rule()
    test_record_kalshi_read_replaces_an_old_single_strike_row_on_the_same_direction()
    test_kalshi_split_columns_are_added_to_an_old_database()
    test_get_latest_kalshi_read_scoped_to_occurrence_not_title()
    test_get_latest_kalshi_read_none_when_nothing_recorded()
    test_record_prediction_defaults_to_live_source()
    test_record_prediction_accepts_explicit_seeded_source()
    test_record_print_prediction_if_changed_source_param()
    test_record_outcome_source_param()
    test_get_connection_migrates_all_four_source_columns()
    test_record_prediction_stores_and_round_trips_top_contributions()
    test_record_prediction_without_top_contributions_round_trips_empty_list()
    test_record_prediction_stores_and_round_trips_confidence_multipliers()
    test_record_prediction_without_confidence_multipliers_round_trips_empty_dict()
    test_get_prediction_history_returns_full_progression_most_recent_first()
    test_get_prediction_history_respects_limit()
    test_record_and_get_tier1_prediction_round_trip()
    test_get_tier1_prediction_returns_none_when_never_logged()
    test_record_tier1_prediction_rejects_invalid_confidence()
    test_record_tier1_prediction_rejects_invalid_direction()
    test_tier1_prediction_scoped_per_instrument()
    test_tier1_prediction_scoped_per_occurrence_not_just_title()
    test_latest_tier1_prediction_wins_on_multiple_logs()
    test_get_connection_skips_migration_on_second_open_of_same_path()
    test_get_connection_memory_path_never_cached_stays_isolated_per_call()
    test_tier1_bulk_ignores_a_row_logged_after_the_release()
    test_tier1_bulk_compares_naive_and_offset_stamps_as_instants()
    test_single_tier1_getter_has_the_same_as_of_guard_and_a_source_filter()
    test_record_late_check_outcome_same_and_changed()
    test_record_late_check_never_writes_tier1_predictions()
    test_record_late_check_refuses_no_call_naive_or_post_release_time_and_bad_values()
    test_latest_late_checks_bulk_newest_wins_per_occurrence()
    test_contributions_table_created_additively()
    test_record_contributions_idempotent()
    test_final_pre_event_ignores_post_release_prediction()
    test_contribution_row_dataclass_fields()
    test_pre_release_latest_two_bulk_is_occurrence_keyed_and_drops_hindsight()
    test_print_predictions_bulk_drops_post_release_row()
    test_kalshi_reads_bulk_drops_post_release_row()
    test_prediction_history_drops_post_release_rows_of_every_occurrence()
    test_confirmed_cases_grade_the_pre_release_call_not_hindsight()
    test_awaiting_outcome_surfaces_pre_release_row_and_skips_post_only()
    test_final_pre_event_evidence_is_strict_and_instant_based()
    print("All backtest_store tests passed.")
