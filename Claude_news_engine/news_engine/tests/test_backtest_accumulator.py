"""
Tests for scoring/backtest_accumulator.py — no live network, calendar/
article fetching and scoring are all mocked.
"""
import contextlib
import io
import sys
import os
import tempfile
import datetime as dt
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import UTC_TZ, PRE_EVENT_WINDOW_HOURS, ACCUMULATOR_MEDIUM_ALLOWLIST
from data_layer.calendar_feed import EconomicEvent
from data_layer.event_context import EventNewsBundle
from data_layer.cot_positioning import CotPositioningRead
from scoring.probability_engine import Direction, ProbabilityResult, ArticleContribution
from data_layer.news_feed import NewsArticle
import scoring.backtest_accumulator as accumulator
import scoring.backtest_store as store
import scoring.print_direction as accumulator_print_direction
import data_layer.kalshi_feed as accumulator_kalshi_feed
import webapp.store as webapp_store

# This whole file exercises the accumulator's OWN logic (calendar
# filtering, precursor lookup, Kalshi resolution, material-change
# gating, etc.) — none of it tests the R5 macro-backdrop cross-check
# itself (that's covered directly in tests/test_macro_backdrop.py and
# tests/test_probability_engine.py). Patched module-wide, unscoped, so
# every one of this file's ~30 run_accumulator_cycle() call sites never
# makes a real live FRED call, regardless of whether FRED_API_KEY
# happens to be set in the environment this suite runs in. Deliberately
# not stopped — this file runs standalone (its own process, `python
# tests/test_backtest_accumulator.py`), never inside a shared pytest
# session where a leaked patch could bleed into another file's tests.
patch.object(accumulator, "get_macro_backdrop_read", return_value=None).start()


def _fake_event(hours_from_now, now, title="Test Event", impact="High"):
    return EconomicEvent(
        title=title, country="USD", impact=impact,
        event_time_utc=now + dt.timedelta(hours=hours_from_now),
        forecast="1.0%", actual=None,
    )


def _bundle(event, articles, now=None):
    now = now or dt.datetime.now(UTC_TZ)
    return EventNewsBundle(event=event, articles=articles, as_of_utc=now)


def _fake_result(probability=0.7, direction=Direction.BULLISH):
    return ProbabilityResult(
        instrument="XAUUSD", as_of_utc=dt.datetime.now(UTC_TZ),
        aggregate_usd_sentiment=0.3, instrument_score=-0.3,
        probability=probability, direction=direction, confidence=0.5,
        article_count=5, contradiction_flag=False, contradiction_note=None,
    )


def test_interval_far_when_nothing_active():
    print("=== accumulator interval: FAR (12h) when no events, or nothing within the pre-event window ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    assert accumulator.compute_accumulator_interval_seconds(None, now=now) == accumulator.FAR_INTERVAL_SECONDS
    assert accumulator.compute_accumulator_interval_seconds([], now=now) == accumulator.FAR_INTERVAL_SECONDS
    far_event = _fake_event(hours_from_now=PRE_EVENT_WINDOW_HOURS + 10, now=now)
    assert accumulator.compute_accumulator_interval_seconds([far_event], now=now) == accumulator.FAR_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_hourly_once_within_pre_event_window():
    print("=== accumulator interval: HOURLY baseline once an event is within its pre-event window, still outside 24h ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    event = _fake_event(hours_from_now=PRE_EVENT_WINDOW_HOURS - 5, now=now)  # inside the pre-event window, outside 24h
    assert accumulator.compute_accumulator_interval_seconds([event], now=now) == accumulator.HOURLY_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_tighter_day_of_event():
    print("=== accumulator interval: tighter (15min) once an event is within 24h, outside the final hour ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    event = _fake_event(hours_from_now=10, now=now)
    assert accumulator.compute_accumulator_interval_seconds([event], now=now) == accumulator.DAY_OF_EVENT_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_final_within_1h_or_grace():
    print("=== accumulator interval: FINAL (5min) within the final hour, and briefly after a scheduled release ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    soon = _fake_event(hours_from_now=0.5, now=now)
    assert accumulator.compute_accumulator_interval_seconds([soon], now=now) == accumulator.FINAL_INTERVAL_SECONDS
    just_passed = _fake_event(hours_from_now=-0.25, now=now)
    assert accumulator.compute_accumulator_interval_seconds([just_passed], now=now) == accumulator.FINAL_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_budget_fallback_applies_to_hourly_and_day_of_event_only():
    print("=== accumulator interval: budget fallback (1h) kicks in once the rolling check count hits the threshold ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    over_budget = accumulator.DAILY_CHECK_BUDGET_THRESHOLD

    hourly_event = _fake_event(hours_from_now=PRE_EVENT_WINDOW_HOURS - 5, now=now)
    interval = accumulator.compute_accumulator_interval_seconds([hourly_event], now=now, recent_check_count=over_budget)
    assert interval == accumulator.BUDGET_FALLBACK_INTERVAL_SECONDS, "hourly tier must back off once over budget"

    day_of_event = _fake_event(hours_from_now=10, now=now)
    interval = accumulator.compute_accumulator_interval_seconds([day_of_event], now=now, recent_check_count=over_budget)
    assert interval == accumulator.BUDGET_FALLBACK_INTERVAL_SECONDS, "day-of-event tier must also back off once over budget"

    # The FINAL tier is always exempt — missing the check right before an
    # actual release is worse than a little extra article-fetch spend.
    final_event = _fake_event(hours_from_now=0.5, now=now)
    interval = accumulator.compute_accumulator_interval_seconds([final_event], now=now, recent_check_count=over_budget)
    assert interval == accumulator.FINAL_INTERVAL_SECONDS, "the final-hour tier must NEVER be throttled by the check budget"

    # Under budget — no throttling, normal tiers apply.
    interval = accumulator.compute_accumulator_interval_seconds([hourly_event], now=now, recent_check_count=0)
    assert interval == accumulator.HOURLY_INTERVAL_SECONDS
    print("PASS\n")


def test_checks_every_cycle_regardless_of_how_far_out_the_event_is():
    print("=== accumulator: checks (fetches+scores) every cycle the event is active — no per-pair check budget or timing gate ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=60, now=now)  # far out (60h), well outside the old final-window gate

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()) as mock_score, \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            # Three cycles, all still far from the event — every one of
            # them must fetch+score. Real regression test: the old design
            # would only check once here (window entry) and go silent for
            # the rest of the pre-event window — exactly the gap observed
            # live (a full 24h with an identical scored_at_utc).
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(hours=1))
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(hours=2))

            assert mock_score.call_count == 3, f"expected a check on every cycle, got {mock_score.call_count}"
    print("PASS\n")


def test_no_cap_on_recorded_snapshots_multiple_material_changes_all_recorded():
    print("=== accumulator: no fixed cap on recorded snapshots — every material change gets written, however many there are ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=60, now=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "score_bundle", side_effect=[
                 _fake_result(probability=0.55, direction=Direction.BULLISH),   # cycle 1: first ever, always recorded
                 _fake_result(probability=0.70, direction=Direction.BULLISH),   # cycle 2: +15pp, material -> recorded
                 _fake_result(probability=0.30, direction=Direction.BEARISH),   # cycle 3: flip -> recorded
             ]), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            for i in range(3):
                accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(hours=i))

            conn = store.get_connection(db_path)
            assert store.count_predictions(conn, "Test Event", "XAUUSD", event.event_time_utc) == 3, \
                "the old design capped at 2 RECORDED snapshots total - three genuine material changes must all be recorded now"
            latest = store.get_latest_prediction(conn, "Test Event", "XAUUSD")
            assert latest.direction == "bearish" and abs(latest.probability - 0.30) < 1e-9
            conn.close()
    print("PASS\n")


def test_run_accumulator_cycle_logs_a_check_on_successful_fetch():
    print("=== accumulator: run_accumulator_cycle logs a check (record_check) on every successful article fetch ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            conn = store.get_connection(db_path)
            assert store.count_recent_checks(conn, since=now - dt.timedelta(hours=24)) == 0

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            assert store.count_recent_checks(conn, since=now - dt.timedelta(hours=24)) == 1
            conn.close()
    print("PASS\n")


def test_run_accumulator_cycle_does_not_log_a_check_on_failed_fetch():
    print("=== accumulator: a FAILED article fetch does not log a check — only successful fetches count against the budget ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", side_effect=Exception("article fetch blew up")):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            conn = store.get_connection(db_path)
            assert store.count_recent_checks(conn, since=now - dt.timedelta(hours=24)) == 0
            conn.close()
    print("PASS\n")


def test_unchanged_score_is_checked_but_not_recorded():
    print("=== accumulator: a re-check within the final window that finds NO material change is not recorded, but still checked ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "score_bundle", side_effect=[
                 _fake_result(probability=0.70, direction=Direction.BULLISH),  # cycle 1
                 _fake_result(probability=0.74, direction=Direction.BULLISH),  # cycle 2 — same direction, only +4pp, below threshold
             ]) as mock_score, \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            conn = store.get_connection(db_path)
            assert store.count_predictions(conn, "Test Event", "XAUUSD", event.event_time_utc) == 1

            near_now = event.event_time_utc - dt.timedelta(minutes=20)
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=near_now)
            assert mock_score.call_count == 2, "the second cycle must still fetch+score — supporting articles are checked, not skipped"
            assert store.count_predictions(conn, "Test Event", "XAUUSD", event.event_time_utc) == 1, \
                "a sub-threshold same-direction move is supporting, not material — must not be recorded"

            latest = store.get_latest_prediction(conn, "Test Event", "XAUUSD")
            assert latest.probability == 0.70, "the stored prediction must remain the ORIGINAL, unreplaced by the unrecorded check"
            conn.close()
    print("PASS\n")


def test_direction_flip_is_always_recorded_regardless_of_magnitude():
    print("=== accumulator: a direction flip is always material, even with a tiny probability change ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "score_bundle", side_effect=[
                 _fake_result(probability=0.55, direction=Direction.BULLISH),  # cycle 1
                 _fake_result(probability=0.56, direction=Direction.BEARISH),  # cycle 2 — tiny probability move, but direction FLIPPED
             ]), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            conn = store.get_connection(db_path)

            near_now = event.event_time_utc - dt.timedelta(minutes=20)
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=near_now)
            assert store.count_predictions(conn, "Test Event", "XAUUSD", event.event_time_utc) == 2, \
                "a direction flip must always be recorded, regardless of how small the probability move is"
            latest = store.get_latest_prediction(conn, "Test Event", "XAUUSD")
            assert latest.direction == "bearish"
            conn.close()
    print("PASS\n")


def _fake_article_contribution(title, combined_weight, usd_sentiment=0.5, published_utc=None, source="Reuters"):
    article = NewsArticle(
        title=title, summary="summary", source=source, source_type="rss_reuters_business",
        published_utc=published_utc or dt.datetime(2026, 8, 17, 12, 0, tzinfo=UTC_TZ),
        url=f"https://example.test/{title.replace(' ', '-')}",
    )
    return ArticleContribution(
        article=article, usd_sentiment=usd_sentiment, trust_weight=0.85, time_weight=1.0,
        combined_weight=combined_weight, matched_terms=["hawkish"],
    )


def test_build_top_contributions_ranks_by_weight_and_caps_at_limit():
    print("=== accumulator: _build_top_contributions ranks by combined_weight descending, capped at TOP_CONTRIBUTIONS_LIMIT (3) ===")
    contributions = [
        _fake_article_contribution("Low weight story", 0.1),
        _fake_article_contribution("Highest weight story", 0.9),
        _fake_article_contribution("Second weight story", 0.6),
        _fake_article_contribution("Third weight story", 0.4),
        _fake_article_contribution("Fifth, excluded story", 0.05),
    ]
    result = accumulator._build_top_contributions(contributions)
    assert len(result) == 3
    assert [r["title"] for r in result] == ["Highest weight story", "Second weight story", "Third weight story"]
    total = sum(c.combined_weight for c in contributions)
    assert abs(result[0]["weight_pct"] - (0.9 / total * 100)) < 0.05
    print("PASS\n")


def test_build_top_contributions_includes_usd_sentiment_and_url():
    print("=== accumulator: _build_top_contributions includes usd_sentiment and a real article url, not just title ===")
    contributions = [_fake_article_contribution("Only story", 0.7, usd_sentiment=-0.6)]
    result = accumulator._build_top_contributions(contributions)
    assert len(result) == 1
    assert result[0]["usd_sentiment"] == -0.6
    assert result[0]["url"] == "https://example.test/Only-story"
    assert result[0]["weight_pct"] == 100.0
    print("PASS\n")


def test_build_top_contributions_returns_empty_list_for_no_contributions():
    print("=== accumulator: _build_top_contributions returns [] (not fabricated) for an empty contribution list ===")
    assert accumulator._build_top_contributions([]) == []
    print("PASS\n")


def test_build_top_contributions_returns_empty_list_when_total_weight_is_zero():
    print("=== accumulator: _build_top_contributions returns [] when total weight is zero (e.g. every combined_weight is 0) ===")
    contributions = [_fake_article_contribution("Zero weight story", 0.0)]
    assert accumulator._build_top_contributions(contributions) == []
    print("PASS\n")


def test_build_confidence_multipliers_includes_only_real_signals():
    print("=== accumulator: _build_confidence_multipliers includes only real (non-None, non-default-False) signals — P2, fundamental-analysis-review-2026-09-11.md #9 ===")
    result = ProbabilityResult(
        instrument="XAUUSD", as_of_utc=dt.datetime.now(UTC_TZ),
        aggregate_usd_sentiment=0.3, instrument_score=-0.3,
        probability=0.7, direction=Direction.BULLISH, confidence=0.5,
        article_count=5, contradiction_flag=False, contradiction_note=None,
        macro_backdrop_agrees=False, cot_crowding_flag=None,
        equity_risk_agrees=None, oil_shock_flag=True, chain_conflict_flag=False,
    )
    assert accumulator._build_confidence_multipliers(result) == {
        "macro_backdrop_agrees": False,
        "oil_shock_flag": True,
    }
    print("PASS\n")


def test_build_confidence_multipliers_empty_when_nothing_fired():
    print("=== accumulator: _build_confidence_multipliers returns {} when every multiplier is at its no-signal default ===")
    result = ProbabilityResult(
        instrument="XAUUSD", as_of_utc=dt.datetime.now(UTC_TZ),
        aggregate_usd_sentiment=0.3, instrument_score=-0.3,
        probability=0.7, direction=Direction.BULLISH, confidence=0.5,
        article_count=5, contradiction_flag=False, contradiction_note=None,
    )
    assert accumulator._build_confidence_multipliers(result) == {}
    print("PASS\n")


def test_is_material_change_threshold_boundary():
    print("=== accumulator: _is_material_change — same-direction moves at/above 10pp are material, below are not ===")
    # Article counts held equal and well above THIN_SAMPLE_SIGNAL_THRESHOLD
    # on both sides throughout this test — isolates the probability-boundary
    # behavior from the separate thin-crossing behavior (its own test below).
    # Exactly at the threshold — material (>= , not strictly >).
    assert accumulator._is_material_change("bullish", 0.75, 10, "bullish", 0.65, 10) is True
    # Just under the threshold — not material.
    assert accumulator._is_material_change("bullish", 0.7499, 10, "bullish", 0.65, 10) is False
    # A direction flip is material regardless of magnitude, even a near-zero move.
    assert accumulator._is_material_change("bearish", 0.6501, 10, "bullish", 0.65, 10) is True
    # Identical direction and probability — not material.
    assert accumulator._is_material_change("bullish", 0.65, 10, "bullish", 0.65, 10) is False
    print("PASS\n")


def test_is_material_change_crossing_thin_sample_threshold_is_material():
    print("=== accumulator: _is_material_change — crossing THIN_SAMPLE_SIGNAL_THRESHOLD in article_count is material even with direction/probability unchanged ===")
    from config.settings import THIN_SAMPLE_SIGNAL_THRESHOLD
    # Real, live-observed case (2026-08-17): FOMC Meeting Minutes read
    # NEUTRAL 50% on 0 articles, then NEUTRAL 51% (a sub-threshold
    # probability move) on 130 articles — same call, went from no real
    # evidentiary basis to genuinely covered. That crossing must be
    # material on its own.
    assert accumulator._is_material_change(
        "neutral", 0.51, 130,
        "neutral", 0.50, 0,
    ) is True
    # The reverse direction (article coverage DROPS below the thin
    # threshold) is material too — the call's basis got weaker, not just stronger.
    assert accumulator._is_material_change(
        "neutral", 0.50, 1,
        "neutral", 0.51, 130,
    ) is True
    # Moving WITHIN the thin tier (both below threshold) is NOT material on
    # article-count grounds alone — still gated by the normal probability rule.
    assert accumulator._is_material_change(
        "neutral", 0.50, 1,
        "neutral", 0.50, 0,
    ) is False
    # Moving WITHIN the non-thin tier (both comfortably above threshold) is
    # NOT material on article-count grounds alone, regardless of how much
    # the count itself grew — still gated by the normal probability rule.
    assert accumulator._is_material_change(
        "neutral", 0.50, 500,
        "neutral", 0.50, THIN_SAMPLE_SIGNAL_THRESHOLD,
    ) is False
    print("PASS\n")


def test_precursor_events_found_via_graph_and_passed_to_score_bundle():
    print("=== accumulator: a graph-linked, already-resolved precursor event (e.g. claims before NFP) is found via event_history and blended into scoring ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        target = EconomicEvent(
            title="Non-Farm Employment Change", country="USD", impact="High",
            event_time_utc=now + dt.timedelta(hours=20), forecast="180K", actual=None,
        )
        precursor_time = now - dt.timedelta(hours=5)
        precursor = EconomicEvent(
            title="Unemployment Claims", country="USD", impact="Medium",
            event_time_utc=precursor_time, forecast="220K", actual="240K",  # already released, linked to NFP
        )
        dash_conn = webapp_store.get_connection(dashboard_db_path)
        webapp_store.upsert_event_history(dash_conn, precursor, surprise_direction="higher", now=precursor_time)
        dash_conn.close()

        with patch.object(accumulator, "fetch_calendar", return_value=[target]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: [e for e in events if e.impact == "High"]), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=target, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path), \
             patch.object(accumulator, "score_bundle") as mock_score:
            mock_score.return_value = _fake_result()
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

            mock_score.assert_called_once()
            _, kwargs = mock_score.call_args
            assert "precursor_events" in kwargs, "score_bundle must be called with precursor_events, not left at its None default"
            precursors_passed = kwargs["precursor_events"]
            assert len(precursors_passed) == 1, f"expected exactly the claims precursor (linked, resolved, in-window), got {precursors_passed}"
            assert precursors_passed[0].title == "Unemployment Claims"
    print("PASS\n")


def test_print_direction_call_recorded_once_per_event():
    print("=== accumulator: score_print_direction is called once per event and recorded via record_print_prediction_if_changed ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = EconomicEvent(
            title="CPI m/m", country="USD", impact="High",
            event_time_utc=now + dt.timedelta(hours=20),
            forecast="0.3%", actual=None,
        )
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)
        fake_call = accumulator_print_direction.PrintCall(direction="higher", confidence=0.6, article_count=2)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "score_print_direction", return_value=fake_call), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

            conn = store.get_connection(db_path)
            latest = store.get_latest_print_prediction(conn, "CPI m/m", event.event_time_utc)
            assert latest is not None
            assert latest.predicted_vs_forecast == "higher"
            assert latest.article_count == 2
            conn.close()
    print("PASS\n")


def test_print_direction_none_call_writes_nothing():
    print("=== accumulator: score_print_direction returning None (no lexicon coverage) writes no print_predictions row ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

            conn = store.get_connection(db_path)
            assert store.get_latest_print_prediction(conn, event.title, event.event_time_utc) is None
            conn.close()
    print("PASS\n")


def test_trend_signal_passed_to_score_bundle_when_gate_met():
    print("=== accumulator: a trend_signal is computed and passed to score_bundle() when >=3 confirmed occurrences exist ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"  # must be in EVENT_SURPRISE_DIRECTION for the gate to matter downstream
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        # Seed 3 confirmed occurrences in the dashboard's event_history table.
        dash_conn = webapp_store.get_connection(dashboard_db_path)
        for month in (5, 6, 7):
            hist_event = EconomicEvent(
                title="CPI m/m", country="USD", impact="High",
                event_time_utc=dt.datetime(2026, month, 12, 12, 30, tzinfo=UTC_TZ),
                forecast="0.3%", previous="0.3%", actual="0.5%",
            )
            webapp_store.upsert_event_history(dash_conn, hist_event, "higher", now=hist_event.event_time_utc)
        dash_conn.close()

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["trend_signal"] = trend_signal
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert captured_kwargs["trend_signal"] is not None
        assert captured_kwargs["trend_signal"].direction == "higher"
    print("PASS\n")


def test_trend_signal_is_none_when_gate_not_met():
    print("=== accumulator: trend_signal is None when fewer than MIN_OCCURRENCES_FOR_TREND_PRIOR confirmed occurrences exist ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        # Seed only 2 confirmed occurrences — below MIN_OCCURRENCES_FOR_TREND_PRIOR=3.
        dash_conn = webapp_store.get_connection(dashboard_db_path)
        for month in (6, 7):
            hist_event = EconomicEvent(
                title="CPI m/m", country="USD", impact="High",
                event_time_utc=dt.datetime(2026, month, 12, 12, 30, tzinfo=UTC_TZ),
                forecast="0.3%", previous="0.3%", actual="0.5%",
            )
            webapp_store.upsert_event_history(dash_conn, hist_event, "higher", now=hist_event.event_time_utc)
        dash_conn.close()

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["trend_signal"] = trend_signal
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert captured_kwargs["trend_signal"] is None
    print("PASS\n")


def test_trend_signal_is_none_when_dashboard_db_unreachable():
    print("=== accumulator: a failed dashboard-DB read fails OPEN to trend_signal=None, does not crash the cycle ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["trend_signal"] = trend_signal
            return _fake_result()

        # Nonexistent path in a directory that doesn't exist — get_connection's
        # executescript() will raise (sqlite3.OperationalError: unable to open database file).
        unreachable_dashboard_db = Path(tmp) / "nonexistent_subdir" / "dashboard.db"

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", unreachable_dashboard_db):

            events_result = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert events_result is not None  # cycle completed, did not crash/return None
        assert captured_kwargs["trend_signal"] is None
    print("PASS\n")


def test_trend_signal_is_none_when_read_itself_fails():
    print("=== accumulator: a failure during the event_history READ (not just connect) also fails open to trend_signal=None ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        # A real, reachable dashboard DB (so get_dashboard_connection succeeds) —
        # the failure is injected into the READ call specifically.
        webapp_store.get_connection(dashboard_db_path).close()

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["trend_signal"] = trend_signal
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path), \
             patch.object(accumulator, "get_event_history", side_effect=Exception("simulated read failure")):

            events_result = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert events_result is not None  # cycle completed, did not crash/abort
        assert captured_kwargs["trend_signal"] is None
    print("PASS\n")


def test_print_call_passed_to_score_bundle():
    print("=== accumulator: the already-computed print_call is passed through to score_bundle() ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)
        fake_call = accumulator_print_direction.PrintCall(direction="higher", confidence=0.6, article_count=2)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["print_call"] = print_call
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=fake_call), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert captured_kwargs["print_call"] is fake_call
    print("PASS\n")


def test_precursor_events_found_regardless_of_scoring_calendar_filter():
    print("=== accumulator: precursor lookup reads event_history directly, unaffected by the scoring candidate list's High-impact-only filter ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        target = EconomicEvent(
            title="Non-Farm Employment Change", country="USD", impact="High",
            event_time_utc=now + dt.timedelta(hours=20), forecast="180K", actual=None,
        )
        precursor_time = now - dt.timedelta(hours=5)
        # "Unemployment Claims" is Medium impact — filter_relevant_events()
        # (High-only) would drop it from the SCORING candidate list, but the
        # graph-driven precursor lookup reads event_history directly and
        # must still find it.
        precursor = EconomicEvent(
            title="Unemployment Claims", country="USD", impact="Medium",
            event_time_utc=precursor_time, forecast="220K", actual="250K",
        )
        dash_conn = webapp_store.get_connection(dashboard_db_path)
        webapp_store.upsert_event_history(dash_conn, precursor, surprise_direction="higher", now=precursor_time)
        dash_conn.close()

        with patch.object(accumulator, "fetch_calendar", return_value=[target]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: [e for e in events if e.impact == "High"]), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=target, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path), \
             patch.object(accumulator, "score_bundle") as mock_score:
            mock_score.return_value = _fake_result()
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

            _, kwargs = mock_score.call_args
            titles_passed = [e.title for e in kwargs["precursor_events"]]
            assert "Unemployment Claims" in titles_passed, "Medium-impact precursor must still be found via event_history, regardless of the scoring filter"
    print("PASS\n")


def test_high_impact_only_no_medium_widening():
    print("=== accumulator: uses filter_relevant_events with default (High-only) min_impact, not Medium widening like the dashboard — only the curated allowlist extra_titles kwarg is passed ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)

        with patch.object(accumulator, "fetch_calendar", return_value=[]) as mock_fetch, \
             patch.object(accumulator, "filter_relevant_events", return_value=[]) as mock_filter, \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            mock_filter.assert_called_once_with(mock_fetch.return_value, extra_titles=ACCUMULATOR_MEDIUM_ALLOWLIST)
            # No min_impact kwarg — confirms this does NOT widen the THRESHOLD to Medium
            # like webapp/scheduler.py does; only the curated allowlist is admitted.
            assert set(mock_filter.call_args.kwargs.keys()) == {"extra_titles"}
    print("PASS\n")


def test_accumulator_includes_allowlisted_medium_events():
    print("=== accumulator: run_accumulator_cycle() includes a Medium-impact event on the curated allowlist ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        high_event = _fake_event(hours_from_now=20, now=now, title="CPI m/m", impact="High")
        allowlisted_medium = _fake_event(
            hours_from_now=20, now=now, title="Retail Sales m/m", impact="Medium",
        )

        def _fake_bundle(event, sources, query="", mode="live"):
            return EventNewsBundle(event=event, articles=[], as_of_utc=now)

        # filter_relevant_events is NOT patched here — this exercises the
        # real function (with the real ACCUMULATOR_MEDIUM_ALLOWLIST wired
        # in at the call site) rather than bypassing it like most of this
        # file's other tests do.
        with patch.object(accumulator, "fetch_calendar", return_value=[high_event, allowlisted_medium]), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", side_effect=_fake_bundle), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            events = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

            titles = {e.title for e in events}
            assert titles == {"CPI m/m", "Retail Sales m/m"}, f"expected both events, got {titles}"

            conn = store.get_connection(db_path)
            assert store.count_predictions(conn, "Retail Sales m/m", "XAUUSD", allowlisted_medium.event_time_utc) == 1, (
                "the allowlisted Medium event must actually get processed and recorded, not just pass the filter"
            )
            conn.close()
    print("PASS\n")


def test_accumulator_excludes_non_allowlisted_medium_events():
    print("=== accumulator: a Medium event NOT on the allowlist is still excluded ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        high_event = _fake_event(hours_from_now=20, now=now, title="CPI m/m", impact="High")
        other_medium = _fake_event(
            hours_from_now=20, now=now, title="Building Permits", impact="Medium",
        )

        def _fake_bundle(event, sources, query="", mode="live"):
            return EventNewsBundle(event=event, articles=[], as_of_utc=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[high_event, other_medium]), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", side_effect=_fake_bundle), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            events = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

            titles = {e.title for e in events}
            assert titles == {"CPI m/m"}, f"Building Permits (non-allowlisted Medium) must be excluded, got {titles}"

            conn = store.get_connection(db_path)
            assert store.count_predictions(conn, "Building Permits", "XAUUSD", other_medium.event_time_utc) == 0
            conn.close()
    print("PASS\n")


def test_failed_scoring_for_one_pair_does_not_stop_others():
    print("=== accumulator: a scoring failure for one instrument doesn't stop the other instrument's snapshot ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)

        def flaky_score_bundle(bundle, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            if instrument == "XAUUSD":
                raise Exception("scoring blew up")
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
             patch.object(accumulator, "score_bundle", side_effect=flaky_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD", "US30"], db_path=db_path, now=now)
            conn = store.get_connection(db_path)
            assert store.count_predictions(conn, "Test Event", "XAUUSD", event.event_time_utc) == 0, "the failing instrument should not get a row"
            assert store.count_predictions(conn, "Test Event", "US30", event.event_time_utc) == 1, "the other instrument should still succeed"
            conn.close()
    print("PASS\n")


def test_article_bundle_fetched_once_per_event_not_per_instrument():
    print("=== accumulator: build_event_news_bundle is called ONCE per event, reused across all instruments needing a snapshot ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle) as mock_bundle, \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):

            accumulator.run_accumulator_cycle(["XAUUSD", "US30"], db_path=db_path, now=now)

            assert mock_bundle.call_count == 1, (
                f"expected build_event_news_bundle to be called exactly once per event "
                f"(reused across instruments), got {mock_bundle.call_count} calls"
            )
            conn = store.get_connection(db_path)
            assert store.count_predictions(conn, "Test Event", "XAUUSD", event.event_time_utc) == 1
            assert store.count_predictions(conn, "Test Event", "US30", event.event_time_utc) == 1
            conn.close()
    print("PASS\n")


def test_failed_calendar_fetch_returns_none_without_crashing():
    print("=== accumulator: a failed calendar fetch returns None and does not crash ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with patch.object(accumulator, "fetch_calendar", side_effect=Exception("network down")):
            result = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path)
            assert result is None
    print("PASS\n")


def test_shift_back_one_month_normal_case():
    print("=== accumulator: _shift_back_one_month shifts a normal month back by one, day pinned to 1 ===")
    assert accumulator._shift_back_one_month(dt.date(2026, 8, 15)) == dt.date(2026, 7, 1)
    print("PASS\n")


def test_shift_back_one_month_year_rollover():
    print("=== accumulator: _shift_back_one_month handles January -> prior December year rollover ===")
    assert accumulator._shift_back_one_month(dt.date(2026, 1, 20)) == dt.date(2025, 12, 1)
    print("PASS\n")


def test_kalshi_read_passed_to_score_bundle_for_numeric_event():
    print("=== accumulator: a Kalshi read is fetched, recorded, and passed to score_bundle() for a numeric-forecast event ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        event.forecast = "0.1%"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)
        fake_read = accumulator_kalshi_feed.KalshiRead(strike=0.1, implied_direction="higher", implied_probability=0.65, open_interest=100.0)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["kalshi_read"] = kalshi_read
            captured_kwargs["kalshi_direction_override"] = kalshi_direction_override
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read", return_value=fake_read) as mock_kalshi, \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert captured_kwargs["kalshi_read"] is fake_read
        assert captured_kwargs["kalshi_direction_override"] == "higher_bullish", \
            "CPI m/m's EVENT_SURPRISE_DIRECTION entry must be resolved and passed through as the override"
        mock_kalshi.assert_called_once()
        args, kwargs = mock_kalshi.call_args
        assert args[0] == "KXCPI"  # series ticker resolved from KALSHI_SERIES_BY_EVENT_TITLE["CPI m/m"]
        # event.event_time_utc is now + 20h = 2026-08-11 (release date) — Kalshi
        # tickets the DATA month, one month BEHIND the release, so the second
        # positional arg must be the SHIFTED month (2026-07-01), not the raw
        # release date's month (2026-08-11). See _shift_back_one_month().
        assert args[1] == dt.date(2026, 7, 1), \
            f"expected the release date shifted back one month, got {args[1]}"
        assert args[2] == 0.1 and abs(args[3] - 0.1) < 1e-12, "forecast 0.1% and its one-step tick 0.1"

        conn = store.get_connection(db_path)
        latest = store.get_latest_kalshi_read(conn, "CPI m/m", event.event_time_utc)
        assert latest is not None
        assert latest.implied_direction == "higher"
        conn.close()
    print("PASS\n")


def test_kalshi_lookup_skipped_for_event_with_no_series_mapping():
    print("=== accumulator: an event title with no Kalshi series mapping never triggers get_market_read() ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)  # "Test Event" — not in any Kalshi mapping
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read") as mock_kalshi, \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        mock_kalshi.assert_not_called()
    print("PASS\n")


def test_kalshi_lookup_skipped_for_unparseable_forecast():
    print("=== accumulator: an event with an unparseable/missing forecast skips the Kalshi lookup entirely ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        event.forecast = None  # unparseable/missing
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read") as mock_kalshi, \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        mock_kalshi.assert_not_called()
    print("PASS\n")


def test_kalshi_fetch_failure_fails_open_without_crashing_cycle():
    print("=== accumulator: get_market_read() raising or returning None fails open, does not crash the cycle ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        event.forecast = "0.1%"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["kalshi_read"] = kalshi_read
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read", side_effect=Exception("network down")), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            events_result = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert events_result is not None  # cycle completed, did not crash
        assert captured_kwargs["kalshi_read"] is None
    print("PASS\n")


def test_kalshi_fetch_returning_none_fails_open_without_crashing_cycle():
    print("=== accumulator: get_market_read() returning None (not raising) fails open, does not crash the cycle ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "CPI m/m"
        event.forecast = "0.1%"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["kalshi_read"] = kalshi_read
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read", return_value=None), \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            events_result = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        assert events_result is not None  # cycle completed, did not crash
        assert captured_kwargs["kalshi_read"] is None
    print("PASS\n")


def test_read_kalshi_signal_resolves_fomc_via_month_ticker():
    print("=== R4: accumulator: 'Federal Funds Rate' resolves via the MONTH-ticketed path — KXFED was misclassified as date-ticketed, now fixed ===")
    # Live-verified 2026-08-14 against Kalshi's real /events?series_ticker=KXFED
    # response: real tickers are month-only (e.g. "KXFED-26SEP"), the same
    # shape get_market_read()/_resolve_event_ticker() already handle — see
    # KALSHI_RATE_DECISION_SERIES's comment in config.settings. This
    # replaces the old test that locked in the (wrong) empty-mapping
    # behavior.
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "Federal Funds Rate"
        event.forecast = "4.25%"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)
        fake_read = accumulator_kalshi_feed.KalshiRead(strike=4.25, implied_direction="in_line", implied_probability=0.5, open_interest=100.0)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["kalshi_read"] = kalshi_read
            captured_kwargs["kalshi_direction_override"] = kalshi_direction_override
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read", return_value=fake_read) as mock_kalshi, \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        mock_kalshi.assert_called_once()
        args, kwargs = mock_kalshi.call_args
        assert args[0] == "KXFED"
        # No month-shift for FOMC (unlike CPI/NFP/etc.) — KXFED tickets its
        # OWN meeting month, not the data-reference month one month back.
        assert args[1] == event.event_time_utc.date(), \
            f"expected the meeting's own release date, unshifted, got {args[1]}"
        assert args[3] == accumulator.FED_RATE_STEP == 0.25, "the Fed band is one 25 bp step, not the 0.01 printed precision"
        assert captured_kwargs["kalshi_read"] is fake_read
        assert captured_kwargs["kalshi_direction_override"] == "higher_bullish"
    print("PASS\n")


def test_read_kalshi_signal_resolves_date_ticketed_event():
    print("=== R4: accumulator: a date-ticketed event (e.g. Retail Sales m/m) resolves via get_market_read_by_date ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        dashboard_db_path = Path(tmp) / "dashboard.db"
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=20, now=now)
        event.title = "Retail Sales m/m"
        event.forecast = "0.3%"
        bundle = EventNewsBundle(event=event, articles=[], as_of_utc=now)
        fake_read = accumulator_kalshi_feed.KalshiRead(strike=0.3, implied_direction="higher", implied_probability=0.6, open_interest=100.0)

        captured_kwargs = {}
        def _capture_score_bundle(bundle_arg, instrument, precursor_events=None, print_call=None, trend_signal=None, kalshi_read=None, kalshi_direction_override=None, macro_backdrop=None, cot_positioning=None, current_direction=None):
            captured_kwargs["kalshi_read"] = kalshi_read
            captured_kwargs["kalshi_direction_override"] = kalshi_direction_override
            return _fake_result()

        with patch.object(accumulator, "fetch_calendar", return_value=[event]), \
             patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
             patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
             patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
             patch.object(accumulator, "score_print_direction", return_value=None), \
             patch.object(accumulator, "get_market_read_by_date", return_value=fake_read) as mock_kalshi_by_date, \
             patch.object(accumulator, "get_market_read") as mock_kalshi_by_month, \
             patch.object(accumulator, "score_bundle", side_effect=_capture_score_bundle), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", dashboard_db_path):

            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)

        mock_kalshi_by_month.assert_not_called()
        mock_kalshi_by_date.assert_called_once()
        args, kwargs = mock_kalshi_by_date.call_args
        assert args[0] == "KXUSRETAIL"
        assert args[1] == event.event_time_utc.date()  # no month-lag for date-ticketed series
        assert args[2] == 0.3 and abs(args[3] - 0.1) < 1e-12
        assert captured_kwargs["kalshi_read"] is fake_read
        assert captured_kwargs["kalshi_direction_override"] == "higher_bullish"
    print("PASS\n")


def test_run_accumulator_cycle_fetches_cot_once_per_cycle_not_per_event():
    print("=== run_accumulator_cycle: cot_positioning is fetched ONCE per cycle, reused across every active event, same as macro_backdrop ===")
    event_a = EconomicEvent(title="CPI m/m", country="USD", impact="High", event_time_utc=dt.datetime(2026, 9, 2, 12, 30, tzinfo=UTC_TZ), forecast="0.3%", previous="0.3%")
    event_b = EconomicEvent(title="PPI m/m", country="USD", impact="High", event_time_utc=dt.datetime(2026, 9, 2, 12, 30, tzinfo=UTC_TZ), forecast="0.2%", previous="0.2%")
    with patch.object(accumulator, "fetch_calendar", return_value=[event_a, event_b]), \
         patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
         patch.object(accumulator, "events_in_pre_window", return_value=[event_a, event_b]), \
         patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
         patch.object(accumulator, "get_macro_backdrop_read", return_value=None), \
         patch.object(accumulator, "get_cot_positioning_read", return_value=None) as mock_cot, \
         patch.object(accumulator, "score_and_record_event") as mock_score, \
         patch.object(accumulator, "get_connection"):
        accumulator.run_accumulator_cycle(["XAUUSD"])

    assert mock_cot.call_count == 1  # fetched once, not once per event
    # Both calls to score_and_record_event received the SAME cot_positioning value (None here, but the point is it's the one shared fetch, not a fresh one per event)
    assert mock_score.call_count == 2
    print("PASS\n")


def test_score_and_record_event_passes_cot_positioning_through_to_score_bundle():
    print("=== score_and_record_event: cot_positioning is threaded through to score_bundle() unchanged ===")
    event = EconomicEvent(title="CPI m/m", country="USD", impact="High", event_time_utc=dt.datetime(2026, 9, 2, 12, 30, tzinfo=UTC_TZ), forecast="0.3%", previous="0.3%")
    sentinel_cot = CotPositioningRead(net_leveraged_funds_position=100, percentile_in_trailing_window=50.0, report_date=dt.date(2026, 8, 29), lookback_weeks=52)
    with patch.object(accumulator, "build_event_news_bundle", return_value=_bundle(event, [])), \
         patch.object(accumulator, "record_check"), \
         patch.object(accumulator, "_read_precursor_events", return_value=[]), \
         patch.object(accumulator, "score_print_direction", return_value=None), \
         patch.object(accumulator, "_read_trend_signal", return_value=None), \
         patch.object(accumulator, "_read_kalshi_signal", return_value=(None, None)), \
         patch.object(accumulator, "get_latest_prediction_for_occurrence", return_value=None), \
         patch.object(accumulator, "score_bundle", return_value=_fake_result()) as mock_score_bundle, \
         patch.object(accumulator, "_is_material_change", return_value=False):
        accumulator.score_and_record_event(
            conn=MagicMock(), event=event, all_events=[event], instruments=["XAUUSD"],
            sources=[], cot_positioning=sentinel_cot,
            now=event.event_time_utc - dt.timedelta(hours=1),  # pre-release (2026-12-15 hindsight guard)
        )

    assert mock_score_bundle.call_args.kwargs["cot_positioning"] is sentinel_cot
    print("PASS\n")


def test_score_and_record_event_skips_fx_cross_instruments_without_calling_score_bundle():
    print("=== score_and_record_event: an fx_cross instrument (no USD leg, e.g. GBPAUD) is skipped BEFORE score_bundle() is ever called, not passed through and caught by the try/except ===")
    event = EconomicEvent(title="CPI m/m", country="USD", impact="High", event_time_utc=dt.datetime(2026, 9, 2, 12, 30, tzinfo=UTC_TZ), forecast="0.3%", previous="0.3%")
    with patch.object(accumulator, "build_event_news_bundle", return_value=_bundle(event, [])), \
         patch.object(accumulator, "record_check"), \
         patch.object(accumulator, "_read_precursor_events", return_value=[]), \
         patch.object(accumulator, "score_print_direction", return_value=None), \
         patch.object(accumulator, "_read_trend_signal", return_value=None), \
         patch.object(accumulator, "_read_kalshi_signal", return_value=(None, None)), \
         patch.object(accumulator, "get_latest_prediction_for_occurrence", return_value=None), \
         patch.object(accumulator, "score_bundle", return_value=_fake_result()) as mock_score_bundle, \
         patch.object(accumulator, "_is_material_change", return_value=False):
        results = accumulator.score_and_record_event(
            conn=MagicMock(), event=event, all_events=[event],
            instruments=["GBPAUD", "XAUUSD"], sources=[],
            now=event.event_time_utc - dt.timedelta(hours=1),  # pre-release (2026-12-15 hindsight guard)
        )

    mock_score_bundle.assert_called_once()  # only for XAUUSD, never for GBPAUD
    assert mock_score_bundle.call_args.args[1] == "XAUUSD"
    assert "GBPAUD" not in results
    print("PASS\n")


# --- B6 (2026-10-22): every article behind a recorded prediction is persisted
# (included with its weight, excluded with its reason), not just the top 3. ---

_EVIDENCE_KEYS = {
    "title", "url", "source", "published_utc", "source_type", "status", "reason", "usd_sentiment",
    "trust_weight", "time_weight", "combined_weight", "weight_pct", "matched_terms",
}


def _evidence_article(title, minutes_before, sentiment, now, url=None):
    return NewsArticle(
        title=title, summary="", source="Test Wire", source_type="test",
        published_utc=now - dt.timedelta(minutes=minutes_before),
        url=url if url is not None else f"https://example.test/{abs(hash(title)) % 100000}",
        native_sentiment=sentiment,
    )


def _evidence_contribution(article, sentiment, trust, time_w, discounted=False):
    return ArticleContribution(
        article=article, usd_sentiment=sentiment, trust_weight=trust, time_weight=time_w,
        combined_weight=trust * time_w, matched_terms=["<native_sentiment>"], redundancy_discounted=discounted,
    )


def test_article_contribution_row_keys_exact():
    print("=== accumulator: B6 -- evidence rows have exactly the 13 documented keys ===")
    now = dt.datetime(2026, 9, 2, 10, 0, tzinfo=UTC_TZ)
    a1 = _evidence_article("Fed hawkish", 30, 0.4, now)
    a2 = _evidence_article("Fed hawkish again", 20, 0.4, now)
    a3 = _evidence_article("Fed dovish", 10, -0.3, now)
    contributions = [
        _evidence_contribution(a1, 0.4, 0.8, 0.9),
        _evidence_contribution(a2, 0.4, 0.8, 0.9, discounted=True),
        _evidence_contribution(a3, -0.3, 0.6, 0.7),
    ]
    ecb = _evidence_article("ECB cuts", 15, None, now)
    rows = accumulator._build_article_contribution_rows(contributions, [(ecb, "foreign_cb")])
    assert len(rows) == 4
    for row in rows:
        assert set(row) == _EVIDENCE_KEYS
    included = [r for r in rows if r["status"] == "included"]
    excluded = [r for r in rows if r["status"] == "excluded"]
    assert abs(sum(r["weight_pct"] for r in included) - 100.0) <= 0.2
    assert [r["reason"] for r in included] == [None, "redundancy_discount", None]
    assert included[0]["matched_terms"] == ["<native_sentiment>"]
    assert included[0]["published_utc"] == a1.published_utc.isoformat()
    assert len(excluded) == 1 and excluded[0]["reason"] == "foreign_cb"
    for key in ("usd_sentiment", "trust_weight", "time_weight", "combined_weight", "weight_pct"):
        assert excluded[0][key] is None
    assert excluded[0]["matched_terms"] == [] and excluded[0]["title"] == "ECB cuts"
    print("PASS\n")


def _run_scoring(conn, event, bundle, instruments, now):
    with patch.object(accumulator, "build_event_news_bundle", return_value=bundle), \
         patch.object(accumulator, "_read_precursor_events", return_value=[]), \
         patch.object(accumulator, "score_print_direction", return_value=None), \
         patch.object(accumulator, "_read_trend_signal", return_value=None), \
         patch.object(accumulator, "_read_kalshi_signal", return_value=(None, None)):
        return accumulator.score_and_record_event(
            conn=conn, event=event, all_events=[event], instruments=instruments, sources=[], now=now,
        )


def _evidence_fixture(now):
    event = EconomicEvent(
        title="CPI m/m", country="USD", impact="High",
        event_time_utc=now + dt.timedelta(hours=2), forecast="0.3%", previous="0.3%",
    )
    articles = [
        _evidence_article("Inflation runs hot says Fed speaker", 50, 0.5, now),
        _evidence_article("Treasury yields climb before CPI", 40, 0.3, now),
        _evidence_article("Fed hawks eye another hike", 30, 0.6, now),
        _evidence_article("Cooling price pressures seen", 20, -0.2, now),
        _evidence_article("Dollar firm on rate outlook", 10, 0.4, now),
    ]
    ecb = _evidence_article("ECB signals easing", 25, None, now)
    bundle = EventNewsBundle(event=event, articles=articles, as_of_utc=now, excluded=[(ecb, "foreign_cb")])
    return event, bundle


def test_every_article_recorded_with_prediction():
    print("=== accumulator: B6 -- all articles (not just the top 3) are stored with each new prediction ===")
    now = dt.datetime.now(UTC_TZ)
    event, bundle = _evidence_fixture(now)
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "t.db")
        results = _run_scoring(conn, event, bundle, ["XAUUSD", "US30"], now)
        assert set(results) == {"XAUUSD", "US30"}
        pred_ids = [r["id"] for r in conn.execute("SELECT id FROM predictions").fetchall()]
        assert len(pred_ids) == 2
        for pid in pred_ids:
            rows = store.get_prediction_article_contributions(conn, pid)
            assert len([r for r in rows if r.status == "included"]) == 5
            excluded = [r for r in rows if r.status == "excluded"]
            assert len(excluded) == 1 and excluded[0].reason == "foreign_cb"
            assert all(r.event_title == "CPI m/m" for r in rows)
        conn.close()
    print("PASS\n")


def test_unchanged_rescore_writes_no_evidence():
    print("=== accumulator: B6 -- a non-material re-score records no prediction and no evidence rows ===")
    now = dt.datetime.now(UTC_TZ)
    event, bundle = _evidence_fixture(now)
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "t.db")
        _run_scoring(conn, event, bundle, ["XAUUSD"], now)
        before_preds = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
        before_rows = conn.execute("SELECT COUNT(*) FROM prediction_article_contributions").fetchone()[0]
        assert before_preds == 1 and before_rows == 6
        _run_scoring(conn, event, bundle, ["XAUUSD"], now)
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == before_preds
        assert conn.execute("SELECT COUNT(*) FROM prediction_article_contributions").fetchone()[0] == before_rows
        conn.close()
    print("PASS\n")


def test_evidence_write_failure_keeps_prediction():
    print("=== accumulator: B6 -- a failed evidence write warns but never loses the prediction ===")
    import contextlib
    import io
    now = dt.datetime.now(UTC_TZ)
    event, bundle = _evidence_fixture(now)
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "t.db")
        buf = io.StringIO()
        with patch.object(accumulator, "record_prediction_article_contributions", side_effect=RuntimeError("disk full")), \
             contextlib.redirect_stdout(buf):
            results = _run_scoring(conn, event, bundle, ["XAUUSD"], now)
        assert "XAUUSD" in results
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 1
        assert "WARNING: evidence write failed" in buf.getvalue()
        conn.close()
    print("PASS\n")


# --- B7 (2026-10-22), A9: an article excluded as same-incident re-coverage is
# kept in the evidence table as excluded / "same_incident", its sentiment kept for audit. ---

def test_contribution_rows_record_same_incident():
    print("=== accumulator: B7 -- a same-incident article is an excluded evidence row with its sentiment kept ===")
    now = dt.datetime(2026, 9, 2, 10, 0, tzinfo=UTC_TZ)
    a1 = _evidence_article("Iran seizes oil tanker in Strait of Hormuz", 30, 0.4, now)
    a2 = _evidence_article("Dollar firm on rate outlook", 20, 0.2, now)
    repeat = _evidence_article("Tanker seized by Iran near Hormuz as oil jumps", 10, 0.3, now)
    contributions = [_evidence_contribution(a1, 0.4, 0.8, 0.9), _evidence_contribution(a2, 0.2, 0.6, 0.7)]
    same_incident = [_evidence_contribution(repeat, 0.3, 0.8, 0.95)]
    rows = accumulator._build_article_contribution_rows(contributions, [], same_incident)
    assert len(rows) == 3
    for row in rows:
        assert set(row) == _EVIDENCE_KEYS
    included = [r for r in rows if r["status"] == "included"]
    assert len(included) == 2
    assert abs(sum(r["weight_pct"] for r in included) - 100.0) <= 0.2
    same = [r for r in rows if r["reason"] == "same_incident"]
    assert len(same) == 1
    row = same[0]
    assert row["status"] == "excluded" and row["title"] == repeat.title
    assert row["usd_sentiment"] == 0.3
    for key in ("trust_weight", "time_weight", "combined_weight", "weight_pct"):
        assert row[key] is None
    assert row["matched_terms"] == []
    print("PASS\n")


class _StubSource:
    """A NewsSource returning fixed articles, so the real build_event_news_bundle() runs."""
    name = "stub"

    def __init__(self, articles):
        self._articles = articles

    def fetch(self, query, since_utc, limit=50):
        return list(self._articles)


def test_record_prediction_stores_same_incident_rows():
    print("=== accumulator: B7 -- re-coverage of one incident is stored as same_incident evidence and logged ===")
    import contextlib
    import io
    from config import settings
    now = dt.datetime.now(UTC_TZ)
    event = EconomicEvent(
        title="B7 Test Shock Event", country="USD", impact="High",
        event_time_utc=now + dt.timedelta(hours=2), forecast=None, previous=None,
    )
    articles = [
        # An invented title reads as the "other" family, so each headline carries a US marker (FIX 2026-11-03).
        _evidence_article("Iran seizes US oil tanker in Strait of Hormuz", 55 * 60, 0.4, now),
        _evidence_article("US tanker seized by Iran near Hormuz as oil jumps", 25 * 60, 0.3, now),
        _evidence_article("Iran holds seized US tanker in Hormuz, oil tanker crew detained", 5 * 60, 0.35, now),
    ]
    with tempfile.TemporaryDirectory() as tmp, \
         patch.dict(settings.EVENT_RELEVANCE_KEYWORDS_BY_TITLE, {event.title: ["hormuz"]}), \
         patch.object(accumulator, "_read_precursor_events", return_value=[]), \
         patch.object(accumulator, "score_print_direction", return_value=None), \
         patch.object(accumulator, "_read_trend_signal", return_value=None), \
         patch.object(accumulator, "_read_kalshi_signal", return_value=(None, None)):
        conn = store.get_connection(Path(tmp) / "t.db")
        try:  # closed even on a failed assert, so Windows can delete the temp DB
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                results = accumulator.score_and_record_event(
                    conn=conn, event=event, all_events=[event], instruments=["XAUUSD"],
                    sources=[_StubSource(articles)], now=now,
                )
            assert results["XAUUSD"].article_count == 1
            pred_id = conn.execute("SELECT id FROM predictions").fetchone()[0]
            rows = store.get_prediction_article_contributions(conn, pred_id)
            same = [r for r in rows if r.reason == "same_incident"]
            assert len(same) == 2
            assert all(r.status == "excluded" for r in same)
            assert sorted(r.usd_sentiment for r in same) == [0.3, 0.35]
            assert [r.title for r in rows if r.status == "included"] == [articles[0].title]
            recorded = [line for line in buf.getvalue().splitlines() if "] recorded XAUUSD" in line]
            assert len(recorded) == 1 and "same_incident excluded: 2" in recorded[0]
        finally:
            conn.close()
    print("PASS\n")


# --- The loop stays awake for the final hour (fix-five, 2026-11-06) ---

NFP_TIME = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC_TZ)
OVER_BUDGET = accumulator.DAILY_CHECK_BUDGET_THRESHOLD


def _event_at(event_time, title="Non-Farm Employment Change", actual=None):
    return EconomicEvent(title=title, country="USD", impact="High", event_time_utc=event_time, forecast="75K", actual=actual)


def test_interval_budget_fallback_wakes_at_the_final_window_not_after_the_release():
    print("=== accumulator interval: at 11:45 UTC, budget exhausted, a 13:30 UTC release wakes the loop at 12:30, not 12:45 ===")
    now = dt.datetime(2026, 11, 6, 11, 45, tzinfo=UTC_TZ)
    interval = accumulator.compute_accumulator_interval_seconds([_event_at(NFP_TIME)], now=now, recent_check_count=OVER_BUDGET)

    assert interval == 45 * 60, f"45m to the 12:30 window start, got {interval}"
    wake = now + dt.timedelta(seconds=interval)
    assert wake == NFP_TIME - dt.timedelta(hours=accumulator.FINAL_WINDOW_HOURS)
    # On waking the final tier takes over, budget or not, so the release is never slept through.
    assert accumulator.compute_accumulator_interval_seconds(
        [_event_at(NFP_TIME)], now=wake, recent_check_count=OVER_BUDGET,
    ) == accumulator.FINAL_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_caps_at_the_earliest_of_several_unresolved_events():
    print("=== accumulator interval: with several events the earliest unresolved final window sets the wake, in any list order ===")
    now = dt.datetime(2026, 11, 6, 8, 50, tzinfo=UTC_TZ)
    events = [
        _event_at(dt.datetime(2026, 11, 6, 15, 0, tzinfo=UTC_TZ), title="ISM Services PMI"),
        _event_at(dt.datetime(2026, 11, 6, 10, 30, tzinfo=UTC_TZ), title="Early Event"),
        _event_at(NFP_TIME),
    ]
    interval = accumulator.compute_accumulator_interval_seconds(events, now=now, recent_check_count=OVER_BUDGET)
    assert interval == 40 * 60, f"09:30 is the first window start, got {interval}"
    print("PASS\n")


def test_interval_cap_ignores_a_resolved_event():
    print("=== accumulator interval: a resolved event sets no wake time, the next unresolved one does ===")
    now = dt.datetime(2026, 11, 6, 11, 45, tzinfo=UTC_TZ)
    resolved_soon = _event_at(dt.datetime(2026, 11, 6, 13, 10, tzinfo=UTC_TZ), title="Resolved Early", actual="1.0%")
    interval = accumulator.compute_accumulator_interval_seconds(
        [resolved_soon, _event_at(NFP_TIME)], now=now, recent_check_count=OVER_BUDGET,
    )
    assert interval == 45 * 60, f"the resolved 13:10 event would have forced 25 minutes, got {interval}"

    # Nothing unresolved at all: no cap, and the far tier stands.
    assert accumulator.compute_accumulator_interval_seconds(
        [resolved_soon], now=now, recent_check_count=OVER_BUDGET,
    ) == accumulator.FAR_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_cap_ignores_an_unresolved_event_already_past_its_grace():
    print("=== accumulator interval: a past event with no actual has no final window ahead, so it cannot pull the wake to the floor ===")
    now = dt.datetime(2026, 11, 6, 11, 45, tzinfo=UTC_TZ)
    past = _event_at(dt.datetime(2026, 11, 5, 13, 30, tzinfo=UTC_TZ), title="Yesterday, Never Filled")
    interval = accumulator.compute_accumulator_interval_seconds(
        [past, _event_at(NFP_TIME)], now=now, recent_check_count=OVER_BUDGET,
    )
    assert interval == 45 * 60
    print("PASS\n")


def test_interval_cap_with_no_events_changes_nothing():
    print("=== accumulator interval: no events means no cap, budget exhausted or not ===")
    now = dt.datetime(2026, 11, 6, 10, 36, tzinfo=UTC_TZ)
    for events in (None, []):
        assert accumulator.compute_accumulator_interval_seconds(events, now=now, recent_check_count=OVER_BUDGET) == accumulator.FAR_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_cap_never_goes_below_the_floor():
    print("=== accumulator interval: seconds short of the window start, the sleep is the floor, not a busy loop ===")
    now = NFP_TIME - dt.timedelta(hours=accumulator.FINAL_WINDOW_HOURS, seconds=5)
    interval = accumulator.compute_accumulator_interval_seconds([_event_at(NFP_TIME)], now=now, recent_check_count=OVER_BUDGET)
    assert interval == accumulator.MIN_WAKE_INTERVAL_SECONDS
    assert 0 < accumulator.MIN_WAKE_INTERVAL_SECONDS < accumulator.FINAL_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_inside_the_final_window_is_final_even_over_budget():
    print("=== accumulator interval: already inside the window, FINAL_INTERVAL_SECONDS applies, budget or not ===")
    now = NFP_TIME - dt.timedelta(minutes=40)
    assert accumulator.compute_accumulator_interval_seconds(
        [_event_at(NFP_TIME)], now=now, recent_check_count=OVER_BUDGET,
    ) == accumulator.FINAL_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_cap_also_shortens_the_normal_tiers():
    print("=== accumulator interval: every returned interval is capped, not only the budget fallback ===")
    # Day-of-event tier (15 min), five minutes short of the window: wakes at the window, not 10 minutes into it.
    now = NFP_TIME - dt.timedelta(hours=accumulator.FINAL_WINDOW_HOURS, minutes=5)
    assert accumulator.compute_accumulator_interval_seconds([_event_at(NFP_TIME)], now=now) == 5 * 60

    # Far tier (12 h), event days away: the cap is not binding and the tier stands.
    far = _event_at(NFP_TIME + dt.timedelta(hours=accumulator.PRE_EVENT_WINDOW_HOURS + 5))
    assert accumulator.compute_accumulator_interval_seconds([far], now=NFP_TIME) == accumulator.FAR_INTERVAL_SECONDS
    print("PASS\n")


# --- The check budget counts runs (fix-five, 2026-11-06) ---

def _run_cycles(tmp, events, runs=1, now=None, fetch=None):
    """Runs `runs` accumulator cycles over `events`, an hour apart, and returns the check_log row count."""
    db_path = Path(tmp) / "test.db"
    now = now or dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    fetch = fetch or (lambda event, *args, **kwargs: EventNewsBundle(event=event, articles=[], as_of_utc=now))
    with patch.object(accumulator, "fetch_calendar", return_value=events), \
         patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
         patch.object(accumulator, "build_all_preview_sources", return_value=[]), \
         patch.object(accumulator, "build_event_news_bundle", side_effect=fetch), \
         patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
         patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):
        for hour in range(runs):
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(hours=hour))
    conn = store.get_connection(db_path)
    rows = store.count_recent_checks(conn, since=now - dt.timedelta(days=30))
    conn.close()
    return rows


def _four_active_events(now):
    return [_fake_event(hours_from_now=30 + i, now=now, title=f"Event {i}") for i in range(4)]


def test_four_active_events_in_one_run_write_one_check():
    print("=== accumulator: 4 active events in one run write ONE check_log row, not one per event ===")
    with tempfile.TemporaryDirectory() as tmp:
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        assert _run_cycles(tmp, _four_active_events(now), now=now) == 1
    print("PASS\n")


def test_budget_threshold_is_reached_by_runs_not_by_events():
    print("=== accumulator: 4 active events stay under the budget after 5 runs (they used to hit 20) and reach it after 20 runs ===")
    assert accumulator.DAILY_CHECK_BUDGET_THRESHOLD == 20
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        assert _run_cycles(tmp, _four_active_events(now), runs=5, now=now) == 5
    with tempfile.TemporaryDirectory() as tmp:
        assert _run_cycles(tmp, _four_active_events(now), runs=20, now=now) == accumulator.DAILY_CHECK_BUDGET_THRESHOLD
    print("PASS\n")


def test_run_with_one_failed_fetch_and_the_rest_ok_still_writes_one_check():
    print("=== accumulator: a run counts once as soon as any fetch succeeds, whichever event failed ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)

    def first_fails(event, *args, **kwargs):
        if event.title == "Event 0":
            raise RuntimeError("article fetch blew up")
        return EventNewsBundle(event=event, articles=[], as_of_utc=now)

    with tempfile.TemporaryDirectory() as tmp:
        assert _run_cycles(tmp, _four_active_events(now), now=now, fetch=first_fails) == 1
    print("PASS\n")


def test_run_where_every_fetch_fails_writes_no_check():
    print("=== accumulator: a check still means a successful article fetch, so a run of failures writes nothing ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)

    def always_fails(event, *args, **kwargs):
        raise RuntimeError("article fetch blew up")

    with tempfile.TemporaryDirectory() as tmp:
        assert _run_cycles(tmp, _four_active_events(now), now=now, fetch=always_fails) == 0
    print("PASS\n")


def test_run_with_no_active_event_writes_no_check():
    print("=== accumulator: a run that fetches nothing writes no check, same as before ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    outside_the_window = _fake_event(hours_from_now=PRE_EVENT_WINDOW_HOURS + 10, now=now)
    with tempfile.TemporaryDirectory() as tmp:
        assert _run_cycles(tmp, [outside_the_window], now=now) == 0
    print("PASS\n")


def test_run_check_stamps_the_run_time_for_the_last_check_readers():
    print("=== accumulator: the run's one row carries the run time, which is what get_last_check_utc() and ops health read ===")
    now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        _run_cycles(tmp, _four_active_events(now), now=now)
        conn = store.get_connection(Path(tmp) / "test.db")
        assert store.get_last_check_utc(conn) == now
        conn.close()
    print("PASS\n")


def test_manual_single_event_check_still_writes_its_own_check():
    print("=== score_and_record_event: called on its own (scripts/run_manual_sentiment_check.py) it still logs its fetch ===")
    with tempfile.TemporaryDirectory() as tmp:
        now = dt.datetime(2026, 8, 10, 12, 0, tzinfo=UTC_TZ)
        event = _fake_event(hours_from_now=200, now=now)      # a manual check runs outside the automatic window
        conn = store.get_connection(Path(tmp) / "test.db")
        with patch.object(accumulator, "build_event_news_bundle", return_value=_bundle(event, [], now)), \
             patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
             patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"):
            accumulator.score_and_record_event(conn, event, [event], ["XAUUSD"], [], now=now)
        assert store.count_recent_checks(conn, since=now - dt.timedelta(hours=24)) == 1
        conn.close()
    print("PASS\n")


# --- The "check budget" log line follows the budget, not the size of the sleep ---

def _iteration_with(event, recent_checks):
    """One loop pass over `event` with the rolling count pinned. Returns (interval, what it printed)."""
    printed = io.StringIO()
    with patch.object(accumulator, "run_accumulator_cycle", return_value=[event]), \
         patch.object(accumulator, "get_connection", return_value=MagicMock()), \
         patch.object(accumulator, "count_recent_checks", return_value=recent_checks), \
         patch.object(accumulator, "touch_heartbeat"), \
         contextlib.redirect_stdout(printed):
        interval = accumulator.run_accumulator_iteration(["XAUUSD"])
    return interval, printed.getvalue()


def test_budget_log_prints_for_a_back_off_the_final_window_cap_shortened():
    print("=== accumulator: a back-off cut below 1 hour by the cap is still logged ===")
    now = dt.datetime.now(UTC_TZ)
    interval, printed = _iteration_with(_fake_event(hours_from_now=1.7, now=now), OVER_BUDGET)
    assert accumulator.DAY_OF_EVENT_INTERVAL_SECONDS < interval < accumulator.BUDGET_FALLBACK_INTERVAL_SECONDS
    assert "check budget" in printed
    print("PASS\n")


def test_budget_log_prints_for_a_full_one_hour_back_off():
    print("=== accumulator: an uncut 1-hour back-off is logged ===")
    now = dt.datetime.now(UTC_TZ)
    interval, printed = _iteration_with(_fake_event(hours_from_now=8, now=now), OVER_BUDGET)
    assert interval == accumulator.BUDGET_FALLBACK_INTERVAL_SECONDS
    assert "check budget" in printed
    print("PASS\n")


def test_budget_log_stays_quiet_on_the_12_hour_far_tier():
    print("=== accumulator: the 12-hour far tier is not a budget back-off, so it logs none ===")
    now = dt.datetime.now(UTC_TZ)
    interval, printed = _iteration_with(_fake_event(hours_from_now=PRE_EVENT_WINDOW_HOURS + 100, now=now), OVER_BUDGET)
    assert interval == accumulator.FAR_INTERVAL_SECONDS
    assert "check budget" not in printed
    print("PASS\n")


def test_budget_log_stays_quiet_under_budget():
    print("=== accumulator: under the threshold nothing backs off and nothing is logged ===")
    now = dt.datetime.now(UTC_TZ)
    interval, printed = _iteration_with(_fake_event(hours_from_now=8, now=now), 0)
    assert interval == accumulator.DAY_OF_EVENT_INTERVAL_SECONDS
    assert "check budget" not in printed
    print("PASS\n")


def test_budget_log_stays_quiet_when_the_cap_alone_sets_the_sleep():
    print("=== accumulator: over budget, but the window opens sooner than the normal tier anyway: no back-off happened ===")
    now = dt.datetime.now(UTC_TZ)
    interval, printed = _iteration_with(_fake_event(hours_from_now=1.1, now=now), OVER_BUDGET)
    assert interval < accumulator.DAY_OF_EVENT_INTERVAL_SECONDS
    assert "check budget" not in printed
    print("PASS\n")


# --- Hindsight guard (2026-12-15): nothing is scored at or after the release, and
# each occurrence's stickiness seed / change check uses only its own rows. ---

def _ppi_event(event_time, title="PPI m/m"):
    return EconomicEvent(title=title, country="USD", impact="High", event_time_utc=event_time,
                         forecast="0.2%", previous="0.3%")


def _score_with_all_writers(conn, event, now, score_bundle_mock):
    """score_and_record_event with every writer armed: print call, Kalshi read and per-instrument scoring."""
    kalshi = MagicMock(strike=0.2, implied_direction="higher", implied_probability=0.6, open_interest=100.0,
                       p_higher=None, p_in_line=None, p_lower=None)
    with patch.object(accumulator, "build_event_news_bundle", return_value=_bundle(event, [], now)) as mock_fetch, \
         patch.object(accumulator, "_read_precursor_events", return_value=[]), \
         patch.object(accumulator, "score_print_direction",
                      return_value=accumulator_print_direction.PrintCall("higher", 0.6, 3)), \
         patch.object(accumulator, "_read_trend_signal", return_value=None), \
         patch.object(accumulator, "_read_kalshi_signal", return_value=(kalshi, None)), \
         patch.object(accumulator, "score_bundle", score_bundle_mock):
        results = accumulator.score_and_record_event(conn, event, [event], ["XAUUSD"], [], now=now)
    return results, mock_fetch


def _row_count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_nothing_is_scored_or_written_at_or_after_the_release():
    print("=== accumulator: hindsight -- at the release and after it, no fetch and no prediction/print/Kalshi/evidence/check row ===")
    event_time = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)
    for now in (event_time, event_time + dt.timedelta(minutes=10)):
        with tempfile.TemporaryDirectory() as tmp:
            conn = store.get_connection(Path(tmp) / "test.db")
            mock_score = MagicMock(return_value=_fake_result())
            results, mock_fetch = _score_with_all_writers(conn, _ppi_event(event_time), now, mock_score)
            assert results == {}
            mock_fetch.assert_not_called()
            mock_score.assert_not_called()
            for table in ("predictions", "print_predictions", "kalshi_reads", "prediction_article_contributions", "check_log"):
                assert _row_count(conn, table) == 0, f"{table} written at now={now.isoformat()}"
            conn.close()
    print("PASS\n")


def test_one_second_before_the_release_still_scores_and_records():
    print("=== accumulator: hindsight -- the cut-off is strict: a read one second before the release is still recorded ===")
    event_time = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "test.db")
        results, _ = _score_with_all_writers(conn, _ppi_event(event_time), event_time - dt.timedelta(seconds=1),
                                             MagicMock(return_value=_fake_result()))
        assert "XAUUSD" in results
        assert store.count_predictions(conn, "PPI m/m", "XAUUSD", event_time) == 1
        assert _row_count(conn, "print_predictions") == 1 and _row_count(conn, "kalshi_reads") == 1
        conn.close()
    print("PASS\n")


def test_prior_occurrence_row_does_not_suppress_or_seed_the_next_occurrence():
    print("=== accumulator: hindsight -- last month's (post-release) row neither suppresses this month's first read nor seeds its stickiness (Core PPI m/m 2026-12-15) ===")
    november = dt.datetime(2026, 11, 13, 13, 30, tzinfo=UTC_TZ)
    december = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "test.db")
        # Same direction, probability and article count as the new read -- under the old
        # title-wide lookup this was "unchanged, not recorded".
        same = _fake_result(probability=0.6, direction=Direction.BULLISH)
        store.record_prediction(conn, "Core PPI m/m", "XAUUSD", november, same.probability, "bullish",
                                same.confidence, same.article_count, False,
                                scored_at_utc=november + dt.timedelta(minutes=21))
        mock_score = MagicMock(return_value=same)
        _score_with_all_writers(conn, _ppi_event(december, "Core PPI m/m"), december - dt.timedelta(hours=20), mock_score)

        assert mock_score.call_args.kwargs["current_direction"] is None, \
            "the first read of an occurrence uses the plain threshold, not last month's direction"
        assert store.count_predictions(conn, "Core PPI m/m", "XAUUSD", december) == 1, \
            "this occurrence's first read must be recorded"
        conn.close()
    print("PASS\n")


def test_stickiness_seed_comes_from_this_occurrences_own_latest_row():
    print("=== accumulator: within one occurrence the seed and change check still use its latest row ===")
    december = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        conn = store.get_connection(Path(tmp) / "test.db")
        store.record_prediction(conn, "PPI m/m", "XAUUSD", december, 0.3, "bearish", 0.5, 5, False,
                                scored_at_utc=december - dt.timedelta(hours=30))
        mock_score = MagicMock(return_value=_fake_result(probability=0.32, direction=Direction.BEARISH))
        _score_with_all_writers(conn, _ppi_event(december), december - dt.timedelta(hours=20), mock_score)
        assert mock_score.call_args.kwargs["current_direction"] == "bearish"
        assert store.count_predictions(conn, "PPI m/m", "XAUUSD", december) == 1, "unchanged -> not recorded"
        conn.close()
    print("PASS\n")


def _sources_seen_by_cycle(events, now, db_dir):
    """Runs one cycle with a real (never-called) AV source; returns it as the cycle left it."""
    from data_layer.news_feed import AlphaVantageNewsSource
    av = AlphaVantageNewsSource(api_key="fake-key-for-test")
    with patch.object(accumulator, "fetch_calendar", return_value=events), \
         patch.object(accumulator, "filter_relevant_events", side_effect=lambda evs, **kwargs: evs), \
         patch.object(accumulator, "build_all_preview_sources", return_value=[av]), \
         patch.object(accumulator, "build_event_news_bundle",
                      side_effect=lambda event, *a, **k: EventNewsBundle(event=event, articles=[], as_of_utc=now)), \
         patch.object(accumulator, "score_bundle", return_value=_fake_result()), \
         patch.object(accumulator, "DASHBOARD_DB_PATH", Path(db_dir) / "dashboard.db"):
        accumulator.run_accumulator_cycle(["XAUUSD"], db_path=Path(db_dir) / "test.db", now=now)
    return av


def test_accumulator_cycle_sets_fresh_window_near_release():
    print("=== accumulator: an event within the final hour makes the AV source refetch a cache older than 15 min ===")
    now = dt.datetime(2026, 12, 15, 12, 0, tzinfo=UTC_TZ)
    with tempfile.TemporaryDirectory() as tmp:
        av = _sources_seen_by_cycle([_fake_event(hours_from_now=0.5, now=now)], now, tmp)
        assert av.fresh_within_s == 900, av.fresh_within_s
    with tempfile.TemporaryDirectory() as tmp:
        av = _sources_seen_by_cycle([_fake_event(hours_from_now=5, now=now)], now, tmp)
        assert av.fresh_within_s is None, av.fresh_within_s
    with tempfile.TemporaryDirectory() as tmp:
        # One event in its final hour is enough, whatever else is active.
        events = [_fake_event(hours_from_now=5, now=now, title="Later Event"), _fake_event(hours_from_now=0.5, now=now)]
        av = _sources_seen_by_cycle(events, now, tmp)
        assert av.fresh_within_s == 900, av.fresh_within_s
    print("PASS\n")


if __name__ == "__main__":
    test_score_and_record_event_skips_fx_cross_instruments_without_calling_score_bundle()
    test_nothing_is_scored_or_written_at_or_after_the_release()
    test_one_second_before_the_release_still_scores_and_records()
    test_prior_occurrence_row_does_not_suppress_or_seed_the_next_occurrence()
    test_stickiness_seed_comes_from_this_occurrences_own_latest_row()
    test_interval_far_when_nothing_active()
    test_interval_hourly_once_within_pre_event_window()
    test_interval_tighter_day_of_event()
    test_interval_final_within_1h_or_grace()
    test_interval_budget_fallback_applies_to_hourly_and_day_of_event_only()
    test_interval_budget_fallback_wakes_at_the_final_window_not_after_the_release()
    test_interval_caps_at_the_earliest_of_several_unresolved_events()
    test_interval_cap_ignores_a_resolved_event()
    test_interval_cap_ignores_an_unresolved_event_already_past_its_grace()
    test_interval_cap_with_no_events_changes_nothing()
    test_interval_cap_never_goes_below_the_floor()
    test_interval_inside_the_final_window_is_final_even_over_budget()
    test_interval_cap_also_shortens_the_normal_tiers()
    test_budget_log_prints_for_a_back_off_the_final_window_cap_shortened()
    test_budget_log_prints_for_a_full_one_hour_back_off()
    test_budget_log_stays_quiet_on_the_12_hour_far_tier()
    test_budget_log_stays_quiet_under_budget()
    test_budget_log_stays_quiet_when_the_cap_alone_sets_the_sleep()
    test_run_accumulator_cycle_logs_a_check_on_successful_fetch()
    test_run_accumulator_cycle_does_not_log_a_check_on_failed_fetch()
    test_accumulator_cycle_sets_fresh_window_near_release()
    test_four_active_events_in_one_run_write_one_check()
    test_budget_threshold_is_reached_by_runs_not_by_events()
    test_run_with_one_failed_fetch_and_the_rest_ok_still_writes_one_check()
    test_run_where_every_fetch_fails_writes_no_check()
    test_run_with_no_active_event_writes_no_check()
    test_run_check_stamps_the_run_time_for_the_last_check_readers()
    test_manual_single_event_check_still_writes_its_own_check()
    test_checks_every_cycle_regardless_of_how_far_out_the_event_is()
    test_no_cap_on_recorded_snapshots_multiple_material_changes_all_recorded()
    test_unchanged_score_is_checked_but_not_recorded()
    test_direction_flip_is_always_recorded_regardless_of_magnitude()
    test_build_top_contributions_ranks_by_weight_and_caps_at_limit()
    test_build_top_contributions_includes_usd_sentiment_and_url()
    test_build_top_contributions_returns_empty_list_for_no_contributions()
    test_build_top_contributions_returns_empty_list_when_total_weight_is_zero()
    test_build_confidence_multipliers_includes_only_real_signals()
    test_build_confidence_multipliers_empty_when_nothing_fired()
    test_is_material_change_threshold_boundary()
    test_is_material_change_crossing_thin_sample_threshold_is_material()
    test_precursor_events_found_via_graph_and_passed_to_score_bundle()
    test_print_direction_call_recorded_once_per_event()
    test_print_direction_none_call_writes_nothing()
    test_trend_signal_passed_to_score_bundle_when_gate_met()
    test_trend_signal_is_none_when_gate_not_met()
    test_trend_signal_is_none_when_dashboard_db_unreachable()
    test_trend_signal_is_none_when_read_itself_fails()
    test_print_call_passed_to_score_bundle()
    test_precursor_events_found_regardless_of_scoring_calendar_filter()
    test_high_impact_only_no_medium_widening()
    test_accumulator_includes_allowlisted_medium_events()
    test_run_accumulator_cycle_fetches_cot_once_per_cycle_not_per_event()
    test_score_and_record_event_passes_cot_positioning_through_to_score_bundle()
    test_accumulator_excludes_non_allowlisted_medium_events()
    test_failed_scoring_for_one_pair_does_not_stop_others()
    test_article_bundle_fetched_once_per_event_not_per_instrument()
    test_failed_calendar_fetch_returns_none_without_crashing()
    test_shift_back_one_month_normal_case()
    test_shift_back_one_month_year_rollover()
    test_kalshi_read_passed_to_score_bundle_for_numeric_event()
    test_kalshi_lookup_skipped_for_event_with_no_series_mapping()
    test_kalshi_lookup_skipped_for_unparseable_forecast()
    test_kalshi_fetch_failure_fails_open_without_crashing_cycle()
    test_kalshi_fetch_returning_none_fails_open_without_crashing_cycle()
    test_read_kalshi_signal_resolves_fomc_via_month_ticker()
    test_read_kalshi_signal_resolves_date_ticketed_event()
    test_article_contribution_row_keys_exact()
    test_every_article_recorded_with_prediction()
    test_unchanged_rescore_writes_no_evidence()
    test_evidence_write_failure_keeps_prediction()
    test_contribution_rows_record_same_incident()
    test_record_prediction_stores_same_incident_rows()
    print("All backtest_accumulator tests passed.")


def test_accumulator_iteration_heartbeats_only_on_a_completed_cycle():
    print("=== accumulator: run_accumulator_iteration heartbeats only when a cycle completed ===")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with patch.object(accumulator, "get_connection", lambda *a, **k: store.get_connection(db_path)), \
             patch.object(accumulator, "touch_heartbeat") as hb:
            with patch.object(accumulator, "run_accumulator_cycle", return_value=[]):
                interval = accumulator.run_accumulator_iteration(["XAUUSD"])
            hb.assert_called_once_with("article_accumulator")
            assert interval > 0
            hb.reset_mock()
            with patch.object(accumulator, "run_accumulator_cycle", return_value=None):
                interval = accumulator.run_accumulator_iteration(["XAUUSD"])
            hb.assert_not_called()
            assert interval == accumulator.ACCUMULATOR_FALLBACK_INTERVAL_SECONDS
    print("PASS\n")


# --- Calendar cache across FF fetch refusals (2026-12-15, PPI day) ---
# In the final hour the loop wakes every 5 minutes but FF may be fetched only
# once per 10 (shared cooldown), so every other fetch raised FetchCooldownError
# and the run was lost: 2-3 final-hour runs instead of ~12.

from data_layer.calendar_feed import FetchCooldownError


def _patched_cycle_env(tmp, fetch_side_effect):
    """Context managers for run_accumulator_cycle with a scripted fetch_calendar."""
    now_bundle = lambda event, *a, **k: EventNewsBundle(event=event, articles=[], as_of_utc=dt.datetime.now(UTC_TZ))
    return [
        patch.object(accumulator, "fetch_calendar", side_effect=fetch_side_effect),
        patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events),
        patch.object(accumulator, "build_all_preview_sources", return_value=[]),
        patch.object(accumulator, "build_event_news_bundle", side_effect=now_bundle),
        patch.object(accumulator, "score_bundle", return_value=_fake_result()),
        patch.object(accumulator, "DASHBOARD_DB_PATH", Path(tmp) / "dashboard.db"),
    ]


def _check_rows(db_path, now):
    conn = store.get_connection(db_path)
    rows = store.count_recent_checks(conn, since=now - dt.timedelta(days=30))
    conn.close()
    return rows


def test_cooldown_refusal_runs_on_the_cached_calendar():
    print("=== accumulator: a fetch refused by the FF cooldown 5 minutes after a good fetch still runs, on the cached calendar ===")
    now = dt.datetime(2026, 12, 15, 12, 30, tzinfo=UTC_TZ)
    event = _event_at(dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ), title="PPI m/m")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with contextlib.ExitStack() as stack:
            for cm in _patched_cycle_env(tmp, [[event], FetchCooldownError("cooldown")]):
                stack.enter_context(cm)
            first = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            second = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(minutes=5))
        assert first == [event]
        assert second == [event], "the cooldown refusal must fall back to the cached calendar"
        assert _check_rows(db_path, now) == 2, "both runs scored the active event"
    print("PASS\n")


def test_any_fetch_failure_runs_on_the_cached_calendar():
    print("=== accumulator: a real network failure within 30 minutes of a good fetch also uses the cache ===")
    now = dt.datetime(2026, 12, 15, 12, 30, tzinfo=UTC_TZ)
    event = _event_at(dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ), title="PPI m/m")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with contextlib.ExitStack() as stack:
            for cm in _patched_cycle_env(tmp, [[event], Exception("network down")]):
                stack.enter_context(cm)
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            second = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(minutes=30))
        assert second == [event], "exactly 30 minutes old is still usable"
    print("PASS\n")


def test_stale_cache_is_not_used():
    print("=== accumulator: a cache older than 30 minutes is not used: the failed fetch returns None and scores nothing ===")
    now = dt.datetime(2026, 12, 15, 11, 0, tzinfo=UTC_TZ)
    event = _event_at(dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ), title="PPI m/m")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with contextlib.ExitStack() as stack:
            for cm in _patched_cycle_env(tmp, [[event], FetchCooldownError("cooldown")]):
                stack.enter_context(cm)
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            second = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(minutes=31))
        assert second is None
        assert _check_rows(db_path, now) == 1, "only the first run scored"
    print("PASS\n")


def test_stale_cache_warning_says_the_cycle_was_skipped_and_why(capsys):
    print("=== accumulator: a failed fetch with a stale cache logs that NO run happened, with the cache age ===")
    now = dt.datetime(2026, 12, 15, 11, 0, tzinfo=UTC_TZ)
    event = _event_at(dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ), title="PPI m/m")
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with contextlib.ExitStack() as stack:
            for cm in _patched_cycle_env(tmp, [[event], FetchCooldownError("cooldown")]):
                stack.enter_context(cm)
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
            capsys.readouterr()
            accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now + dt.timedelta(minutes=31))
    out = capsys.readouterr().out
    assert "cycle skipped, nothing scored" in out
    assert "cached calendar is 1860s old" in out
    print("PASS\n")


def test_no_cache_failed_fetch_still_returns_none():
    print("=== accumulator: a failed fetch with nothing cached returns None, as before ===")
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(accumulator, "fetch_calendar", side_effect=FetchCooldownError("cooldown")):
            assert accumulator.run_accumulator_cycle(["XAUUSD"], db_path=Path(tmp) / "test.db") is None
    print("PASS\n")


def test_final_hour_gets_a_run_every_5_minutes_despite_the_cooldown():
    print("=== accumulator: T-60 .. T-5 with every other fetch refused: 12 runs scored, each asking for 5 minutes ===")
    release = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)
    event = _event_at(release, title="PPI m/m")
    times = [release - dt.timedelta(minutes=m) for m in range(60, 0, -5)]
    fetches = [[event] if i % 2 == 0 else FetchCooldownError("cooldown") for i in range(len(times))]
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with contextlib.ExitStack() as stack:
            for cm in _patched_cycle_env(tmp, fetches):
                stack.enter_context(cm)
            for when in times:
                events = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=when)
                assert events == [event], f"run at {when:%H:%M} lost"
                interval = accumulator.compute_accumulator_interval_seconds(events, now=when, recent_check_count=OVER_BUDGET)
                assert interval == accumulator.FINAL_INTERVAL_SECONDS
        assert _check_rows(db_path, release) == 12
    print("PASS\n")


def _simulate_loop(event, start, end):
    """
    The accumulator loop on a simulated clock: real cycles writing the real check_log, each sleep taken from the
    real rolling-24h count. Returns the wake times in [start, end].
    """
    wakes = []
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with contextlib.ExitStack() as stack:
            for cm in _patched_cycle_env(tmp, lambda *a, **k: [event]):
                stack.enter_context(cm)
            now = start
            while now <= end:
                wakes.append(now)
                events = accumulator.run_accumulator_cycle(["XAUUSD"], db_path=db_path, now=now)
                conn = store.get_connection(db_path)
                count = store.count_recent_checks(conn, since=now - dt.timedelta(hours=24))
                conn.close()
                now += dt.timedelta(seconds=accumulator.compute_accumulator_interval_seconds(
                    events, now=now, recent_check_count=count))
    return wakes


def test_release_day_backs_off_to_hourly_runs_and_keeps_the_final_hour_at_5_minutes():
    print("=== accumulator: a simulated release day: 20 runs, then hourly, then every 5 minutes from T-60 ===")
    release = dt.datetime(2026, 12, 15, 13, 30, tzinfo=UTC_TZ)
    window_start = release - dt.timedelta(hours=accumulator.FINAL_WINDOW_HOURS)
    wakes = _simulate_loop(_event_at(release, title="Release Day"), release - dt.timedelta(hours=24), release)

    before = [w for w in wakes if w < window_start]
    gaps = [(b - a).total_seconds() for a, b in zip(wakes, wakes[1:])]
    # The first 20 runs are 15 minutes apart; the 20th uses up the budget.
    assert gaps[:19] == [accumulator.DAY_OF_EVENT_INTERVAL_SECONDS] * 19
    # From there to the final window every gap is one hour; only the last may be cut short to wake at T-60.
    backed_off = gaps[19:len(before)]
    assert len(before) > accumulator.DAILY_CHECK_BUDGET_THRESHOLD and len(backed_off) >= 15
    assert backed_off[:-1] == [60 * 60] * (len(backed_off) - 1) and 0 < backed_off[-1] <= 60 * 60
    # The final hour is exempt: it opens on time and runs every 5 minutes up to the release, budget or not.
    final = [w for w in wakes if w >= window_start]
    assert final == [window_start + dt.timedelta(minutes=5 * i) for i in range(13)]
    print("PASS\n")


def _iteration_after_failed_cycle():
    with patch.object(accumulator, "run_accumulator_cycle", return_value=None), \
         patch.object(accumulator, "filter_relevant_events", side_effect=lambda events, **kwargs: events), \
         patch.object(accumulator, "touch_heartbeat") as hb:
        interval = accumulator.run_accumulator_iteration(["XAUUSD"])
    hb.assert_not_called()
    return interval


def test_failed_cycle_with_no_cache_sleeps_the_flat_fallback():
    print("=== accumulator: cold-start fetch failure, nothing cached: 15-minute fallback ===")
    assert accumulator._calendar_cache is None
    assert _iteration_after_failed_cycle() == accumulator.ACCUMULATOR_FALLBACK_INTERVAL_SECONDS
    print("PASS\n")


def test_failed_cycle_retries_on_the_cached_events_tier():
    print("=== accumulator: failed cycle inside a final window known from the (even stale) cache retries in 5 minutes, not 15 ===")
    now = dt.datetime.now(UTC_TZ)
    soon = _fake_event(hours_from_now=0.5, now=now)
    accumulator._calendar_cache = (now - dt.timedelta(hours=2), [soon])
    assert _iteration_after_failed_cycle() == accumulator.FINAL_INTERVAL_SECONDS

    # A far tier from the cache never stretches the fallback past 15 minutes.
    far = _fake_event(hours_from_now=PRE_EVENT_WINDOW_HOURS + 50, now=now)
    accumulator._calendar_cache = (now, [far])
    assert _iteration_after_failed_cycle() == accumulator.ACCUMULATOR_FALLBACK_INTERVAL_SECONDS
    print("PASS\n")


# --- A past event stops forcing the 15-minute tier (2026-12-15) ---
# FF's feed never carries an actual, so `if event.actual` never skipped a
# released event and every past event of the week pinned the 15-minute tier.

def test_interval_ignores_an_event_past_its_grace_window():
    print("=== accumulator interval: an event released 2 hours ago (no actual) gives FAR, not 15 minutes ===")
    now = dt.datetime(2026, 12, 15, 15, 30, tzinfo=UTC_TZ)
    past = _fake_event(hours_from_now=-2, now=now)
    assert accumulator.compute_accumulator_interval_seconds([past], now=now) == accumulator.FAR_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_past_event_does_not_mask_the_next_events_tier():
    print("=== accumulator interval: a past event plus one 40 hours out gives the hourly tier ===")
    now = dt.datetime(2026, 12, 15, 15, 30, tzinfo=UTC_TZ)
    events = [_fake_event(hours_from_now=-2, now=now, title="Past"), _fake_event(hours_from_now=40, now=now, title="Next")]
    assert accumulator.compute_accumulator_interval_seconds(events, now=now) == accumulator.HOURLY_INTERVAL_SECONDS
    print("PASS\n")


def test_interval_grace_window_edge():
    print("=== accumulator interval: 29 minutes after release still FINAL; 31 minutes after, ignored ===")
    now = dt.datetime(2026, 12, 15, 14, 0, tzinfo=UTC_TZ)
    assert accumulator.compute_accumulator_interval_seconds(
        [_fake_event(hours_from_now=-29 / 60, now=now)], now=now,
    ) == accumulator.FINAL_INTERVAL_SECONDS
    assert accumulator.compute_accumulator_interval_seconds(
        [_fake_event(hours_from_now=-31 / 60, now=now)], now=now,
    ) == accumulator.FAR_INTERVAL_SECONDS
    print("PASS\n")
