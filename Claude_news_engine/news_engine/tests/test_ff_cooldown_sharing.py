"""
2026-12-15 (PPI day review): the article accumulator and the webapp scheduler
share ONE FF fetch cooldown (data_layer/calendar_feed.py, 600 s, file-backed).
These tests run both real loop iterations against that real cooldown on a fake
clock, with only the network and the scoring work mocked, and check that the
webapp's cooldown retry never starves the accumulator before a release.

The failure they guard against: with a 5 s retry pad the webapp re-fetched the
moment the cooldown ended, so the accumulator (waking every ~5 min) almost never
got a fetch in, its 30-minute calendar cache expired, and it scored nothing in
the last 30 minutes before the print for about a quarter of webapp phases.

Later the same day: every download is also saved to one shared file, so the
process the cooldown refuses works from the other one's download. The second half
of this file covers that copy: the file itself, each process reading it, and
release-day simulations with both.
"""
from __future__ import annotations

import datetime as dt
import heapq
import json
import os
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import patch

import pytest

import data_layer.calendar_feed as calendar_feed
import scoring.backtest_accumulator as acc
import webapp.scheduler as scheduler

RELEASE = dt.datetime(2026, 12, 15, 13, 30, tzinfo=dt.timezone.utc)  # PPI, 08:30 ET
ACC_RUN_SECONDS = 12      # one accumulator cycle's own run time (scoring + article fetch)
WEB_RUN_SECONDS = 1       # one webapp cycle's own run time
SIM_END = RELEASE + dt.timedelta(minutes=45)


class _Clock:
    def __init__(self, start: dt.datetime) -> None:
        self.now = start


def _fake_dt_module(clock: _Clock) -> types.SimpleNamespace:
    """A stand-in for the `dt` module whose datetime.now() reads the fake clock."""
    class _FakeDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D401 - mirrors datetime.now
            return clock.now if tz is not None else clock.now.replace(tzinfo=None)

    return types.SimpleNamespace(
        datetime=_FakeDatetime, timezone=dt.timezone, timedelta=dt.timedelta, date=dt.date,
    )


def _payload(forecast: str = "0.3%", release: dt.datetime = RELEASE) -> list[dict]:
    """A one-event FF download, in the feed's own raw shape."""
    return [{
        "title": "PPI m/m", "country": "USD", "impact": "High",
        "date": release.isoformat(), "forecast": forecast, "previous": "0.2%", "actual": "",
    }]


class _FakeResponse:
    def __init__(self, payload: object = None) -> None:
        self._payload = _payload() if payload is None else payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._payload


@dataclass
class _Sim:
    """What both loops did."""
    scored_at: list[dt.datetime] = field(default_factory=list)
    scored_forecasts: list[tuple[dt.datetime, str]] = field(default_factory=list)
    downloads: list[dt.datetime] = field(default_factory=list)  # every request sent to FF, failed ones included
    wakes: dict[str, list[dt.datetime]] = field(default_factory=lambda: {"acc": [], "web": []})
    worked: dict[str, list[dt.datetime]] = field(default_factory=lambda: {"acc": [], "web": []})
    calendar_ages: dict[str, list[float]] = field(default_factory=lambda: {"acc": [], "web": []})
    dashboard_forecasts: list[tuple[dt.datetime, str]] = field(default_factory=list)


def _simulate(tmp_path, webapp_first_wake: dt.datetime, acc_first_wake: dt.datetime | None = None,
              last_fetch: dt.datetime | None = None) -> list[dt.datetime]:
    """The instants the accumulator scored the event; see _simulate_both()."""
    return _simulate_both(tmp_path, webapp_first_wake, acc_first_wake, last_fetch).scored_at


def _simulate_both(tmp_path, webapp_first_wake: dt.datetime, acc_first_wake: dt.datetime | None = None,
                   last_fetch: dt.datetime | None = None, last_copy: bool = False, share: bool = True,
                   forecast_at: Callable[[dt.datetime], str] = lambda now: "0.3%",
                   down_at: Callable[[dt.datetime], bool] = lambda now: False) -> _Sim:
    """
    Both loops to T+45min, by default from T-2h.
    `last_fetch` is an FF download made before the loops start (a restart inside the cooldown); `last_copy` says
    whether it left a shared copy. `share=False` breaks saving the copy. `forecast_at` is what FF publishes at a
    given instant, `down_at` when a request to it fails.
    """
    shared_file = tmp_path / ".last_ff_calendar.json"
    if last_fetch is not None:
        (tmp_path / ".last_ff_fetch_at").write_text(last_fetch.isoformat())
        if last_copy:
            shared_file.write_text(json.dumps({"fetched_at": last_fetch.isoformat(), "events": _payload(forecast_at(last_fetch))}))
    clock = _Clock(webapp_first_wake)
    fake_dt = _fake_dt_module(clock)
    sim = _Sim()

    def _record_score(conn, event, all_events, instruments, sources, now=None, **kwargs):
        sim.scored_at.append(now)
        sim.scored_forecasts.append((now, event.forecast))
        return {}

    def _download(*args, **kwargs) -> _FakeResponse:
        sim.downloads.append(clock.now)
        if down_at(clock.now):
            raise OSError("down")
        return _FakeResponse(_payload(forecast_at(clock.now)))

    def _record_snapshot(conn, events, fetched_at) -> bool:
        sim.calendar_ages["web"].append((clock.now - fetched_at).total_seconds())
        sim.dashboard_forecasts.append((clock.now, events[0].forecast))
        return True

    def _acc_heartbeat(job: str) -> None:
        sim.worked["acc"].append(clock.now)
        sim.calendar_ages["acc"].append((clock.now - acc._calendar_cache[0]).total_seconds())

    from scoring.backtest_store import get_connection as real_acc_conn
    from webapp.store import get_connection as real_web_conn
    acc_db = tmp_path / "acc.db"
    web_db = tmp_path / "web.db"

    with patch.object(calendar_feed, "dt", fake_dt), \
         patch.object(scheduler, "dt", fake_dt), \
         patch.object(acc, "dt", fake_dt), \
         patch.object(calendar_feed, "_LAST_FETCH_TIMESTAMP_FILE", tmp_path / ".last_ff_fetch_at"), \
         patch.object(calendar_feed, "_SHARED_CALENDAR_FILE", shared_file if share else tmp_path / "no-dir" / "x.json"), \
         patch.object(calendar_feed.requests, "get", side_effect=_download), \
         patch.object(acc, "get_connection", lambda *a, **k: real_acc_conn(acc_db)), \
         patch.object(acc, "score_and_record_event", side_effect=_record_score), \
         patch.multiple(acc, build_all_preview_sources=lambda: [], get_macro_backdrop_read=lambda: None,
                        get_cot_positioning_read=lambda: None, count_recent_checks=lambda *a, **k: 0), \
         patch.object(acc, "touch_heartbeat", side_effect=_acc_heartbeat), \
         patch.object(scheduler, "get_connection", lambda *a, **k: real_web_conn(web_db)), \
         patch.object(scheduler, "save_calendar_snapshot_if_changed", side_effect=_record_snapshot), \
         patch.object(scheduler, "upsert_event_history"), \
         patch.object(scheduler, "confirm_macro_calendar_event"), \
         patch.object(scheduler, "get_actual_from_fred", return_value=None), \
         patch.object(scheduler, "with_surprise_sigma", side_effect=lambda conn, e: e), \
         patch.object(scheduler, "maybe_refresh_macro_calendar"), \
         patch.object(scheduler, "touch_heartbeat", side_effect=lambda job: sim.worked["web"].append(clock.now)):
        # Both loops start 2 h out and follow their own real tiers from there
        # (accumulator: 15-min day-of tier, then a wake at the final window's start).
        queue = [(acc_first_wake or RELEASE - dt.timedelta(hours=2, minutes=-3), 0, "acc"), (webapp_first_wake, 1, "web")]
        heapq.heapify(queue)
        previous_events = None
        while queue:
            wake, tiebreak, who = heapq.heappop(queue)
            if wake > SIM_END:
                break
            clock.now = wake
            sim.wakes[who].append(wake)
            if who == "acc":
                interval = acc.run_accumulator_iteration(["XAUUSD"])
                run_seconds = ACC_RUN_SECONDS
            else:
                interval, previous_events = scheduler.run_scheduler_iteration(lambda: [], previous_events)
                run_seconds = WEB_RUN_SECONDS
            heapq.heappush(queue, (wake + dt.timedelta(seconds=run_seconds + interval), tiebreak, who))
    return sim


# Webapp hourly phases across a whole hour before the final window, every 2 minutes.
_PHASES_MINUTES = list(range(0, 60, 2))


def test_cooldown_retry_pad_outlasts_the_accumulator_final_cadence():
    print("=== the webapp's cooldown retry waits longer than the accumulator's 5-minute final tier ===")
    assert scheduler.COOLDOWN_RETRY_PAD_SECONDS > acc.FINAL_INTERVAL_SECONDS + ACC_RUN_SECONDS
    print("PASS\n")


@pytest.mark.parametrize("share", [True, False])
@pytest.mark.parametrize("phase_minutes", _PHASES_MINUTES)
def test_webapp_cooldown_retry_never_starves_the_accumulator(tmp_path, phase_minutes, share):
    """share=False: the copy cannot be written, so only the retry pad protects the accumulator."""
    print(f"=== shared FF cooldown, webapp phase {phase_minutes} min: accumulator keeps its final-hour cadence ===")
    first_web_wake = RELEASE - dt.timedelta(hours=2) + dt.timedelta(minutes=phase_minutes, seconds=17)
    scored_at = _simulate_both(tmp_path, first_web_wake, share=share).scored_at
    final_hour = [t for t in scored_at if RELEASE - dt.timedelta(hours=1) <= t < RELEASE]
    last_30 = [t for t in final_hour if t >= RELEASE - dt.timedelta(minutes=30)]
    # 5-minute tier from T-61 = ~11-12 wakes before T; allow slack for the run time.
    assert len(final_hour) >= 9, final_hour
    assert len(last_30) >= 4, last_30
    assert RELEASE - max(final_hour) <= dt.timedelta(minutes=6), max(final_hour)
    print("PASS\n")


@pytest.mark.parametrize("hours_before", [2.6, 0.75])
@pytest.mark.parametrize("web_lag_seconds", [-1, 0, 1])
@pytest.mark.parametrize("fetch_age_seconds", [1, 60, 300, 428, 590])
def test_restart_inside_the_cooldown_scores_as_soon_as_it_ends(
        tmp_path, fetch_age_seconds, web_lag_seconds, hours_before):
    """
    2026-12-15: both processes restarted 428 s after the last FF download, with no cached calendar (and here no shared
    copy either, e.g. the first start of the version that added it). The flat 15-minute retry then collided
    with the webapp's own download, so nothing was scored for 37 minutes.
    """
    restart = RELEASE - dt.timedelta(hours=hours_before)
    scored_at = _simulate(tmp_path, restart + dt.timedelta(seconds=web_lag_seconds), restart,
                          last_fetch=restart - dt.timedelta(seconds=fetch_age_seconds))
    cooldown_left = calendar_feed.MIN_FETCH_INTERVAL_SECONDS - fetch_age_seconds
    # In the final hour the 5-minute tier may wake it earlier, never later; the slack is the runs' own time.
    assert scored_at and (scored_at[0] - restart).total_seconds() <= cooldown_left + 5 + 2 * ACC_RUN_SECONDS, scored_at[:2]
    final_hour = [t for t in scored_at if RELEASE - dt.timedelta(hours=1) <= t < RELEASE]
    assert RELEASE - max(final_hour) <= dt.timedelta(minutes=6)


def test_a_real_fetch_failure_still_waits_the_flat_fallback(tmp_path):
    """Only a cooldown refusal retries early: an outage or a 429 must not be hammered."""
    with patch.object(calendar_feed, "_LAST_FETCH_TIMESTAMP_FILE", tmp_path / ".last_ff_fetch_at"), \
         patch.object(calendar_feed.requests, "get", side_effect=OSError("down")), \
         patch.object(acc, "get_connection"), patch.object(acc, "touch_heartbeat") as heartbeat:
        assert acc.run_accumulator_iteration(["XAUUSD"]) == acc.ACCUMULATOR_FALLBACK_INTERVAL_SECONDS
        # The failed attempt started the cooldown, so a try a minute later is a refusal and waits just for that.
        a_minute_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)
        (tmp_path / ".last_ff_fetch_at").write_text(a_minute_ago.isoformat())
        refused = acc.run_accumulator_iteration(["XAUUSD"])
        assert calendar_feed.MIN_FETCH_INTERVAL_SECONDS - 65 <= refused <= calendar_feed.MIN_FETCH_INTERVAL_SECONDS - 55
    heartbeat.assert_not_called()


# --- The shared copy: the file itself ---

NOW = RELEASE - dt.timedelta(minutes=40)
MAX_AGE = calendar_feed.CALENDAR_CACHE_MAX_AGE_SECONDS


def _write_copy(fetched_at: dt.datetime, forecast: str = "0.3%", release: dt.datetime = RELEASE) -> None:
    """A copy another process saved at `fetched_at` (conftest points the path at a temp folder)."""
    calendar_feed._SHARED_CALENDAR_FILE.write_text(
        json.dumps({"fetched_at": fetched_at.isoformat(), "events": _payload(forecast, release)}), encoding="utf-8")


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def test_the_suite_never_points_at_the_real_files():
    data_layer = Path(calendar_feed.__file__).parent
    assert calendar_feed._SHARED_CALENDAR_FILE.parent != data_layer
    assert calendar_feed._LAST_FETCH_TIMESTAMP_FILE.parent != data_layer


def test_the_shared_copy_is_git_ignored_like_the_cooldown_stamp():
    ignored = (Path(calendar_feed.__file__).parent.parent / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "data_layer/.last_ff_fetch_at" in ignored and "data_layer/.last_ff_calendar.json*" in ignored


def test_a_download_is_saved_and_reads_back_as_the_same_events():
    before = _utc_now()
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse(_payload("0.4%"))):
        live = calendar_feed.fetch_calendar()
    fetched_at, events = calendar_feed.load_shared_calendar(MAX_AGE)
    assert events == live and events[0].forecast == "0.4%" and events[0].raw == live[0].raw
    assert before <= fetched_at <= _utc_now()
    # The copy carries the same instant as the cooldown stamp, and no temp file is left behind.
    assert calendar_feed._LAST_FETCH_TIMESTAMP_FILE.read_text() == fetched_at.isoformat()
    assert sorted(p.name for p in calendar_feed._SHARED_CALENDAR_FILE.parent.iterdir()) == [
        ".last_ff_calendar.json", ".last_ff_fetch_at"]


@pytest.mark.parametrize("age_seconds, usable", [(0, True), (MAX_AGE, True), (MAX_AGE + 1, False), (-1, False)])
def test_only_a_copy_up_to_30_minutes_old_is_read(age_seconds, usable):
    _write_copy(NOW - dt.timedelta(seconds=age_seconds))
    assert (calendar_feed.load_shared_calendar(MAX_AGE, now=NOW) is not None) is usable


@pytest.mark.parametrize("content", [
    None, "", "{", "[]", "null", '"text"', "{}", '{"fetched_at": "2026-12-15T12:50:00+00:00"}',
    '{"fetched_at": "2026-12-15T12:50:00+00:00", "events": []}',
    '{"fetched_at": "2026-12-15T12:50:00+00:00", "events": {"date": "x"}}',
    '{"fetched_at": "2026-12-15T12:50:00+00:00", "events": ["x"]}',
    '{"fetched_at": "2026-12-15T12:50:00+00:00", "events": [{"title": "no date"}]}',
    '{"fetched_at": "2026-12-15T12:50:00", "events": [{"title": "PPI m/m", "date": "2026-12-15T13:30:00+00:00"}]}',
    '{"fetched_at": 5, "events": [{"title": "PPI m/m", "date": "2026-12-15T13:30:00+00:00"}]}',
])
def test_a_missing_or_corrupt_copy_reads_as_none(content):
    if content is not None:
        calendar_feed._SHARED_CALENDAR_FILE.write_text(content, encoding="utf-8")
    assert calendar_feed.load_shared_calendar(MAX_AGE, now=NOW) is None


def test_undecodable_bytes_read_as_none():
    calendar_feed._SHARED_CALENDAR_FILE.write_bytes(b"\xff\xfe\x00\x81")
    assert calendar_feed.load_shared_calendar(MAX_AGE, now=NOW) is None


@pytest.mark.parametrize("payload", [[], [{"title": "no date"}], {"error": "rate limited"}, {}])
def test_an_empty_or_invalid_download_never_replaces_the_copy(payload):
    _write_copy(_utc_now() - dt.timedelta(minutes=12), "0.4%")
    before = calendar_feed._SHARED_CALENDAR_FILE.read_text()
    # A 200 without a calendar is a failed download: returning [] put the caller to sleep for 12 hours.
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse(payload)), \
            pytest.raises((TypeError, ValueError)):
        calendar_feed.fetch_calendar()
    assert calendar_feed._SHARED_CALENDAR_FILE.read_text() == before


def test_an_empty_reply_falls_back_to_the_shared_copy_in_both_processes(tmp_path):
    _write_copy(_utc_now() - dt.timedelta(minutes=12), release=_utc_now() + dt.timedelta(hours=30))
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse([])):
        with patch.object(acc, "score_and_record_event"), patch.object(acc, "build_all_preview_sources", return_value=[]), \
                patch.object(acc, "get_macro_backdrop_read", return_value=None), \
                patch.object(acc, "get_cot_positioning_read", return_value=None):
            events = acc.run_accumulator_cycle(["XAUUSD"], db_path=tmp_path / "acc.db")
        assert [event.title for event in events] == ["PPI m/m"]
        calendar_feed._LAST_FETCH_TIMESTAMP_FILE.unlink()
        _, web_events, _ = _web_iteration(tmp_path, fetch=calendar_feed.fetch_calendar)
        assert [event.title for event in web_events] == ["PPI m/m"]


def test_a_failed_download_keeps_the_copy():
    _write_copy(_utc_now() - dt.timedelta(minutes=12), "0.4%")
    with patch.object(calendar_feed.requests, "get", side_effect=OSError("down")), pytest.raises(OSError):
        calendar_feed.fetch_calendar()
    assert calendar_feed.load_shared_calendar(MAX_AGE)[1][0].forecast == "0.4%"


def test_a_save_failure_warns_once_and_never_fails_the_fetch(capsys):
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse()), \
         patch.object(calendar_feed.time, "sleep"), \
         patch.object(calendar_feed.os, "replace", side_effect=PermissionError("in use")):
        assert len(calendar_feed.fetch_calendar()) == 1
    assert capsys.readouterr().out.count("WARNING") == 1
    assert [p.name for p in calendar_feed._SHARED_CALENDAR_FILE.parent.iterdir()] == [".last_ff_fetch_at"]


def test_a_brief_windows_sharing_error_is_retried(capsys):
    real_replace, failures = os.replace, [PermissionError("in use"), PermissionError("in use")]

    def _replace(src, dst) -> None:
        if failures:
            raise failures.pop()
        real_replace(src, dst)

    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse()), \
         patch.object(calendar_feed.time, "sleep"), patch.object(calendar_feed.os, "replace", side_effect=_replace):
        calendar_feed.fetch_calendar()
    assert calendar_feed.load_shared_calendar(MAX_AGE) is not None
    assert "WARNING" not in capsys.readouterr().out


# --- The shared copy: the accumulator ---

def _refused(*args, **kwargs):
    raise calendar_feed.FetchCooldownError("cooldown")


@pytest.mark.parametrize("failure", [calendar_feed.FetchCooldownError("cooldown"), OSError("down")])
def test_accumulator_cold_start_uses_the_shared_copy(tmp_path, failure):
    _write_copy(NOW - dt.timedelta(minutes=2), "0.4%")
    with patch.object(acc, "fetch_calendar", side_effect=failure), \
         patch.object(acc, "build_all_preview_sources", return_value=[]), \
         patch.object(acc, "get_macro_backdrop_read", return_value=None), \
         patch.object(acc, "get_cot_positioning_read", return_value=None), \
         patch.object(acc, "score_and_record_event") as score:
        events = acc.run_accumulator_cycle(["XAUUSD"], db_path=tmp_path / "acc.db", now=NOW)
    assert [e.forecast for e in events] == ["0.4%"]
    score.assert_called_once()


@pytest.mark.parametrize("memory_age, copy_age, expected", [
    (20, 5, "copy"), (5, 20, "memory"), (10, 10, "memory"), (31, 29, "copy"), (29, 31, "memory"), (31, 31, None)])
def test_accumulator_uses_the_newer_copy_within_30_minutes(tmp_path, memory_age, copy_age, expected):
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse(_payload("memory"))):
        memory = calendar_feed.fetch_calendar()
    _write_copy(NOW - dt.timedelta(minutes=copy_age), "copy")
    acc._calendar_cache = (NOW - dt.timedelta(minutes=memory_age), memory)
    with patch.object(acc, "fetch_calendar", side_effect=_refused), \
         patch.object(acc, "events_in_pre_window", return_value=[]):
        events = acc.run_accumulator_cycle(["XAUUSD"], db_path=tmp_path / "acc.db", now=NOW)
    assert (None if events is None else events[0].forecast) == expected


def test_accumulator_accepts_a_copy_saved_while_its_cycle_was_starting(tmp_path):
    """Both processes start together: the copy is stamped just after the cycle read its own clock."""
    real_conn = acc.get_connection

    def _slow_open(*args, **kwargs):
        _write_copy(_utc_now(), "0.4%")
        return real_conn(tmp_path / "acc.db")

    with patch.object(acc, "get_connection", _slow_open), patch.object(acc, "fetch_calendar", side_effect=_refused), \
         patch.object(acc, "events_in_pre_window", return_value=[]):
        assert acc.run_accumulator_cycle(["XAUUSD"]) is not None


# --- The shared copy: the webapp scheduler ---

def _web_iteration(tmp_path, fetch=_refused, previous_events=None) -> tuple[int, Optional[list], int]:
    """One real webapp loop pass on a temp DB: (interval, events carried to the next pass, heartbeats)."""
    from webapp.store import get_connection as real_conn
    with patch.object(scheduler, "fetch_calendar", side_effect=fetch), \
         patch.object(scheduler, "get_connection", lambda *a, **k: real_conn(tmp_path / "web.db")), \
         patch.object(scheduler, "get_actual_from_fred", return_value=None), \
         patch.object(scheduler, "start_backfill_thread"), \
         patch.object(scheduler, "maybe_refresh_macro_calendar"), \
         patch.object(scheduler, "touch_heartbeat") as heartbeat:
        interval, previous = scheduler.run_scheduler_iteration(lambda: ["XAUUSD"], previous_events)
    return interval, previous, heartbeat.call_count


def _dashboard_snapshot(tmp_path):
    from webapp.store import get_calendar_snapshot, get_connection
    conn = get_connection(tmp_path / "web.db")
    try:
        return get_calendar_snapshot(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("failure", [calendar_feed.FetchCooldownError("cooldown"), OSError("down")])
def test_webapp_runs_a_full_cycle_on_the_shared_copy(tmp_path, failure):
    """Also after a failed download: the other process may have a good one, and an hour's sleep would miss a release."""
    fetched_at = _utc_now() - dt.timedelta(minutes=2)
    _write_copy(fetched_at, "0.4%", release=_utc_now() + dt.timedelta(minutes=40))
    interval, events, heartbeats = _web_iteration(tmp_path, fetch=failure)
    assert interval == scheduler.FINAL_INTERVAL_SECONDS and events[0].forecast == "0.4%" and heartbeats == 1
    snapshot = _dashboard_snapshot(tmp_path)
    assert snapshot.events[0]["forecast"] == "0.4%"
    assert snapshot.fetched_at_utc == fetched_at.isoformat(), "stamped with the download, not with the read"


def test_webapp_heartbeat_stops_when_nobody_has_downloaded_for_30_minutes(tmp_path):
    _write_copy(_utc_now() - dt.timedelta(minutes=31))
    calendar_feed._LAST_FETCH_TIMESTAMP_FILE.write_text((_utc_now() - dt.timedelta(seconds=200)).isoformat())
    interval, events, heartbeats = _web_iteration(tmp_path)
    assert events is None and heartbeats == 0
    expected = calendar_feed.MIN_FETCH_INTERVAL_SECONDS - 200 + scheduler.COOLDOWN_RETRY_PAD_SECONDS
    assert expected - 5 <= interval <= expected, "no usable copy keeps the cooldown-end retry"


def test_webapp_never_goes_back_to_an_older_copy(tmp_path):
    """Its own later download could not be saved, so the copy on disk is the other process's earlier one."""
    soon = _utc_now() + dt.timedelta(minutes=40)
    _write_copy(_utc_now() - dt.timedelta(minutes=12), "old", release=soon)
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse(_payload("new", soon))), \
         patch.object(calendar_feed, "_save_shared_calendar"):
        _, events, _ = _web_iteration(tmp_path, fetch=calendar_feed.fetch_calendar)
    assert events[0].forecast == "new"
    _, after_refusal, heartbeats = _web_iteration(tmp_path, previous_events=events)
    assert after_refusal is events and heartbeats == 0
    # A restart forgets the in-memory time; the stored snapshot still says the dashboard has newer data.
    scheduler._last_processed_at = None
    _, after_restart, heartbeats = _web_iteration(tmp_path)
    assert after_restart is None and heartbeats == 0
    assert _dashboard_snapshot(tmp_path).events[0]["forecast"] == "new"


def test_an_unchanged_download_still_outdates_an_older_copy(tmp_path):
    """The stored snapshot keeps its old stamp when nothing changed, so the in-memory time has to hold here."""
    soon = _utc_now() + dt.timedelta(minutes=40)
    _write_copy(_utc_now() - dt.timedelta(minutes=20), "A", release=soon)
    _web_iteration(tmp_path)
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse(_payload("A", soon))), \
         patch.object(calendar_feed, "_save_shared_calendar"):
        _web_iteration(tmp_path, fetch=calendar_feed.fetch_calendar)
    _write_copy(_utc_now() - dt.timedelta(minutes=12), "B", release=soon)
    assert _web_iteration(tmp_path)[2] == 0
    assert _dashboard_snapshot(tmp_path).events[0]["forecast"] == "A"


def test_webapp_reads_back_its_own_download_after_a_restart(tmp_path):
    """Same age is fine: the snapshot stamp must never be later than the copy of that very download."""
    soon = _utc_now() + dt.timedelta(minutes=40)
    with patch.object(calendar_feed.requests, "get", return_value=_FakeResponse(_payload("0.4%", soon))):
        _web_iteration(tmp_path, fetch=calendar_feed.fetch_calendar)
    assert _web_iteration(tmp_path)[2] == 1
    scheduler._last_processed_at = None
    assert _web_iteration(tmp_path)[2] == 1
    assert _web_iteration(tmp_path)[2] == 1, "the same copy may be processed again"


def test_a_reschedule_seen_only_in_the_shared_copy_triggers_the_sense_check_once(tmp_path):
    moved_to = _utc_now() + dt.timedelta(minutes=12)
    _write_copy(_utc_now() - dt.timedelta(minutes=11), release=moved_to + dt.timedelta(minutes=15))
    _, events, _ = _web_iteration(tmp_path)
    _write_copy(_utc_now(), release=moved_to)
    interval, events, _ = _web_iteration(tmp_path, previous_events=events)
    assert interval == scheduler.SENSE_CHECK_INTERVAL_SECONDS
    interval, _, _ = _web_iteration(tmp_path, previous_events=events)
    assert interval == scheduler.FINAL_INTERVAL_SECONDS, "the same copy again is not a second reschedule"


def test_a_refusal_during_the_other_process_first_download_looks_again_shortly(tmp_path):
    """Both start together: the winner's copy is seconds away, so the loser must not sleep the whole cooldown."""
    attempt = _utc_now() - dt.timedelta(seconds=2)
    calendar_feed._LAST_FETCH_TIMESTAMP_FILE.write_text(attempt.isoformat())
    assert _web_iteration(tmp_path)[0] == calendar_feed.DOWNLOAD_IN_FLIGHT_SECONDS
    with patch.object(acc, "get_connection"):
        assert acc.run_accumulator_iteration(["XAUUSD"]) == calendar_feed.DOWNLOAD_IN_FLIGHT_SECONDS
    # Later than that the download has failed: back to the end of the cooldown.
    attempt = _utc_now() - dt.timedelta(seconds=calendar_feed.DOWNLOAD_IN_FLIGHT_SECONDS + 5)
    calendar_feed._LAST_FETCH_TIMESTAMP_FILE.write_text(attempt.isoformat())
    assert _web_iteration(tmp_path)[0] > 900


# --- Two-process simulations with the shared copy ---

def _assert_both_always_work_within_ffs_limits(sim: _Sim) -> None:
    gaps = [(b - a).total_seconds() for a, b in zip(sim.downloads, sim.downloads[1:])]
    assert min(gaps) >= calendar_feed.MIN_FETCH_INTERVAL_SECONDS, gaps
    for who in ("acc", "web"):
        assert sim.worked[who] == sim.wakes[who], f"{who} skipped a cycle"
        assert max(sim.calendar_ages[who]) <= MAX_AGE, (who, max(sim.calendar_ages[who]))


@pytest.mark.parametrize("phase_minutes", _PHASES_MINUTES)
def test_release_day_no_cycle_is_lost_and_ff_is_never_over_asked(tmp_path, phase_minutes):
    sim = _simulate_both(tmp_path, RELEASE - dt.timedelta(hours=2) + dt.timedelta(minutes=phase_minutes, seconds=17))
    _assert_both_always_work_within_ffs_limits(sim)
    # The dashboard also keeps a 5-minute cadence through the whole final hour.
    final_web = [t for t in sim.worked["web"] if RELEASE - dt.timedelta(minutes=58) <= t < RELEASE]
    assert len(final_web) >= 11 and RELEASE - final_web[-1] <= dt.timedelta(minutes=6)


@pytest.mark.parametrize("hours_before", [2.6, 0.75])
@pytest.mark.parametrize("web_lag_seconds", [-1, 0, 1])
@pytest.mark.parametrize("fetch_age_seconds", [1, 60, 300, 428, 590])
def test_restart_inside_the_cooldown_works_at_once_from_the_copy(
        tmp_path, fetch_age_seconds, web_lag_seconds, hours_before):
    restart = RELEASE - dt.timedelta(hours=hours_before)
    sim = _simulate_both(tmp_path, restart + dt.timedelta(seconds=web_lag_seconds), restart,
                         last_fetch=restart - dt.timedelta(seconds=fetch_age_seconds), last_copy=True)
    assert sim.scored_at[0] == restart
    assert sim.worked["web"][0] == restart + dt.timedelta(seconds=web_lag_seconds)
    assert sim.downloads[0] - (restart - dt.timedelta(seconds=fetch_age_seconds)) >= dt.timedelta(
        seconds=calendar_feed.MIN_FETCH_INTERVAL_SECONDS)
    _assert_both_always_work_within_ffs_limits(sim)


@pytest.mark.parametrize("phase_minutes", _PHASES_MINUTES)
def test_dashboard_shows_a_revised_forecast_soon_after_the_accumulator_downloads_it(tmp_path, phase_minutes):
    revised_at = RELEASE - dt.timedelta(minutes=45)
    sim = _simulate_both(tmp_path, RELEASE - dt.timedelta(hours=2) + dt.timedelta(minutes=phase_minutes, seconds=17),
                         forecast_at=lambda now: "0.5%" if now >= revised_at else "0.3%")
    downloaded = min(t for t in sim.downloads if t >= revised_at)
    dashboard = min(t for t, forecast in sim.dashboard_forecasts if forecast == "0.5%")
    scored = min(t for t, forecast in sim.scored_forecasts if forecast == "0.5%")
    assert dashboard - downloaded <= dt.timedelta(minutes=6)
    assert scored - downloaded <= dt.timedelta(minutes=6)
    # Neither ever falls back to the old forecast afterwards.
    assert all(f == "0.5%" for t, f in sim.dashboard_forecasts if t >= dashboard)
    assert all(f == "0.5%" for t, f in sim.scored_forecasts if t >= scored)


@pytest.mark.parametrize("phase_minutes", _PHASES_MINUTES)
def test_a_10_minute_ff_outage_in_the_final_hour_costs_no_cycle(tmp_path, phase_minutes):
    start, end = RELEASE - dt.timedelta(minutes=50), RELEASE - dt.timedelta(minutes=40)
    sim = _simulate_both(tmp_path, RELEASE - dt.timedelta(hours=2) + dt.timedelta(minutes=phase_minutes, seconds=17),
                         down_at=lambda now: start <= now < end)
    _assert_both_always_work_within_ffs_limits(sim)
