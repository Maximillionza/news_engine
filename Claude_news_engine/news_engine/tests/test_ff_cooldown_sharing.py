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
"""
from __future__ import annotations

import datetime as dt
import heapq
import types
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


class _FakeResponse:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> list[dict]:
        return [{
            "title": "PPI m/m", "country": "USD", "impact": "High",
            "date": RELEASE.isoformat(), "forecast": "0.3%", "previous": "0.2%", "actual": "",
        }]


def _simulate(tmp_path, webapp_first_wake: dt.datetime, acc_first_wake: dt.datetime | None = None,
              last_fetch: dt.datetime | None = None) -> list[dt.datetime]:
    """
    Both loops to T+45min, by default from T-2h; returns the instants the accumulator scored the event.
    `last_fetch` is an FF download made before the loops start (a restart inside the cooldown).
    """
    if last_fetch is not None:
        (tmp_path / ".last_ff_fetch_at").write_text(last_fetch.isoformat())
    clock = _Clock(webapp_first_wake)
    fake_dt = _fake_dt_module(clock)
    scored_at: list[dt.datetime] = []

    def _record_score(conn, event, all_events, instruments, sources, now=None, **kwargs):
        scored_at.append(now)
        return {}

    from scoring.backtest_store import get_connection as real_acc_conn
    from webapp.store import get_connection as real_web_conn
    acc_db = tmp_path / "acc.db"
    web_db = tmp_path / "web.db"

    with patch.object(calendar_feed, "dt", fake_dt), \
         patch.object(scheduler, "dt", fake_dt), \
         patch.object(acc, "dt", fake_dt), \
         patch.object(calendar_feed, "_LAST_FETCH_TIMESTAMP_FILE", tmp_path / ".last_ff_fetch_at"), \
         patch.object(calendar_feed.requests, "get", return_value=_FakeResponse()), \
         patch.object(acc, "get_connection", lambda *a, **k: real_acc_conn(acc_db)), \
         patch.object(acc, "score_and_record_event", side_effect=_record_score), \
         patch.object(acc, "build_all_preview_sources", return_value=[]), \
         patch.object(acc, "get_macro_backdrop_read", return_value=None), \
         patch.object(acc, "get_cot_positioning_read", return_value=None), \
         patch.object(acc, "count_recent_checks", return_value=0), \
         patch.object(acc, "touch_heartbeat"), \
         patch.object(scheduler, "get_connection", lambda *a, **k: real_web_conn(web_db)), \
         patch.object(scheduler, "save_calendar_snapshot_if_changed"), \
         patch.object(scheduler, "upsert_event_history"), \
         patch.object(scheduler, "confirm_macro_calendar_event"), \
         patch.object(scheduler, "get_actual_from_fred", return_value=None), \
         patch.object(scheduler, "with_surprise_sigma", side_effect=lambda conn, e: e), \
         patch.object(scheduler, "maybe_refresh_macro_calendar"), \
         patch.object(scheduler, "touch_heartbeat"):
        # Both loops start 2 h out and follow their own real tiers from there
        # (accumulator: 15-min day-of tier, then a wake at the final window's start).
        queue = [(acc_first_wake or RELEASE - dt.timedelta(hours=2, minutes=-3), 0, "acc"), (webapp_first_wake, 1, "web")]
        previous_events = None
        while queue:
            wake, tiebreak, who = heapq.heappop(queue)
            if wake > SIM_END:
                break
            clock.now = wake
            if who == "acc":
                interval = acc.run_accumulator_iteration(["XAUUSD"])
                run_seconds = ACC_RUN_SECONDS
            else:
                interval, previous_events = scheduler.run_scheduler_iteration(lambda: [], previous_events)
                run_seconds = WEB_RUN_SECONDS
            heapq.heappush(queue, (wake + dt.timedelta(seconds=run_seconds + interval), tiebreak, who))
    return scored_at


# Webapp hourly phases across a whole hour before the final window, every 2 minutes.
_PHASES_MINUTES = list(range(0, 60, 2))


def test_cooldown_retry_pad_outlasts_the_accumulator_final_cadence():
    print("=== the webapp's cooldown retry waits longer than the accumulator's 5-minute final tier ===")
    assert scheduler.COOLDOWN_RETRY_PAD_SECONDS > acc.FINAL_INTERVAL_SECONDS + ACC_RUN_SECONDS
    print("PASS\n")


@pytest.mark.parametrize("phase_minutes", _PHASES_MINUTES)
def test_webapp_cooldown_retry_never_starves_the_accumulator(tmp_path, phase_minutes):
    print(f"=== shared FF cooldown, webapp phase {phase_minutes} min: accumulator keeps its final-hour cadence ===")
    first_web_wake = RELEASE - dt.timedelta(hours=2) + dt.timedelta(minutes=phase_minutes, seconds=17)
    scored_at = _simulate(tmp_path, first_web_wake)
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
    2026-12-15: both processes restarted 428 s after the last FF download, with no cached calendar. The flat 15-minute
    retry then collided with the webapp's own download, so nothing was scored for 37 minutes.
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
        # The failed attempt started the cooldown, so the next try is a refusal and waits just for that.
        refused = acc.run_accumulator_iteration(["XAUUSD"])
        assert calendar_feed.MIN_FETCH_INTERVAL_SECONDS - 5 <= refused <= calendar_feed.MIN_FETCH_INTERVAL_SECONDS + 5
    heartbeat.assert_not_called()
