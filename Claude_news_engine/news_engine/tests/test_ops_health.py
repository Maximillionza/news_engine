# tests/test_ops_health.py
# B4 O6: the health check grades every job, feed, classifier and Tier 1 capture
# against its expected interval, and turns red items into at most one Telegram
# notice per UTC day. In-memory dashboard/backtest/alerts DBs, a tmp ops DB and
# a tmp macro marker; nothing real is read or sent.
from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from alerting import store as alerting_store
from data_layer.tier1_events import TIER1_FORMULA_SOURCE, TIER1_MARKET_IMPLIED_SOURCE, TIER1_ODDS_SOURCE
from ops import health
from ops import state as ops_state
from scoring import backtest_store as bs
from webapp import store as ws

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 20, 10, 0, tzinfo=UTC)

EXPECTED_KEYS = [
    "shock_poll", "outcome_confirm", "reaction_incremental", "reaction_baselines",
    "tier1_capture_daily", "tier1_capture_weekly", "tier1_research", "tier1_alerts", "nowcast_live",
    "shock_reality_check", "article_accumulator", "calendar_refresh", "actuals_sla", "macro_calendar",
    "classifier:ollama", "classifier:claude",
    "feed:reuters_business", "feed:cnbc_top_news", "feed:cnbc_economy", "feed:investing_com_forex",
]


def _open(tmp_path: Path, tracking_since: dt.datetime = NOW - dt.timedelta(days=30), name: str = "ops.db"):
    return SimpleNamespace(
        dash=ws.get_connection(":memory:"),
        bt=bs.get_connection(":memory:"),
        alerts=alerting_store.get_connection(":memory:"),
        ops=ops_state.get_connection(tmp_path / name, now=tracking_since),
        marker=tmp_path / "macro_marker",
        failure_marker=tmp_path / "macro_failure",
    )


@pytest.fixture
def c(tmp_path: Path):
    conns = _open(tmp_path)
    yield conns
    for conn in (conns.dash, conns.bt, conns.alerts, conns.ops):
        try:
            conn.close()
        except Exception:
            pass


def _build(c, now: dt.datetime = NOW) -> dict[str, health.HealthItem]:
    items = health.build_health(
        now, dash_conn=c.dash, bt_conn=c.bt, alerts_conn=c.alerts, ops_conn=c.ops, macro_marker_path=c.marker,
        macro_failure_marker_path=c.failure_marker)
    return {item.key: item for item in items}


def _fresh_jobs(c, now: dt.datetime = NOW) -> None:
    for job in ops_state.JOB_NAMES:
        ops_state.record_job_run(c.ops, job, now - dt.timedelta(minutes=1), 0)


def _event(c, title: str, when: str, country: str = "USD") -> None:
    c.dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (title, when, None, None, None, None, when, when, "live", "High", country))
    c.dash.commit()


def _tier1_call(c, title: str, event_time: str, logged_at: str, source: str = "BLS consensus") -> None:
    c.bt.execute(
        "INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, confidence, source, "
        "predicted_direction, logged_at_utc) VALUES (?,?,?,?,?,?,?,?)",
        (title, "XAUUSD", event_time, "0.3%", "Likely", source, "bullish", logged_at))
    c.bt.commit()


def _macro(c, event_date: str, recorded_at: str) -> None:
    c.dash.execute(
        "INSERT INTO macro_calendar (event_title, event_date, estimated_time_utc, time_source, confirmed, "
        "confirmed_event_time_utc, source, recorded_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
        (f"Event {event_date}", event_date, None, "unconfirmed", 0, None, "fred", recorded_at, recorded_at))
    c.dash.commit()


def _alert(c, method: str, detected: dt.datetime) -> None:
    alerting_store.record_alert(
        c.alerts, headline=f"headline {method} {detected.isoformat()}", source="cnbc_top_news",
        url="https://example.com", published_utc=detected, detected_at_utc=detected, category="geopolitical",
        severity="Medium", classification_method=method, rationale=None, affected_symbols=[])


def _clean_feeds(c, now: dt.datetime = NOW) -> None:
    for name in ("reuters_business", "cnbc_top_news", "cnbc_economy", "investing_com_forex"):
        alerting_store.record_source_success(c.alerts, name, now - dt.timedelta(minutes=1))


def test_health_flags_the_three_known_silent_failures(c):
    _fresh_jobs(c)
    _clean_feeds(c)
    _event(c, "ISM Services PMI", "2026-10-15T12:30:00+00:00")
    _event(c, "CPI m/m", "2026-10-14T12:30:00+00:00")
    _tier1_call(c, "ISM Services PMI", "2026-09-14T12:30:00+00:00", "2026-09-13T08:00:00+00:00")
    for day in ("2026-08-20", "2026-09-03", "2026-09-17"):
        _macro(c, day, "2026-08-16T10:48:00+00:00")
    alerting_store.set_provider_cooldown(c.alerts, "claude", dt.datetime(2026, 10, 20, 9, 55, tzinfo=UTC))
    _alert(c, "llm", dt.datetime(2026, 10, 14, 9, 0, tzinfo=UTC))
    _alert(c, "llm_ollama", dt.datetime(2026, 10, 19, 9, 0, tzinfo=UTC))
    _alert(c, "llm_ollama", dt.datetime(2026, 10, 20, 8, 0, tzinfo=UTC))

    items = _build(c)

    assert items["tier1_research"].status == "red"
    assert "ISM Services PMI" in items["tier1_research"].detail
    assert items["nowcast_live"].status == "red"
    assert "CPI m/m" in items["nowcast_live"].detail
    assert items["macro_calendar"].status == "red"
    assert "2026-09-17" in items["macro_calendar"].detail
    assert items["classifier:claude"].status == "red"
    assert items["classifier:ollama"].status == "ok"
    assert items["shock_poll"].status == "ok"
    assert health.overall_status(list(items.values())) == "red"


def test_job_heartbeat_statuses_follow_amber_and_red_thresholds(c):
    for minutes, expected in ((5, "ok"), (15, "amber"), (31, "red")):
        ops_state.record_job_run(c.ops, "shock_poll", NOW - dt.timedelta(minutes=minutes), 0)
        item = _build(c)["shock_poll"]
        assert item.status == expected, minutes
        assert item.age_seconds == minutes * 60
        assert item.expected_every_seconds == 120


def test_never_run_job_is_amber_until_red_after_tracking(tmp_path):
    young = _open(tmp_path, tracking_since=NOW - dt.timedelta(days=1), name="young.db")
    item = _build(young)["tier1_capture_weekly"]
    assert item.status == "amber"
    assert "no successful run" in item.detail
    assert item.last_success_utc is None

    old = _open(tmp_path, tracking_since=NOW - dt.timedelta(days=10), name="old.db")
    assert _build(old)["tier1_capture_weekly"].status == "red"


def test_missed_release_compares_naive_and_offset_stamps_as_instants(tmp_path):
    on_time = _open(tmp_path, name="a.db")
    _research_heartbeat(on_time, dt.timedelta(hours=1))      # FIX: a missing research heartbeat is amber on its own
    _event(on_time, "ISM Services PMI", "2026-10-15T12:30:00")
    _tier1_call(on_time, "ISM Services PMI", "2026-10-15T12:30:00+00:00", "2026-10-15T14:29:00+02:00")
    assert _build(on_time)["tier1_research"].status == "ok"

    late = _open(tmp_path, name="b.db")
    _research_heartbeat(late, dt.timedelta(hours=1))      # FIX: a missing research heartbeat is amber on its own
    _event(late, "ISM Services PMI", "2026-10-15T12:30:00")
    _tier1_call(late, "ISM Services PMI", "2026-10-15T12:30:00+00:00", "2026-10-15T14:31:00+02:00")
    item = _build(late)["tier1_research"]
    assert item.status == "red"
    assert "missed: ISM Services PMI 2026-10-15 14:30 SAST" in item.detail


def test_missed_release_ignores_non_usd_and_out_of_window_occurrences(c):
    _research_heartbeat(c, dt.timedelta(hours=1))      # FIX: a missing research heartbeat is amber on its own
    _event(c, "ISM Services PMI", "2026-10-15T12:30:00+00:00", country="EUR")
    _event(c, "Core Retail Sales m/m", "2026-10-10T12:30:00+00:00")      # 10 days back: outside the 7-day lookback
    assert _build(c)["tier1_research"].status == "ok"


def test_missed_release_detail_lists_three_then_counts_the_rest(c):
    _research_heartbeat(c, dt.timedelta(hours=1))      # FIX: a missing research heartbeat is amber on its own
    for day in (13, 14, 15, 16, 17):
        _event(c, "ISM Services PMI", f"2026-10-{day}T12:30:00+00:00")
    item = _build(c)["tier1_research"]
    assert item.status == "red"
    assert item.detail.count("ISM Services PMI") == 3
    assert item.detail.endswith("and 2 more")


def _odds_row(c, title: str, event_time: str, logged_at: str, instrument: str = "*") -> None:
    c.bt.execute(
        "INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, confidence, source, "
        "predicted_direction, logged_at_utc, p_higher, p_source, p_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (title, instrument, event_time, "Kalshi X odds", "Guessing", TIER1_ODDS_SOURCE, "neutral", logged_at, 0.28,
         "kalshi_ladder", "one_sided"))
    c.bt.commit()


def test_odds_rows_never_change_a_health_state(c):
    """Odds are not calls: a missed or due release, the research heartbeat and the late check read as without them."""
    _clean_feeds(c)
    missed, due = "2026-10-15T14:00:00+00:00", "2026-10-21T06:00:00+00:00"
    _event(c, "ISM Services PMI", missed)
    _event(c, "FOMC Statement", due)
    _event(c, "CPI m/m", due)
    covered = "2026-10-20T18:00:00+00:00"                    # has a call, its 24 h late check is still missing
    _event(c, "FOMC Meeting Minutes", covered)
    _tier1_call(c, "FOMC Meeting Minutes", covered, "2026-10-17T08:00:00+00:00")
    before = _build(c)
    assert before["tier1_research"].status == "red" and "late check missing" in before["tier1_research"].detail
    for instrument in ("*", "XAUUSD"):
        _odds_row(c, "ISM Services PMI", missed, "2026-10-15T05:00:00+00:00", instrument)
        for title in ("FOMC Statement", "CPI m/m"):
            _odds_row(c, title, due, "2026-10-20T05:00:00+00:00", instrument)
        _odds_row(c, "FOMC Meeting Minutes", covered, "2026-10-20T05:00:00+00:00", instrument)
    assert _build(c) == before


def test_tier1_research_amber_when_a_release_within_24h_has_no_call(c):
    when = (NOW + dt.timedelta(hours=20)).isoformat()
    _event(c, "FOMC Statement", when)
    item = _build(c)["tier1_research"]
    assert item.status == "amber"
    assert "due within 24h without a call" in item.detail
    assert "FOMC Statement" in item.detail

    _tier1_call(c, "FOMC Statement", when, (NOW - dt.timedelta(hours=1)).isoformat())
    assert _build(c)["tier1_research"].status == "ok"


def test_research_check_ignores_capture_sources(c):
    # B12: Kalshi and Cleveland rows come from the capture task, not the LLM research task; counting them would
    # make the research line look alive while the research task is dead.
    llm_at = NOW - dt.timedelta(days=3)
    _tier1_call(c, "ISM Services PMI", "2026-10-15T12:30:00+00:00", llm_at.isoformat())
    _tier1_call(c, "Non-Farm Employment Change", "2026-11-06T13:30:00+00:00",
                (NOW - dt.timedelta(hours=2)).isoformat(), source=TIER1_MARKET_IMPLIED_SOURCE)
    _tier1_call(c, "CPI m/m", "2026-11-12T13:30:00+00:00",
                (NOW - dt.timedelta(hours=1)).isoformat(), source=TIER1_FORMULA_SOURCE)
    assert _build(c)["tier1_research"].last_success_utc == llm_at


def test_nowcast_live_ok_with_a_pre_release_live_snapshot(c):
    release = dt.datetime(2026, 10, 14, 12, 30, tzinfo=UTC)
    _event(c, "CPI m/m", release.isoformat())
    bs.record_nowcast_snapshot(c.bt, "CPI m/m", release, 0.3, release - dt.timedelta(hours=10), "cleveland", "live")
    item = _build(c)["nowcast_live"]
    assert item.status == "ok"
    assert item.last_success_utc is not None


def test_outcome_confirm_amber_when_a_prediction_waits_more_than_3_days(c):
    _fresh_jobs(c)
    bs.record_prediction(c.bt, "NFP", "XAUUSD", NOW - dt.timedelta(days=5), 0.6, "bullish", 0.4, 3, False,
                         scored_at_utc=NOW - dt.timedelta(days=6))
    bs.record_prediction(c.bt, "CPI", "XAUUSD", NOW - dt.timedelta(days=1), 0.6, "bullish", 0.4, 3, False,
                         scored_at_utc=NOW - dt.timedelta(days=2))
    item = _build(c)["outcome_confirm"]
    assert item.status == "amber"
    assert "1 awaiting more than 3 days (no price data)" in item.detail


def test_feed_states_backoff_amber_and_two_weeks_failing_red(c):
    for minutes in (6, 4, 2):
        alerting_store.record_source_failure(
            c.alerts, "reuters_business", NOW - dt.timedelta(minutes=minutes), "boom", NOW + dt.timedelta(minutes=8))
    alerting_store.record_source_failure(c.alerts, "cnbc_top_news", NOW - dt.timedelta(days=15), "boom", None)
    alerting_store.record_source_failure(
        c.alerts, "cnbc_top_news", NOW - dt.timedelta(hours=1), "boom", NOW + dt.timedelta(hours=5))
    alerting_store.record_source_success(c.alerts, "cnbc_economy", NOW - dt.timedelta(minutes=1))

    items = _build(c)

    assert items["feed:reuters_business"].status == "amber"
    assert "in backoff until" in items["feed:reuters_business"].detail
    assert items["feed:cnbc_top_news"].status == "red"
    assert "candidate to drop" in items["feed:cnbc_top_news"].detail
    assert items["feed:cnbc_economy"].status == "ok"
    assert items["feed:investing_com_forex"].status == "amber"
    assert items["feed:investing_com_forex"].detail == "no poll recorded yet"


def test_feed_with_one_failure_is_amber(c):
    alerting_store.record_source_failure(c.alerts, "cnbc_economy", NOW - dt.timedelta(minutes=2), "boom", None)
    item = _build(c)["feed:cnbc_economy"]
    assert item.status == "amber"
    assert item.detail == "1 consecutive failure(s)"


def test_classifier_intermittent_failures_are_amber(c):
    _alert(c, "llm_ollama", NOW - dt.timedelta(hours=2))
    alerting_store.set_provider_cooldown(c.alerts, "ollama", NOW - dt.timedelta(hours=1))
    item = _build(c)["classifier:ollama"]
    assert item.status == "amber"
    assert item.detail == "intermittent failures in the last 24h"


def test_classifier_failure_with_no_success_ever_is_red(c):
    alerting_store.set_provider_cooldown(c.alerts, "claude", NOW + dt.timedelta(minutes=5))
    item = _build(c)["classifier:claude"]
    assert item.status == "red"
    assert "last success never" in item.detail
    assert "cooling down until 2026-10-20 12:05 SAST" in item.detail


def test_macro_calendar_red_when_horizon_exhausted_even_if_recently_refreshed(c):
    c.marker.write_text((NOW - dt.timedelta(days=1)).isoformat())
    _macro(c, "2026-10-19", (NOW - dt.timedelta(days=1)).isoformat())
    item = _build(c)["macro_calendar"]
    assert item.status == "red"
    assert "2026-10-19" in item.detail


def test_macro_calendar_ok_when_refreshed_with_rows_ahead(c):
    c.marker.write_text((NOW - dt.timedelta(days=1)).isoformat())
    _macro(c, "2026-11-20", (NOW - dt.timedelta(days=1)).isoformat())
    assert _build(c)["macro_calendar"].status == "ok"


def test_macro_calendar_detail_says_fred_under_maintenance(c):
    c.marker.write_text((NOW - dt.timedelta(days=1)).isoformat())
    _macro(c, "2026-11-20", (NOW - dt.timedelta(days=1)).isoformat())
    status_before = _build(c)["macro_calendar"].status
    c.failure_marker.write_text((NOW - dt.timedelta(hours=2)).isoformat())
    item = _build(c)["macro_calendar"]
    assert "FRED under maintenance" in item.detail
    assert item.status == status_before


def test_macro_calendar_ignores_failure_older_than_last_refresh(c):
    c.marker.write_text((NOW - dt.timedelta(hours=2)).isoformat())
    _macro(c, "2026-11-20", (NOW - dt.timedelta(hours=2)).isoformat())
    c.failure_marker.write_text((NOW - dt.timedelta(days=1)).isoformat())
    assert "FRED under maintenance" not in _build(c)["macro_calendar"].detail


def test_macro_failure_marker_path_matches_the_refresh_script():
    from scripts import refresh_macro_calendar
    assert health.MACRO_FAILURE_MARKER_PATH == refresh_macro_calendar._LAST_MACRO_FAILURE_FILE


def test_data_timestamp_counts_when_the_job_has_no_run_record(c):
    bs.record_check(c.bt, NOW - dt.timedelta(hours=2))
    item = _build(c)["article_accumulator"]
    assert item.status == "ok"
    assert item.last_success_utc == NOW - dt.timedelta(hours=2)


def test_one_failing_check_does_not_break_the_others(c):
    _fresh_jobs(c)
    c.dash.close()
    items = _build(c)
    for key in ("tier1_research", "nowcast_live", "calendar_refresh", "macro_calendar"):
        assert items[key].status == "amber", key
        assert items[key].detail.startswith("check failed"), key
    assert items["shock_poll"].status == "ok"
    assert items["outcome_confirm"].status == "ok"


def test_item_keys_and_order_are_stable(c):
    keys = [item.key for item in health.build_health(
        NOW, dash_conn=c.dash, bt_conn=c.bt, alerts_conn=c.alerts, ops_conn=c.ops, macro_marker_path=c.marker,
        macro_failure_marker_path=c.failure_marker)]
    assert keys == EXPECTED_KEYS


def test_provider_method_map_matches_poll_once():
    from alerting import poll_once
    assert health.PROVIDER_METHOD == poll_once._METHOD_BY_PROVIDER


def test_macro_marker_path_matches_the_refresh_script():
    from scripts import refresh_macro_calendar
    assert health.MACRO_MARKER_PATH == refresh_macro_calendar._LAST_MACRO_REFRESH_FILE


def test_awaiting_stuck_threshold_matches_the_final_no_reaction_rule():
    from scripts import confirm_backtest_outcomes
    assert health.AWAITING_STUCK_AFTER == confirm_backtest_outcomes.FINAL_NO_REACTION_AFTER


def test_job_detail_names_a_failed_last_run(c):
    ops_state.record_job_run(c.ops, "outcome_confirm", NOW - dt.timedelta(minutes=10), 0)
    ops_state.record_job_run(c.ops, "outcome_confirm", NOW - dt.timedelta(minutes=5), 1)
    item = _build(c)["outcome_confirm"]
    assert item.status == "ok"                  # graded on the last success, 10 min ago
    assert "exited 1" in item.detail


def test_health_item_dict_has_exact_keys_and_whole_second_age():
    item = health.HealthItem(
        key="shock_poll", label="Shock poll", status="ok", last_success_utc=NOW, age_seconds=61.4,
        expected_every_seconds=120, detail="")
    d = health.health_item_dict(item)
    assert set(d) == {"key", "label", "status", "last_success_utc", "age_seconds", "expected_every_seconds", "detail"}
    assert d["last_success_utc"] == NOW.isoformat()
    assert d["age_seconds"] == 61
    blank = health.health_item_dict(health.HealthItem("x", "X", "amber", None, None, 60, "d"))
    assert blank["last_success_utc"] is None and blank["age_seconds"] is None


def test_overall_status_is_the_worst():
    def item(status: str) -> health.HealthItem:
        return health.HealthItem("k", "K", status, None, None, 60, "")
    assert health.overall_status([item("ok"), item("ok")]) == "ok"
    assert health.overall_status([item("ok"), item("amber")]) == "amber"
    assert health.overall_status([item("amber"), item("red"), item("ok")]) == "red"


# ---------------------------------------------------------------------------
# Daily Telegram notice
# ---------------------------------------------------------------------------
RED = health.HealthItem("macro_calendar", "Macro calendar (FRED)", "red", None, None, 86400,
                        "no macro_calendar rows after 2026-09-17")
RED2 = health.HealthItem("classifier:claude", "Shock classifier: claude", "red", None, None, 86400, "failing")
AMBER = health.HealthItem("feed:cnbc_economy", "Feed: cnbc_economy", "amber", None, None, 120,
                          "1 consecutive failure(s)")


def _conn_tuple(c) -> tuple:
    return (c.dash, c.bt, c.alerts, c.ops)


def test_health_notice_sent_once_per_utc_day_listing_red_items_only(c, monkeypatch):
    build = MagicMock(return_value=[RED, AMBER, RED2])
    monkeypatch.setattr(health, "build_health", build)
    send = MagicMock(return_value=True)

    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is True
    assert send.call_count == 1
    text = send.call_args.args[0]
    assert "Macro calendar (FRED): no macro_calendar rows after 2026-09-17" in text
    assert "Shock classifier: claude" in text
    assert "cnbc_economy" not in text
    assert "2 item(s) need attention" in text
    assert "2026-10-20 12:00 SAST" in text
    assert ops_state.health_notice_sent(c.ops, NOW.date())

    later = NOW + dt.timedelta(hours=13)        # 23:00Z, same UTC day
    assert health.maybe_send_health_notice(later, send=send, connections=_conn_tuple(c)) is False
    assert send.call_count == 1
    assert build.call_count == 1                 # the ledger is checked before building

    next_day = NOW + dt.timedelta(hours=14)     # 00:00Z the next UTC day
    assert health.maybe_send_health_notice(next_day, send=send, connections=_conn_tuple(c)) is True
    assert send.call_count == 2


def test_failed_send_leaves_the_day_open(c, monkeypatch):
    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[RED]))
    send = MagicMock(side_effect=[False, True])
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is False
    assert not ops_state.health_notice_sent(c.ops, NOW.date())
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is True
    assert send.call_count == 2
    assert ops_state.health_notice_sent(c.ops, NOW.date())


def test_no_red_items_sends_nothing(c, monkeypatch):
    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[AMBER]))
    send = MagicMock(return_value=True)
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is False
    send.assert_not_called()
    assert not ops_state.health_notice_sent(c.ops, NOW.date())


def test_notice_never_raises(c, monkeypatch, capsys):
    monkeypatch.setattr(health, "build_health", MagicMock(side_effect=RuntimeError("boom")))
    send = MagicMock(return_value=True)
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is False
    send.assert_not_called()
    assert "[ops.health] WARNING" in capsys.readouterr().out

    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[RED]))
    assert health.maybe_send_health_notice(
        NOW, send=MagicMock(side_effect=RuntimeError("net")), connections=_conn_tuple(c)) is False


def test_notice_with_its_own_connections_closes_them(monkeypatch, tmp_path):
    opened = _open(tmp_path)
    monkeypatch.setattr(ops_state, "get_connection", lambda *a, **k: opened.ops)
    monkeypatch.setattr(health, "open_data_connections", lambda: (opened.dash, opened.bt, opened.alerts))
    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[RED]))
    send = MagicMock(return_value=True)
    assert health.maybe_send_health_notice(NOW, send=send) is True
    assert send.call_count == 1
    with pytest.raises(Exception):
        opened.ops.execute("SELECT 1")


def test_notice_with_own_connections_opens_only_ops_when_the_day_is_done(monkeypatch, tmp_path):
    opened = _open(tmp_path)
    ops_state.record_health_notice(opened.ops, NOW.date(), NOW, "x")
    monkeypatch.setattr(ops_state, "get_connection", lambda *a, **k: opened.ops)
    data_opener = MagicMock(side_effect=AssertionError("data DBs must not be opened"))
    monkeypatch.setattr(health, "open_data_connections", data_opener)
    assert health.maybe_send_health_notice(NOW, send=MagicMock()) is False
    data_opener.assert_not_called()
    with pytest.raises(Exception):
        opened.ops.execute("SELECT 1")  # the ops connection it opened was closed


def test_notice_claims_the_day_before_sending(c, monkeypatch):
    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[RED]))
    seen = []

    def send(text):
        seen.append(ops_state.health_notice_sent(c.ops, NOW.date()))
        return True

    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is True
    assert seen == [True]  # the claim existed while the send ran


def test_a_trigger_that_loses_the_claim_race_does_not_send(c, monkeypatch):
    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[RED]))
    monkeypatch.setattr(ops_state, "health_notice_sent", lambda *a: False)  # stale read: day looked open
    ops_state.record_health_notice(c.ops, NOW.date(), NOW, "other trigger")
    send = MagicMock(return_value=True)
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is False
    send.assert_not_called()


def test_a_raising_send_releases_the_claim(c, monkeypatch):
    monkeypatch.setattr(health, "build_health", MagicMock(return_value=[RED]))
    assert health.maybe_send_health_notice(
        NOW, send=MagicMock(side_effect=RuntimeError("net")), connections=_conn_tuple(c)) is False
    assert not ops_state.health_notice_sent(c.ops, NOW.date())


def test_job_that_ran_but_never_succeeded_shows_its_last_exit_code(c):
    ops_state.record_job_run(c.ops, "tier1_capture_weekly", NOW - dt.timedelta(hours=2), 2)
    item = _build(c)["tier1_capture_weekly"]
    assert item.last_success_utc is None
    assert "no successful run" in item.detail
    assert "last run 2026-10-20 10:00 SAST exited 2" in item.detail


def test_shock_reality_check_detail_carries_last_grading_line(c):
    _fresh_jobs(c)
    line = "graded 4: right 1, wrong 1, no_move 0, no_lean 2, no_data 0, no_baseline 0; pending 0"
    alerting_store.record_grading_run(c.alerts, NOW - dt.timedelta(hours=2), "weekly", {}, line)
    detail = _build(c)["shock_reality_check"].detail
    assert "last grading 2026-10-20 10:00 SAST" in detail      # 08:00Z is 10:00 SAST
    assert line in detail


def test_shock_reality_check_status_unchanged_by_grading_run(c):
    _fresh_jobs(c)
    before = _build(c)["shock_reality_check"]
    c.alerts.execute("DROP TABLE shock_grading_runs")          # no table: detail unchanged, nothing raised
    c.alerts.commit()
    assert _build(c)["shock_reality_check"] == before
    c.alerts.executescript(alerting_store._SCHEMA)
    alerting_store.record_grading_run(c.alerts, NOW, "weekly", {}, "graded 0: all quiet")
    after = _build(c)["shock_reality_check"]
    assert (after.status, after.last_success_utc, after.age_seconds) == (
        before.status, before.last_success_utc, before.age_seconds)
    assert "graded 0: all quiet" in after.detail


# ---------------------------------------------------------------------------
# ACT: actuals_sla -- numeric USD releases still without an actual 15 minutes after release
# ---------------------------------------------------------------------------
PCE = "Core PCE Price Index m/m"          # official (BEA); the gate decides whether it is polled
VERIFIED = health.coverage.GateResult("verified", 5, 5, "ok")
SUSPECT = health.coverage.GateResult("suspect", 1, 5, "ok")
KEY_INACTIVE = health.coverage.GateResult("key_inactive", 0, 0, "none")


def _numeric_event(c, title: str, when: dt.datetime, forecast: str | None = "0.3%", previous: str | None = "0.2%") -> None:
    c.dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (title, when.isoformat(), forecast, previous, None, None, when.isoformat(), when.isoformat(), "live", "High", "USD"))
    c.dash.commit()


def _sla(c, gate: dict, now: dt.datetime = NOW) -> health.HealthItem:
    conns = {"dash": c.dash, "bt": c.bt, "alerts": c.alerts, "ops": c.ops}
    return health._actuals_sla_check(now, conns, gate)


def _heartbeat(c, age: dt.timedelta = dt.timedelta(minutes=1)) -> None:
    ops_state.record_job_run(c.ops, "actuals_poller", NOW - age, 0)


def test_sla_ok_when_nothing_overdue(c):
    _heartbeat(c)
    _numeric_event(c, PCE, NOW - dt.timedelta(minutes=10))          # inside the 15 minute grace
    _numeric_event(c, PCE, NOW - dt.timedelta(hours=25))            # outside the 24 h lookback
    item = _sla(c, {PCE: VERIFIED})
    assert item.status == "ok"
    assert item.detail == ""
    assert item.expected_every_seconds == 900


def test_sla_red_lists_title_time_minutes_and_reason(c):
    _heartbeat(c)
    _numeric_event(c, PCE, dt.datetime(2026, 10, 20, 8, 30, tzinfo=UTC))
    item = _sla(c, {PCE: KEY_INACTIVE})
    assert item.status == "red"
    assert item.detail == f"1 overdue: {PCE} 10:30 SAST, 90 min late (gate: key_inactive)"


def test_sla_gate_not_run_when_the_title_has_no_gate_result(c):
    _heartbeat(c)
    _numeric_event(c, PCE, NOW - dt.timedelta(minutes=30))
    assert "(gate: not run)" in _sla(c, {}).detail


def test_sla_proprietary_only_is_amber(c):
    _heartbeat(c)
    _numeric_event(c, "ISM Services PMI", NOW - dt.timedelta(hours=1))
    item = _sla(c, {})
    assert item.status == health.SLA_PROPRIETARY_STATUS == "amber"
    assert "(proprietary)" in item.detail
    # one gap that can be fixed makes the whole item red
    _numeric_event(c, "Industrial Production m/m", NOW - dt.timedelta(minutes=40))
    mixed = _sla(c, {})
    assert mixed.status == "red"
    assert "(not mapped)" in mixed.detail and "(proprietary)" in mixed.detail


def test_sla_excludes_no_actual_expected_and_text_only(c):
    _heartbeat(c)
    _numeric_event(c, "FOMC Member Waller Speaks", NOW - dt.timedelta(hours=2), forecast="1.0%")
    _numeric_event(c, PCE, NOW - dt.timedelta(hours=2), forecast=None, previous=None)
    assert _sla(c, {PCE: VERIFIED}).status == "ok"


def test_sla_lists_oldest_first_three_then_a_count(c):
    _heartbeat(c)
    for minutes in (30, 50, 40, 60):
        _numeric_event(c, PCE, NOW - dt.timedelta(minutes=minutes))
    detail = _sla(c, {PCE: VERIFIED}).detail
    assert detail.startswith("4 overdue: ") and detail.endswith(" and 1 more")
    assert detail.index("60 min late") < detail.index("50 min late") < detail.index("40 min late")


def _reason(c, gate: dict, minutes: int = 30, poller_age: dt.timedelta | None = dt.timedelta(minutes=1)) -> str:
    if poller_age is not None:
        _heartbeat(c, poller_age)
    release = NOW - dt.timedelta(minutes=minutes)
    _numeric_event(c, PCE, release)
    return _sla(c, gate).detail


def test_sla_reason_key_inactive(c):
    ops_state.record_source_status(c.ops, "bea", False, NOW - dt.timedelta(minutes=5), "KeyInactiveError")
    assert _reason(c, {PCE: VERIFIED}).endswith("(key inactive)")


def test_sla_reason_poller_not_running(c):
    assert _reason(c, {PCE: VERIFIED}, poller_age=None).endswith("(poller not running)")


def test_sla_reason_poller_stale_heartbeat(c):
    assert _reason(c, {PCE: VERIFIED}, poller_age=dt.timedelta(minutes=11)).endswith("(poller not running)")


def test_sla_reason_source_down(c):
    ops_state.record_source_status(c.ops, "bea", False, NOW - dt.timedelta(minutes=5), "SourceRateLimited")
    assert _reason(c, {PCE: VERIFIED}).endswith("(source down)")


def test_sla_source_error_before_the_release_or_after_a_good_call_is_not_down(c):
    ops_state.record_source_status(c.ops, "bea", False, NOW - dt.timedelta(minutes=50), "SourceRateLimited")
    assert _reason(c, {PCE: VERIFIED}).endswith("(awaiting publication)")        # error predates the release
    ops_state.record_source_status(c.ops, "bea", False, NOW - dt.timedelta(minutes=20), "SourceRateLimited")
    ops_state.record_source_status(c.ops, "bea", True, NOW - dt.timedelta(minutes=2))
    assert _sla(c, {PCE: VERIFIED}).detail.endswith("(awaiting publication)")     # a later ok call wins


def test_sla_reason_awaiting_publication(c):
    assert _reason(c, {PCE: VERIFIED}).endswith("(awaiting publication)")


def test_overdue_reason_priority_is_not_mapped_then_proprietary_then_gate():
    sources: dict = {}
    args = (NOW - dt.timedelta(minutes=30), NOW, {}, sources, None)
    assert health.overdue_reason("Industrial Production m/m", *args) == "not mapped"
    assert health.overdue_reason("ISM Services PMI", *args) == "proprietary"
    assert health.overdue_reason(PCE, *args) == "gate: not run"


def test_health_notice_includes_overdue_actuals(c, monkeypatch):
    _heartbeat(c)
    _numeric_event(c, PCE, dt.datetime(2026, 10, 20, 8, 30, tzinfo=UTC))
    conns = {"dash": c.dash, "bt": c.bt, "alerts": c.alerts, "ops": c.ops}
    monkeypatch.setattr(health, "build_health", lambda now, **kw: [health._actuals_sla_check(now, conns, {PCE: KEY_INACTIVE})])
    send = MagicMock(return_value=True)
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is True
    send.assert_called_once()
    assert f"Actuals within 15 min: 1 overdue: {PCE} 10:30 SAST, 90 min late (gate: key_inactive)" in send.call_args.args[0]


def test_sla_check_failure_is_amber_and_isolated(c, monkeypatch):
    _fresh_jobs(c)
    monkeypatch.setattr(health.coverage, "missing_numeric_rows", MagicMock(side_effect=RuntimeError("boom")))
    items = _build(c)
    assert items["actuals_sla"].status == "amber"
    assert items["actuals_sla"].detail.startswith("check failed")
    assert items["shock_poll"].status == "ok"


# ---------------------------------------------------------------------------
# FIX Task 7: switched-off titles amber (R3), research heartbeat, late check, alert channel
# ---------------------------------------------------------------------------
GDP_PRICE = "Advance GDP Price Index q/q"       # official title; its gate is "unverified" (switched off on purpose)
UNVERIFIED = health.coverage.GateResult("unverified", 0, 0, "none")


def test_sla_switched_off_title_is_amber(c):
    _heartbeat(c)
    _numeric_event(c, GDP_PRICE, NOW - dt.timedelta(minutes=40))
    item = _sla(c, {GDP_PRICE: UNVERIFIED})
    assert item.status == "amber"
    assert health.SLA_SWITCHED_OFF_REASON == "not covered (switched off)"
    assert "not covered (switched off)" in item.detail


def test_sla_enabled_title_stays_red(c):
    _heartbeat(c)
    _numeric_event(c, PCE, NOW - dt.timedelta(minutes=40))
    item = _sla(c, {PCE: VERIFIED})
    assert item.status == "red" and "(awaiting publication)" in item.detail


def test_sla_mixed_switched_off_and_enabled_is_red(c):
    _heartbeat(c)
    _numeric_event(c, GDP_PRICE, NOW - dt.timedelta(minutes=40))
    _numeric_event(c, PCE, NOW - dt.timedelta(minutes=30))
    item = _sla(c, {GDP_PRICE: UNVERIFIED, PCE: VERIFIED})
    assert item.status == "red"
    assert "not covered (switched off)" in item.detail and "awaiting publication" in item.detail


def test_sla_gate_not_run_stays_red(c):
    _heartbeat(c)
    _numeric_event(c, GDP_PRICE, NOW - dt.timedelta(minutes=40))
    item = _sla(c, {})
    assert item.status == "red" and "(gate: not run)" in item.detail


def test_sla_key_inactive_gate_stays_red(c):
    _heartbeat(c)
    _numeric_event(c, PCE, NOW - dt.timedelta(minutes=40))
    item = _sla(c, {PCE: KEY_INACTIVE})
    assert item.status == "red" and "(gate: key_inactive)" in item.detail


def _research_heartbeat(c, age: dt.timedelta) -> None:
    ops_state.record_job_run(c.ops, "tier1_research", NOW - age, 0)


def test_research_amber_after_30h_silence(c):
    _research_heartbeat(c, dt.timedelta(hours=31))
    item = _build(c)["tier1_research"]
    assert item.status == "amber"
    assert "no research run for 31 h" in item.detail


def test_research_ok_at_29h(c):
    _research_heartbeat(c, dt.timedelta(hours=29))
    assert _build(c)["tier1_research"].status == "ok"


def test_research_amber_with_no_heartbeat_at_all(c):
    item = _build(c)["tier1_research"]
    assert item.status == "amber" and "no research run" in item.detail


def test_research_heartbeat_keeps_quiet_week_green(c):
    # no call rows at all, but plan ran 2 hours ago: a quiet week, not a dead task
    _research_heartbeat(c, dt.timedelta(hours=2))
    item = _build(c)["tier1_research"]
    assert item.status == "ok" and item.last_success_utc == NOW - dt.timedelta(hours=2)


def test_research_amber_late_check_missing_inside_24h(c):
    _research_heartbeat(c, dt.timedelta(hours=2))
    release = NOW + dt.timedelta(hours=10)
    _event(c, "ISM Services PMI", release.isoformat())
    _tier1_call(c, "ISM Services PMI", release.isoformat(), (NOW - dt.timedelta(days=3)).isoformat())
    item = _build(c)["tier1_research"]
    assert item.status == "amber"
    assert f"late check missing: ISM Services PMI {health._sast(release)}" in item.detail


def test_research_late_check_missing_shown_after_release(c):
    _research_heartbeat(c, dt.timedelta(hours=2))
    release = NOW - dt.timedelta(hours=5)
    _event(c, "ISM Services PMI", release.isoformat())
    _tier1_call(c, "ISM Services PMI", release.isoformat(), (NOW - dt.timedelta(days=9)).isoformat())
    item = _build(c)["tier1_research"]
    assert item.status == "amber" and "late check missing: ISM Services PMI" in item.detail


def test_research_call_inside_window_needs_no_late_check(c):
    _research_heartbeat(c, dt.timedelta(hours=2))
    release = NOW + dt.timedelta(hours=10)
    _event(c, "ISM Services PMI", release.isoformat())
    _tier1_call(c, "ISM Services PMI", release.isoformat(), (NOW - dt.timedelta(hours=1)).isoformat())
    assert _build(c)["tier1_research"].status == "ok"


def test_research_late_check_answered_by_a_check(c):
    _research_heartbeat(c, dt.timedelta(hours=2))
    release = NOW + dt.timedelta(hours=10)
    _event(c, "ISM Services PMI", release.isoformat())
    _tier1_call(c, "ISM Services PMI", release.isoformat(), (NOW - dt.timedelta(days=3)).isoformat())
    bs.record_tier1_late_check(c.bt, "ISM Services PMI", "XAUUSD", release, "v", "Likely", "bullish", "src",
                               "release_within_24h", checked_at_utc=NOW - dt.timedelta(hours=1))
    assert _build(c)["tier1_research"].status == "ok"


def _research_alert(c, kind: str, age: dt.timedelta, message: str = "m") -> None:
    ops_state.record_research_alert(c.ops, kind, "ISM Services PMI", message, NOW - age, True)


def test_alerts_item_ok_when_none(c):
    item = _build(c)["tier1_alerts"]
    assert item.status == "ok" and item.label == "Tier 1 research alerts"


def test_alerts_item_amber_for_reliability(c):
    _research_alert(c, "reliability", dt.timedelta(hours=2), "BLS page down, used Reuters")
    item = _build(c)["tier1_alerts"]
    assert item.status == "amber"
    assert "RELIABILITY ALERT" in item.detail and "BLS page down, used Reuters" in item.detail


@pytest.mark.parametrize("kind", ["security", "blocked"])
def test_alerts_item_red_for_security_and_blocked(c, kind):
    _research_alert(c, kind, dt.timedelta(hours=2))
    _research_alert(c, "reliability", dt.timedelta(hours=1), "other")
    assert _build(c)["tier1_alerts"].status == "red"


def test_alerts_item_clears_after_72h(c):
    _research_alert(c, "security", dt.timedelta(hours=73))
    assert _build(c)["tier1_alerts"].status == "ok"
    _research_alert(c, "security", dt.timedelta(hours=71), "newer")
    assert _build(c)["tier1_alerts"].status == "red"


def test_red_alert_lands_in_daily_notice(c):
    _fresh_jobs(c)
    _research_alert(c, "blocked", dt.timedelta(hours=1), "login wall on bls.gov")
    send = MagicMock(return_value=True)
    assert health.maybe_send_health_notice(NOW, send=send, connections=_conn_tuple(c)) is True
    text = send.call_args.args[0]
    assert "Tier 1 research alerts" in text and "RUN BLOCKED" in text and "login wall on bls.gov" in text


def test_long_red_alert_keeps_daily_notice_under_telegram_limit(c):
    _fresh_jobs(c)
    _research_alert(c, "security", dt.timedelta(hours=1), "x" * 5000)
    item = _build(c)["tier1_alerts"]
    assert len(item.detail) < 600 and item.detail.count("x") <= health._RESEARCH_ALERT_DETAIL_MAX
    assert len(health.health_notice_text([item], NOW)) < 4096


def test_three_long_alerts_keep_daily_notice_under_telegram_limit(c):
    _fresh_jobs(c)
    for i, kind in enumerate(("security", "blocked", "reliability")):
        _research_alert(c, kind, dt.timedelta(hours=i + 1), "y" * 1400)
    item = _build(c)["tier1_alerts"]
    assert len(health.health_notice_text([item], NOW)) < 4096
    stored = [a.message for a in ops_state.active_research_alerts(c.ops, NOW - dt.timedelta(hours=72))]
    assert all(len(m) == 1400 for m in stored)  # the DB keeps the full text


# ---------------------------------------------------------------------------
# 2026-12-15: nowcast_live is event-driven (weekly expectation, due amber before a formula release) and the
# research line notices a run that planned but never finished.
# ---------------------------------------------------------------------------
def _live_snapshot(c, title: str, release: dt.datetime, as_of: dt.datetime) -> None:
    bs.record_nowcast_snapshot(c.bt, title, release, 0.3, as_of, "cleveland", "live")


def _unconfirmed_macro(c, title: str, event_date: str) -> None:
    c.dash.execute(
        "INSERT INTO macro_calendar (event_title, event_date, estimated_time_utc, time_source, confirmed, "
        "confirmed_event_time_utc, source, recorded_at_utc, updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
        (title, event_date, None, "unconfirmed", 0, None, "fred", NOW.isoformat(), NOW.isoformat()))
    c.dash.commit()


def test_nowcast_live_ok_with_weekly_expectation(c):
    # A quiet week: last snapshot 5 days old, nothing missed, next CPI 10 days out -> ok, and the detail says why.
    past = NOW - dt.timedelta(days=4)
    _event(c, "CPI m/m", past.isoformat())
    _live_snapshot(c, "CPI m/m", past, NOW - dt.timedelta(days=5))
    _event(c, "Core CPI m/m", (NOW + dt.timedelta(days=10)).isoformat())
    item = _build(c)["nowcast_live"]
    assert item.status == "ok"
    assert item.expected_every_seconds == 604800
    assert item.detail == "event-driven: next formula release Core CPI m/m 2026-10-30 12:00 SAST"


def test_nowcast_live_next_release_falls_back_to_unconfirmed_macro_calendar(c):
    _unconfirmed_macro(c, "Core PCE Price Index m/m", "2026-10-30")
    item = _build(c)["nowcast_live"]
    assert item.status == "ok"
    assert "next formula release Core PCE Price Index m/m 2026-10-30" in item.detail
    assert "(unconfirmed date)" in item.detail


def test_nowcast_live_ok_detail_when_no_formula_release_is_known(c):
    item = _build(c)["nowcast_live"]
    assert item.status == "ok"
    assert item.detail == "event-driven: no upcoming formula release on the calendar"


def test_nowcast_live_amber_when_formula_release_due_within_24h_without_snapshot(c):
    _event(c, "CPI m/m", (NOW + dt.timedelta(hours=20)).isoformat())
    item = _build(c)["nowcast_live"]
    assert item.status == "amber"
    assert "due within 24h without a live snapshot: CPI m/m" in item.detail
    assert "next formula release" not in item.detail


def test_nowcast_live_amber_not_cleared_by_a_tier1_call(c):
    # The due check for this line reads tier1_nowcast_snapshots, not tier1_predictions.
    when = (NOW + dt.timedelta(hours=20)).isoformat()
    _event(c, "CPI m/m", when)
    _tier1_call(c, "CPI m/m", when, (NOW - dt.timedelta(hours=1)).isoformat(), source=TIER1_FORMULA_SOURCE)
    assert _build(c)["nowcast_live"].status == "amber"


def test_nowcast_live_ok_when_due_release_has_snapshot(c):
    release = NOW + dt.timedelta(hours=20)
    _event(c, "CPI m/m", release.isoformat())
    _live_snapshot(c, "CPI m/m", release, NOW - dt.timedelta(hours=2))
    item = _build(c)["nowcast_live"]
    assert item.status == "ok"
    assert "next formula release CPI m/m" in item.detail


def test_nowcast_live_red_on_missed_release_unchanged(c):
    _event(c, "CPI m/m", (NOW - dt.timedelta(days=2)).isoformat())
    item = _build(c)["nowcast_live"]
    assert item.status == "red"
    assert item.detail.startswith("missed: CPI m/m")


def test_nowcast_live_ignores_non_formula_titles(c):
    _event(c, "PPI m/m", (NOW + dt.timedelta(hours=20)).isoformat())
    assert _build(c)["nowcast_live"].status == "ok"


def test_missed_release_item_default_due_sql_unchanged_for_research(c):
    # A live snapshot never counts as a research call; the research line keeps its own wording and 1-day label.
    release = NOW + dt.timedelta(hours=20)
    _event(c, "FOMC Statement", release.isoformat())
    _live_snapshot(c, "FOMC Statement", release, NOW - dt.timedelta(hours=1))
    item = _build(c)["tier1_research"]
    assert item.status == "amber"
    assert "due within 24h without a call: FOMC Statement" in item.detail
    assert item.expected_every_seconds == 86400


def test_nowcast_live_failed_check_reports_weekly_expectation(c):
    c.dash.close()
    item = _build(c)["nowcast_live"]
    assert item.detail.startswith("check failed") and item.expected_every_seconds == 604800


def _done_heartbeat(c, age: dt.timedelta) -> None:
    ops_state.record_job_run(c.ops, "tier1_research_done", NOW - age, 0)


def test_tier1_research_amber_when_planned_but_not_done(c):
    _research_heartbeat(c, dt.timedelta(hours=3))
    _done_heartbeat(c, dt.timedelta(hours=27))
    item = _build(c)["tier1_research"]
    assert item.status == "amber"
    assert "last run planned at 2026-10-20 09:00 SAST but never finished" in item.detail


def test_tier1_research_ok_when_the_run_finished(c):
    _research_heartbeat(c, dt.timedelta(hours=3))
    _done_heartbeat(c, dt.timedelta(hours=2, minutes=20))
    assert _build(c)["tier1_research"].status == "ok"


def test_tier1_research_ok_while_a_run_is_still_in_progress(c):
    _research_heartbeat(c, dt.timedelta(hours=1))           # planned 1 h ago: may still be researching
    _done_heartbeat(c, dt.timedelta(hours=25))
    assert _build(c)["tier1_research"].status == "ok"


def test_tier1_research_ok_when_done_lags_plan_by_under_2h(c):
    _research_heartbeat(c, dt.timedelta(hours=3))
    _done_heartbeat(c, dt.timedelta(hours=4, minutes=30))   # plan only 1.5 h newer: not a dead run
    assert _build(c)["tier1_research"].status == "ok"


def test_tier1_research_no_done_heartbeat_yet_is_not_amber(c):
    # Deploy day: plan has stamped for weeks, `done` has never run. Absence is unknown, never a failure.
    _research_heartbeat(c, dt.timedelta(hours=3))
    item = _build(c)["tier1_research"]
    assert item.status == "ok"
    assert "never finished" not in item.detail
