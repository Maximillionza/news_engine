# ops/health.py
"""
One health check for every scheduled job, RSS feed, shock classifier and
Tier 1 capture (B4 O6). build_health() grades each against its expected
interval (ok / amber / red); it is served at GET /api/health, drawn as the
dashboard strip, and turned into at most ONE Telegram notice per UTC day by
maybe_send_health_notice() (called from the shock poll and the outcome job,
so each covers the other's death; the ops_state ledger keeps it to one).

Rules worth knowing:
- Heartbeats (ops_state.job_runs), not data timestamps, are the primary
  signal: several jobs may legitimately write nothing. Data timestamps are
  a fallback where they exist (the later of the two counts).
- A job never seen since tracking started is amber, and turns red only once
  tracking itself is older than its red threshold -- so a monthly job is not
  red on deploy day, but a task that never fires is still caught.
- Instants are compared with julianday() in SQL, never as raw strings:
  naive and offset ISO stamps both occur in these DBs.
- FIX: a numeric title whose gate is suspect / unverified / unavailable is switched
  off on purpose, so it is amber "not covered (switched off)", never red; an
  enabled title keeps the red 15-minute rule. The research task's heartbeat
  (tier1_research.py plan) goes amber after 30 h of silence, and a judgment
  release inside 24 h with no late check is amber. tier1_alerts shows the
  research task's own RELIABILITY / SECURITY / RUN BLOCKED alerts for 72 h
  (amber for reliability, red for the other two).
- Every check is wrapped: one failing check is amber "check failed: ..." and
  never takes the whole build (or the job that asked for it) down.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

from alerting import notify_telegram
from alerting import store as alerting_store
from alerting.source_backoff import in_backoff, is_drop_candidate
from config.settings import CLASSIFIER_PROVIDER_ORDER, CLAUDE_COOLDOWN_MINUTES, LOCAL_TZ, OLLAMA_COOLDOWN_MINUTES
from data_layer.official_actuals import coverage
from data_layer.official_actuals.coverage import GateResult
from data_layer.official_actuals.registry import OFFICIAL_SPECS
from data_layer.rss_sources import FREE_PREVIEW_FEEDS
from data_layer.tier1_calendar import unconfirmed_releases
from data_layer.tier1_events import (
    TIER1_FORMULA, TIER1_FORMULA_SOURCE, TIER1_JUDGMENT, TIER1_MARKET_IMPLIED_SOURCE, TIER1_ODDS_SOURCE, late_check_reason,
    tier1_titles,
)
from ops import state as ops_state
from ops.state import SourceStatus
from scoring import backtest_store
from webapp import store as webapp_store

UTC = dt.timezone.utc

# scripts/refresh_macro_calendar.py's _LAST_MACRO_REFRESH_FILE (pinned equal by a
# test). Not imported, so the 2-minute poll never loads the refresh script.
MACRO_MARKER_PATH: Path = Path(__file__).parent.parent / "data_layer" / ".last_macro_calendar_refresh_at"
# scripts/refresh_macro_calendar.py's _LAST_MACRO_FAILURE_FILE (pinned equal by a test too).
MACRO_FAILURE_MARKER_PATH: Path = Path(__file__).parent.parent / "data_layer" / ".last_macro_calendar_refresh_failure"
MISSED_RELEASE_LOOKBACK = dt.timedelta(days=7)
TIER1_DUE_WINDOW = dt.timedelta(hours=24)
# Same as alerting/poll_once.py's _METHOD_BY_PROVIDER (pinned equal by a test).
PROVIDER_METHOD = {"claude": "llm", "ollama": "llm_ollama"}
_COOLDOWN_MINUTES = {"claude": CLAUDE_COOLDOWN_MINUTES, "ollama": OLLAMA_COOLDOWN_MINUTES}
CLASSIFIER_WINDOW = dt.timedelta(hours=24)
# scripts/confirm_backtest_outcomes.py's FINAL_NO_REACTION_AFTER (pinned equal by a
# test): a row still awaiting after this is a fetch failure, not a quiet market.
AWAITING_STUCK_AFTER = dt.timedelta(days=3)
_DETAIL_LIST_MAX = 3
# Two stamps of the same instant written in different ISO forms can differ in the
# last julianday bits; half a second is far below any real release spacing.
_SAME_INSTANT_DAYS = 0.5 / 86400

_STATUS_RANK = {"ok": 0, "amber": 1, "red": 2}


@dataclass(frozen=True)
class HealthItem:
    key: str
    label: str
    status: str  # "ok" | "amber" | "red"
    last_success_utc: Optional[dt.datetime]
    age_seconds: Optional[float]
    expected_every_seconds: int
    detail: str


@dataclass(frozen=True)
class _JobSpec:
    key: str
    label: str
    expected: dt.timedelta
    amber_after: dt.timedelta
    red_after: dt.timedelta
    # (connection name, SQL returning newest data timestamp first) used as a fallback
    data_sql: tuple[tuple[str, str], ...] = ()


_H = dt.timedelta(hours=1)
_D = dt.timedelta(days=1)
_M = dt.timedelta(minutes=1)

_JOBS: dict[str, _JobSpec] = {spec.key: spec for spec in (
    _JobSpec("shock_poll", "Shock poll", 2 * _M, 10 * _M, 30 * _M),
    _JobSpec("outcome_confirm", "Outcome confirm", 15 * _M, 45 * _M, 2 * _H),
    _JobSpec("reaction_incremental", "Market reaction (hourly)", _H, 3 * _H, 6 * _H),
    _JobSpec("reaction_baselines", "Market reaction baselines (monthly)", 31 * _D, 32 * _D, 35 * _D, (
        ("bt", "SELECT computed_at_utc FROM reaction_baselines ORDER BY julianday(computed_at_utc) DESC LIMIT 1"),
    )),
    _JobSpec("tier1_capture_daily", "Tier 1 formula capture (daily)", 24 * _H, 26 * _H, 50 * _H),
    _JobSpec("tier1_capture_weekly", "Tier 1 formula capture (weekly)", 7 * _D, 8 * _D, 9 * _D),
    _JobSpec("shock_reality_check", "Shock reality check (weekly)", 7 * _D, 8 * _D, 9 * _D),
    _JobSpec("article_accumulator", "Article accumulator", 12 * _H, 13 * _H, 25 * _H, (
        ("bt", "SELECT checked_at_utc FROM check_log ORDER BY julianday(checked_at_utc) DESC LIMIT 1"),
        ("bt", "SELECT scored_at_utc FROM predictions WHERE source = 'live' "
               "ORDER BY julianday(scored_at_utc) DESC LIMIT 1"),
    )),
    _JobSpec("calendar_refresh", "Forex Factory calendar", 12 * _H, 13 * _H, 25 * _H, (
        ("dash", "SELECT fetched_at_utc FROM calendar_snapshot ORDER BY julianday(fetched_at_utc) DESC LIMIT 1"),
    )),
)}
# ACT: a numeric USD release with no actual this long after its release time is an SLA miss.
ACTUALS_SLA_AFTER = dt.timedelta(minutes=15)
ACTUALS_SLA_LOOKBACK = dt.timedelta(hours=24)
POLLER_STALE_AFTER = dt.timedelta(minutes=10)
# Gaps that can never be fixed for free (private publishers) are listed but do not trigger the daily notice.
# Set to "red" to make them page like any other miss.
SLA_PROPRIETARY_STATUS = "amber"
# FIX (R3): gate statuses that mean the title is deliberately not polled. key_inactive and "gate: not run" are
# not deliberate switch-offs, so they stay red.
SLA_SWITCHED_OFF_REASON = "not covered (switched off)"
_SWITCHED_OFF_GATE_STATUSES = frozenset({"suspect", "unverified", "unavailable"})
# FIX: the research task runs daily; `plan` stamps a heartbeat each run, so 30 h of silence is a dead task.
TIER1_RESEARCH_SILENT_AFTER = dt.timedelta(hours=30)
# 2026-12-15: `plan` stamps at the start of a run, `done` at its end. A plan this much newer than the last done, and
# itself this old, is a run that planned and then died or hung on a prompt. Runs take under an hour.
TIER1_RESEARCH_UNFINISHED_AFTER = dt.timedelta(hours=2)
# 2026-12-15: live snapshots are event-driven (only when a CPI/PCE release is inside the capture window), so a
# quiet fortnight writes none. The label says weekly; age alone never grades this line (the capture tasks'
# own heartbeats do), only a release due within 24 h without a snapshot (amber) or one missed (red).
NOWCAST_LIVE_EXPECTED = dt.timedelta(days=7)
# How far ahead the ok detail looks for the next formula release.
NOWCAST_NEXT_RELEASE_HORIZON = dt.timedelta(days=62)
# FIX: a judgment release inside this window of now with no late check is flagged (also for 24 h after it).
LATE_CHECK_HEALTH_WINDOW = dt.timedelta(hours=24)
# FIX: how long a research alert stays on the health panel.
RESEARCH_ALERT_TTL = dt.timedelta(hours=72)
_RESEARCH_ALERT_LABELS = {"reliability": "RELIABILITY ALERT", "security": "SECURITY ALERT", "blocked": "RUN BLOCKED"}
_RESEARCH_ALERT_RED_KINDS = frozenset({"security", "blocked"})
# FIX: the stored alert text is uncut; the panel and the Telegram health notice show at most this many characters of it.
_RESEARCH_ALERT_DETAIL_MAX = 300
_TIER1_ALERTS_LABEL = "Tier 1 research alerts"
_ACTUALS_SLA_LABEL = "Actuals within 15 min"
_MACRO = _JobSpec("macro_calendar", "Macro calendar (FRED)", 29 * _D, 30 * _D, 31 * _D)
_TIER1_RESEARCH_LABEL = "Tier 1 research (judgment calls)"
_NOWCAST_LIVE_LABEL = "Tier 1 live nowcast (formula)"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _parse_utc(value: Optional[str]) -> Optional[dt.datetime]:
    """ISO string -> aware UTC datetime; a naive value is read as UTC; None/empty -> None."""
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _as_utc(when: Optional[dt.datetime]) -> Optional[dt.datetime]:
    if when is None:
        return None
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _sast(when: dt.datetime) -> str:
    return when.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M SAST")


def _newest(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> Optional[dt.datetime]:
    row = conn.execute(sql, params).fetchone()
    return _parse_utc(row[0]) if row is not None else None


def _grade(age: dt.timedelta, amber_after: dt.timedelta, red_after: dt.timedelta) -> str:
    if age <= amber_after:
        return "ok"
    return "amber" if age <= red_after else "red"


def _worst(*statuses: str) -> str:
    return max(statuses, key=lambda s: _STATUS_RANK[s])


def _list_detail(prefix: str, entries: list[str]) -> str:
    """'prefix: a, b, c and N more' -- the first three entries, then a count."""
    shown = ", ".join(entries[:_DETAIL_LIST_MAX])
    rest = len(entries) - _DETAIL_LIST_MAX
    return f"{prefix}: {shown}" + (f" and {rest} more" if rest > 0 else "")


def _aged_item(
    spec: _JobSpec, now: dt.datetime, last_success: Optional[dt.datetime], tracking_since: dt.datetime,
    run: Optional[ops_state.JobRun] = None,
) -> HealthItem:
    """Grades by age of the last success; never seen -> amber until tracking is older than red_after."""
    expected = int(spec.expected.total_seconds())
    if last_success is None:
        status = "red" if now - tracking_since > spec.red_after else "amber"
        detail = f"no successful run since tracking started {_sast(tracking_since)}"
        if run is not None:
            detail += f"; last run {_sast(run.last_run_utc)} exited {run.last_exit_code}"
        return HealthItem(spec.key, spec.label, status, None, None, expected, detail)
    age = now - last_success
    status = _grade(age, spec.amber_after, spec.red_after)
    parts = []
    if status != "ok":
        parts.append(f"last success {_sast(last_success)}")
    if run is not None and run.last_exit_code != 0:
        parts.append(f"last run {_sast(run.last_run_utc)} exited {run.last_exit_code}")
    return HealthItem(spec.key, spec.label, status, last_success, age.total_seconds(), expected, "; ".join(parts))


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def _job_check(spec: _JobSpec, now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    ops_conn = conns["ops"]
    run = ops_state.get_job_runs(ops_conn).get(spec.key)
    candidates = [_as_utc(run.last_success_utc)] if run is not None and run.last_success_utc else []
    for conn_name, sql in spec.data_sql:
        stamp = _newest(conns[conn_name], sql)
        if stamp is not None:
            candidates.append(stamp)
    last = max(candidates) if candidates else None
    return _aged_item(spec, now, last, _as_utc(ops_state.get_tracking_since(ops_conn)), run)


def _shock_reality_check_check(now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    """The weekly job's heartbeat item; B10 (2026-10-28) appends the last lean-grading summary to the detail only."""
    item = _job_check(_JOBS["shock_reality_check"], now, conns)
    last = alerting_store.latest_grading_run(conns["alerts"])
    if last is None:
        return item
    detail = "; ".join(d for d in (item.detail, f"last grading {_sast(last['run_at_utc'])}: {last['summary_line']}") if d)
    return HealthItem(item.key, item.label, item.status, item.last_success_utc,
                      item.age_seconds, item.expected_every_seconds, detail)


def _outcome_confirm_check(now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    item = _job_check(_JOBS["outcome_confirm"], now, conns)
    awaiting = backtest_store.get_predictions_awaiting_outcome(conns["bt"], now)
    stuck = [p for p in awaiting if now - _parse_utc(p.event_time_utc) > AWAITING_STUCK_AFTER]
    if not stuck:
        return item
    detail = "; ".join(d for d in (item.detail, f"{len(stuck)} awaiting more than 3 days (no price data)") if d)
    return HealthItem(item.key, item.label, _worst(item.status, "amber"), item.last_success_utc,
                      item.age_seconds, item.expected_every_seconds, detail)


def _occurrences(
    dash: sqlite3.Connection, titles: list[str], start: dt.datetime, end: dt.datetime, *, include_start: bool,
) -> list[tuple[str, str]]:
    """USD event_history (title, raw event_time_utc) with start <(=) event_time <= end, oldest first."""
    if not titles:
        return []
    marks = ",".join("?" for _ in titles)
    lower = ">=" if include_start else ">"
    return [(r[0], r[1]) for r in dash.execute(
        f"SELECT event_title, event_time_utc FROM event_history WHERE country = 'USD' "
        f"AND event_title IN ({marks}) AND julianday(event_time_utc) {lower} julianday(?) "
        f"AND julianday(event_time_utc) <= julianday(?) ORDER BY julianday(event_time_utc)",
        (*titles, start.isoformat(), end.isoformat()),
    ).fetchall()]


def _has_row(bt: sqlite3.Connection, sql: str, title: str, event_time: str, *, before_release: bool) -> bool:
    """A row for this title and release instant; with before_release, only one made at or before it."""
    params: tuple = (title, event_time, _SAME_INSTANT_DAYS)
    return bt.execute(sql, params + ((event_time,) if before_release else ())).fetchone() is not None


# Display-only odds rows are not calls (webapp/tier1_odds.py): a release that has only odds still has no call.
# The source is a fixed constant of this codebase, so it is safe to place in the SQL text.
_NOT_ODDS = f"AND source != '{TIER1_ODDS_SOURCE}' "
# A call/snapshot for this title and release instant, made at or before the release.
_PRE_RELEASE_CALL_SQL = (
    f"SELECT 1 FROM tier1_predictions WHERE event_title = ? {_NOT_ODDS}"
    "AND abs(julianday(event_time_utc) - julianday(?)) < ? AND julianday(logged_at_utc) <= julianday(?) LIMIT 1"
)
_PRE_RELEASE_LIVE_SNAPSHOT_SQL = (
    "SELECT 1 FROM tier1_nowcast_snapshots WHERE kind = 'live' AND event_title = ? "
    "AND abs(julianday(event_time_utc) - julianday(?)) < ? AND julianday(as_of_utc) <= julianday(?) LIMIT 1"
)
# Any call yet for an upcoming release.
_ANY_CALL_SQL = (
    f"SELECT 1 FROM tier1_predictions WHERE event_title = ? {_NOT_ODDS}"
    "AND abs(julianday(event_time_utc) - julianday(?)) < ? LIMIT 1"
)
# Any live snapshot yet for an upcoming release (2026-12-15: the nowcast_live due check).
_ANY_LIVE_SNAPSHOT_SQL = (
    "SELECT 1 FROM tier1_nowcast_snapshots WHERE kind = 'live' AND event_title = ? "
    "AND abs(julianday(event_time_utc) - julianday(?)) < ? LIMIT 1"
)


def _missed_release_item(
    key: str, label: str, now: dt.datetime, dash: sqlite3.Connection, bt: sqlite3.Connection,
    titles: list[str], present_sql: str, last_success: Optional[dt.datetime], *, check_due: bool,
    due_sql: str = _ANY_CALL_SQL, due_label: str = "due within 24h without a call", expected: dt.timedelta = _D,
) -> HealthItem:
    """
    Red when a covered USD release in the last 7 days had no pre-release
    row; amber (check_due) when one due within 24h has no due_sql row yet.
    last_success is informational: these captures are graded by misses.
    """
    missed = [
        f"{title} {_sast(_parse_utc(when))}"
        for title, when in _occurrences(dash, titles, now - MISSED_RELEASE_LOOKBACK, now, include_start=True)
        if not _has_row(bt, present_sql, title, when, before_release=True)
    ]
    due = []
    if check_due:
        due = [
            f"{title} {_sast(_parse_utc(when))}"
            for title, when in _occurrences(dash, titles, now, now + TIER1_DUE_WINDOW, include_start=False)
            if not _has_row(bt, due_sql, title, when, before_release=False)
        ]
    parts = []
    if missed:
        parts.append(_list_detail("missed", missed))
    if due:
        parts.append(_list_detail(due_label, due))
    status = "red" if missed else "amber" if due else "ok"
    age = (now - last_success).total_seconds() if last_success is not None else None
    return HealthItem(key, label, status, last_success, age, int(expected.total_seconds()), "; ".join(parts))


def _late_check_missing(bt: sqlite3.Connection, title: str, release: dt.datetime, now: dt.datetime) -> bool:
    """
    True when some instrument has a pre-release call of record for this occurrence but no late check where
    tier1_events.late_check_reason says one is due ("release_within_24h"). `now` is clamped to just before the
    release, so the question stays "was the 24 h check made" after the release as well.
    """
    instruments = [r[0] for r in bt.execute(
        f"SELECT DISTINCT instrument FROM tier1_predictions WHERE event_title = ? {_NOT_ODDS}"
        "AND abs(julianday(event_time_utc) - julianday(?)) < ? AND julianday(logged_at_utc) <= julianday(?)",
        (title, release.isoformat(), _SAME_INSTANT_DAYS, release.isoformat())).fetchall()]
    asof = min(now, release - dt.timedelta(seconds=1))
    for instrument in instruments:
        newest = _newest(
            bt, f"SELECT logged_at_utc FROM tier1_predictions WHERE event_title = ? AND instrument = ? {_NOT_ODDS}"
                "AND abs(julianday(event_time_utc) - julianday(?)) < ? AND julianday(logged_at_utc) <= julianday(?) "
                "ORDER BY julianday(logged_at_utc) DESC LIMIT 1",
            (title, instrument, release.isoformat(), _SAME_INSTANT_DAYS, release.isoformat()))
        checks = bt.execute(
            "SELECT checked_at_utc, reason FROM tier1_late_checks WHERE event_title = ? AND instrument = ? "
            "AND abs(julianday(event_time_utc) - julianday(?)) < ?",
            (title, instrument, release.isoformat(), _SAME_INSTANT_DAYS)).fetchall()
        for check in checks:                       # a fresh check resets staleness, as in the research CLI
            newest = max(newest, _parse_utc(check[0]))
        has_window_check = any(check[1] == "release_within_24h" for check in checks)
        if late_check_reason(newest, release, asof, has_window_check) == "release_within_24h":
            return True
    return False


def _unfinished_research_run(
    plan: Optional[ops_state.JobRun], done: Optional[ops_state.JobRun], now: dt.datetime,
) -> Optional[dt.datetime]:
    """
    2026-12-15: the plan stamp of a run that never reached `tier1_research.py done`, else None. No done stamp at
    all is unknown, not a failure: before the SKILL.md gains the `done` step (and on deploy day) only plan stamps,
    so comparing against nothing would be amber on every run.
    """
    if plan is None or plan.last_success_utc is None or done is None or done.last_success_utc is None:
        return None
    planned, finished = _as_utc(plan.last_success_utc), _as_utc(done.last_success_utc)
    gap = TIER1_RESEARCH_UNFINISHED_AFTER
    return planned if planned - finished > gap and now - planned > gap else None


def _tier1_research_check(now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    bt = conns["bt"]
    # Only the LLM research task's rows: capture-task rows (Cleveland formula, Kalshi calls and odds) would make
    # this line look alive while the research task is dead (B12).
    stamps = [
        _newest(bt, "SELECT logged_at_utc FROM tier1_predictions WHERE source NOT IN (?, ?, ?) "
                    "ORDER BY julianday(logged_at_utc) DESC LIMIT 1",
                (TIER1_FORMULA_SOURCE, TIER1_MARKET_IMPLIED_SOURCE, TIER1_ODDS_SOURCE)),
        _newest(bt, "SELECT checked_at_utc FROM tier1_late_checks ORDER BY julianday(checked_at_utc) DESC LIMIT 1"),
    ]
    # FIX: `tier1_research.py plan` stamps a heartbeat on every run, so a quiet week (nothing to log) is not a dead task.
    jobs = ops_state.get_job_runs(conns["ops"])
    run = jobs.get("tier1_research")
    if run is not None and run.last_success_utc is not None:
        stamps.append(_as_utc(run.last_success_utc))
    last = max((s for s in stamps if s is not None), default=None)
    titles = tier1_titles(TIER1_JUDGMENT)
    item = _missed_release_item("tier1_research", _TIER1_RESEARCH_LABEL, now, conns["dash"], bt,
                                titles, _PRE_RELEASE_CALL_SQL, last, check_due=True)
    notes: list[str] = []
    if last is None:
        notes.append("no research run recorded yet")
    elif now - last > TIER1_RESEARCH_SILENT_AFTER:
        notes.append(f"no research run for {int((now - last).total_seconds() // 3600)} h")
    missing = [
        f"{title} {_sast(_parse_utc(when))}"
        for title, when in _occurrences(conns["dash"], titles, now - LATE_CHECK_HEALTH_WINDOW,
                                        now + LATE_CHECK_HEALTH_WINDOW, include_start=False)
        if _late_check_missing(bt, title, _parse_utc(when), now)
    ]
    if missing:
        notes.append(_list_detail("late check missing", missing))
    unfinished = _unfinished_research_run(run, jobs.get("tier1_research_done"), now)
    if unfinished is not None:
        notes.append(f"last run planned at {_sast(unfinished)} but never finished")
    if not notes:
        return item
    detail = "; ".join(part for part in (item.detail, *notes) if part)
    return HealthItem(item.key, item.label, _worst(item.status, "amber"), item.last_success_utc, item.age_seconds,
                      item.expected_every_seconds, detail)


def _clip(text: str, limit: int) -> str:
    """One line of at most `limit` characters, ending in an ellipsis when cut."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _tier1_alerts_check(now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    """FIX: the research task's own alerts from the last 72 h; reliability is amber, security and blocked are red."""
    alerts = ops_state.active_research_alerts(conns["ops"], now - RESEARCH_ALERT_TTL)
    expected = int(RESEARCH_ALERT_TTL.total_seconds())
    if not alerts:
        return HealthItem("tier1_alerts", _TIER1_ALERTS_LABEL, "ok", None, None, expected, "")
    status = "red" if any(a.kind in _RESEARCH_ALERT_RED_KINDS for a in alerts) else "amber"
    entries = [f"{_RESEARCH_ALERT_LABELS.get(a.kind, a.kind)} {_clip(a.event, 80)} ({_sast(a.created_at_utc)}): "
               f"{_clip(a.message, _RESEARCH_ALERT_DETAIL_MAX)}"
               for a in reversed(alerts)]                     # newest first
    newest = alerts[-1].created_at_utc
    return HealthItem("tier1_alerts", _TIER1_ALERTS_LABEL, status, None, (now - newest).total_seconds(), expected,
                      _list_detail(f"{len(alerts)} alert(s) in 72 h", entries))


def _next_formula_release(dash: sqlite3.Connection, titles: list[str], now: dt.datetime) -> Optional[str]:
    """'<title> <SAST>' of the next formula release: event_history first, else an unconfirmed macro_calendar date
    (the capture's own fallback, scripts/capture_nowcast_from_cleveland._due_releases)."""
    end = now + NOWCAST_NEXT_RELEASE_HORIZON
    candidates = [(_parse_utc(when), title, "") for title, when in
                  _occurrences(dash, titles, now, end, include_start=False)]
    candidates += [(item.release_utc, item.title, " (unconfirmed date)")
                   for item in unconfirmed_releases(dash, titles, now, end)]
    if not candidates:
        return None
    when, title, suffix = min(candidates)
    return f"{title} {_sast(when)}{suffix}"


def _nowcast_live_check(now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    """2026-12-15: event-driven -- amber from T-24h when a formula release has no live snapshot, red on a miss; an
    ok line names the next formula release so a days-old snapshot reads as intended."""
    bt, dash = conns["bt"], conns["dash"]
    titles = tier1_titles(TIER1_FORMULA)
    last = _newest(bt, "SELECT recorded_at_utc FROM tier1_nowcast_snapshots WHERE kind = 'live' "
                       "ORDER BY julianday(recorded_at_utc) DESC LIMIT 1")
    item = _missed_release_item("nowcast_live", _NOWCAST_LIVE_LABEL, now, dash, bt, titles,
                                _PRE_RELEASE_LIVE_SNAPSHOT_SQL, last, check_due=True,
                                due_sql=_ANY_LIVE_SNAPSHOT_SQL, due_label="due within 24h without a live snapshot",
                                expected=NOWCAST_LIVE_EXPECTED)
    if item.status != "ok":
        return item
    upcoming = _next_formula_release(dash, titles, now)
    detail = (f"event-driven: next formula release {upcoming}" if upcoming is not None
              else "event-driven: no upcoming formula release on the calendar")
    return HealthItem(item.key, item.label, item.status, item.last_success_utc, item.age_seconds,
                      item.expected_every_seconds, detail)


def _read_marker(path: Path) -> Optional[dt.datetime]:
    try:
        return _parse_utc(path.read_text().strip())
    except (OSError, ValueError):
        return None  # missing or unreadable marker: fall back to the rows' own stamps


def _macro_calendar_check(
    now: dt.datetime, conns: dict[str, sqlite3.Connection], marker: Path, failure_marker: Path,
) -> HealthItem:
    dash = conns["dash"]
    last = _read_marker(marker)
    if last is None:
        last = _newest(dash, "SELECT recorded_at_utc FROM macro_calendar ORDER BY julianday(recorded_at_utc) DESC LIMIT 1")
    max_date = dash.execute("SELECT MAX(event_date) FROM macro_calendar").fetchone()[0]
    item = _aged_item(_MACRO, now, last, _as_utc(ops_state.get_tracking_since(conns["ops"])))
    # A FRED-maintenance failure newer than the last good refresh adds detail text only; it never moves the status.
    failed_at = _read_marker(failure_marker)
    failure_note = (f"last refresh attempt failed: FRED under maintenance ({_sast(failed_at)})"
                    if failed_at is not None and (last is None or failed_at > last) else "")
    # event_date is a plain YYYY-MM-DD date, so a string compare is a date compare.
    if max_date is not None and max_date < now.astimezone(UTC).date().isoformat():
        detail = f"no macro_calendar rows after {max_date}"
        if last is not None:
            detail += f"; last refresh {_sast(last)}"
        detail = "; ".join(part for part in (detail, failure_note) if part)
        return HealthItem(item.key, item.label, "red", item.last_success_utc, item.age_seconds,
                          item.expected_every_seconds, detail)
    if failure_note:
        detail = "; ".join(part for part in (item.detail, failure_note) if part)
        return HealthItem(item.key, item.label, item.status, item.last_success_utc, item.age_seconds,
                          item.expected_every_seconds, detail)
    return item


def _classifier_check(provider: str, now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    alerts = conns["alerts"]
    label = f"Shock classifier: {provider}"
    expected = int(CLASSIFIER_WINDOW.total_seconds())
    last_success = _newest(
        alerts, "SELECT detected_at_utc FROM shock_alerts WHERE classification_method = ? "
                "ORDER BY julianday(detected_at_utc) DESC LIMIT 1", (PROVIDER_METHOD[provider],))
    until = _as_utc(alerting_store.get_provider_cooldown_until(alerts, provider))
    # The cooldown is set at the failure, for that provider's cooldown length.
    last_failure = until - dt.timedelta(minutes=_COOLDOWN_MINUTES[provider]) if until is not None else None
    failed_recently = last_failure is not None and now - last_failure <= CLASSIFIER_WINDOW
    succeeded_recently = last_success is not None and now - last_success <= CLASSIFIER_WINDOW
    age = (now - last_success).total_seconds() if last_success is not None else None
    if failed_recently and not succeeded_recently:
        status = "red"
        detail = (f"failing; last success {_sast(last_success) if last_success else 'never'}; "
                  f"cooling down until {_sast(until)}")
    elif failed_recently:
        status, detail = "amber", "intermittent failures in the last 24h"
    else:
        status, detail = "ok", ""
    return HealthItem(f"classifier:{provider}", label, status, last_success, age, expected, detail)


def _feed_check(name: str, now: dt.datetime, conns: dict[str, sqlite3.Connection]) -> HealthItem:
    key, label, expected = f"feed:{name}", f"Feed: {name}", 120
    health = alerting_store.get_source_health(conns["alerts"], name)
    if health is None:
        return HealthItem(key, label, "amber", None, None, expected, "no poll recorded yet")
    last = _as_utc(health.last_success_utc)
    age = (now - last).total_seconds() if last is not None else None
    n = health.consecutive_failures
    if is_drop_candidate(health, now):
        status = "red"
        detail = f"failing since {_sast(health.failing_since_utc)} (14+ days): candidate to drop (owner decision)"
    elif in_backoff(health, now):
        status, detail = "amber", f"in backoff until {_sast(health.backoff_until_utc)} after {n} consecutive failures"
    elif n > 0:
        status, detail = "amber", f"{n} consecutive failure(s)"
    else:
        status, detail = "ok", ""
    return HealthItem(key, label, status, last, age, expected, detail)


def overdue_reason(
    title: str, release_utc: dt.datetime, now: dt.datetime, gate: Mapping[str, GateResult],
    sources: Mapping[str, SourceStatus], poller_last_tick: Optional[dt.datetime],
) -> str:
    """Why an overdue release has no actual yet; the first matching reason wins."""
    kind = coverage.coverage_for(title)
    if kind == "not_mapped":
        return "not mapped"
    if kind == "proprietary":
        return "proprietary"
    result = gate.get(title)
    if result is None:
        return "gate: not run"
    if result.status in _SWITCHED_OFF_GATE_STATUSES:
        return SLA_SWITCHED_OFF_REASON
    if result.status != "verified":
        return f"gate: {result.status}"
    status = sources.get(OFFICIAL_SPECS[title].source)
    last_error = status.last_error_utc if status is not None else None
    last_ok = status.last_ok_utc if status is not None else None
    # An error counts only while no later good call has cleared it.
    failing = last_error is not None and (last_ok is None or last_error > last_ok)
    if failing and status.last_error == "KeyInactiveError":
        return "key inactive"
    if poller_last_tick is None or now - poller_last_tick > POLLER_STALE_AFTER:
        return "poller not running"
    if failing and last_error > release_utc:
        return "source down"
    return "awaiting publication"


def _actuals_sla_check(
    now: dt.datetime, conns: dict[str, sqlite3.Connection], gate: Optional[Mapping[str, GateResult]] = None,
) -> HealthItem:
    """ACT: lists numeric USD releases of the last 24 h still without an actual 15 minutes after release."""
    ops = conns["ops"]
    rows = coverage.missing_numeric_rows(conns["dash"], now - ACTUALS_SLA_LOOKBACK, now - ACTUALS_SLA_AFTER)
    run = ops_state.get_job_runs(ops).get("actuals_poller")
    last_tick = _as_utc(run.last_success_utc) if run is not None else None
    age = (now - last_tick).total_seconds() if last_tick is not None else None
    expected = int(ACTUALS_SLA_AFTER.total_seconds())
    if not rows:
        return HealthItem("actuals_sla", _ACTUALS_SLA_LABEL, "ok", last_tick, age, expected, "")
    gate = gate if gate is not None else coverage.load_gate_results()
    sources = ops_state.get_source_status(ops)
    entries: list[str] = []
    reasons: list[str] = []
    for row in rows:
        release = _parse_utc(row["event_time_utc"])
        reason = overdue_reason(row["event_title"], release, now, gate, sources, last_tick)
        reasons.append(reason)
        late = int((now - release).total_seconds() // 60)
        sast = release.astimezone(LOCAL_TZ).strftime("%H:%M")
        entries.append(f"{row['event_title']} {sast} SAST, {late} min late ({reason})")
    status = ("red" if any(r not in ("proprietary", SLA_SWITCHED_OFF_REASON) for r in reasons)
              else SLA_PROPRIETARY_STATUS)
    return HealthItem("actuals_sla", _ACTUALS_SLA_LABEL, status, last_tick, age, expected,
                      _list_detail(f"{len(entries)} overdue", entries))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def build_health(
    now: dt.datetime, *, dash_conn: sqlite3.Connection, bt_conn: sqlite3.Connection,
    alerts_conn: sqlite3.Connection, ops_conn: sqlite3.Connection, macro_marker_path: Optional[Path] = None,
    macro_failure_marker_path: Optional[Path] = None,
) -> list[HealthItem]:
    """Every item in a fixed order; a check that raises becomes an amber 'check failed' item."""
    now = _as_utc(now)
    # Resolved here (not as a default argument) so tests can patch MACRO_MARKER_PATH.
    marker = macro_marker_path if macro_marker_path is not None else MACRO_MARKER_PATH
    failure_marker = (macro_failure_marker_path if macro_failure_marker_path is not None
                      else MACRO_FAILURE_MARKER_PATH)
    conns = {"dash": dash_conn, "bt": bt_conn, "alerts": alerts_conn, "ops": ops_conn}

    def job(key: str) -> tuple[str, str, int, Callable[[], HealthItem]]:
        spec = _JOBS[key]
        return key, spec.label, int(spec.expected.total_seconds()), lambda: _job_check(spec, now, conns)

    day = int(_D.total_seconds())
    checks: list[tuple[str, str, int, Callable[[], HealthItem]]] = [
        job("shock_poll"),
        ("outcome_confirm", _JOBS["outcome_confirm"].label, int(_JOBS["outcome_confirm"].expected.total_seconds()),
         lambda: _outcome_confirm_check(now, conns)),
        job("reaction_incremental"),
        job("reaction_baselines"),
        job("tier1_capture_daily"),
        job("tier1_capture_weekly"),
        ("tier1_research", _TIER1_RESEARCH_LABEL, day, lambda: _tier1_research_check(now, conns)),
        ("tier1_alerts", _TIER1_ALERTS_LABEL, int(RESEARCH_ALERT_TTL.total_seconds()),
         lambda: _tier1_alerts_check(now, conns)),
        ("nowcast_live", _NOWCAST_LIVE_LABEL, int(NOWCAST_LIVE_EXPECTED.total_seconds()),
         lambda: _nowcast_live_check(now, conns)),
        ("shock_reality_check", _JOBS["shock_reality_check"].label,
         int(_JOBS["shock_reality_check"].expected.total_seconds()), lambda: _shock_reality_check_check(now, conns)),
        job("article_accumulator"),
        job("calendar_refresh"),
        ("actuals_sla", _ACTUALS_SLA_LABEL, int(ACTUALS_SLA_AFTER.total_seconds()),
         lambda: _actuals_sla_check(now, conns)),
        (_MACRO.key, _MACRO.label, int(_MACRO.expected.total_seconds()),
         lambda: _macro_calendar_check(now, conns, marker, failure_marker)),
    ]
    for provider in CLASSIFIER_PROVIDER_ORDER:
        checks.append((f"classifier:{provider}", f"Shock classifier: {provider}", day,
                       lambda p=provider: _classifier_check(p, now, conns)))
    for name in FREE_PREVIEW_FEEDS:
        checks.append((f"feed:{name}", f"Feed: {name}", 120, lambda n=name: _feed_check(n, now, conns)))

    items = []
    for key, label, expected, check in checks:
        try:
            items.append(check())
        except Exception as exc:  # fail-open: one broken check never hides the others
            items.append(HealthItem(key, label, "amber", None, None, expected, f"check failed: {exc}"))
    return items


def overall_status(items: list[HealthItem]) -> str:
    return _worst("ok", *(item.status for item in items))


def health_item_dict(item: HealthItem) -> dict:
    """Explicit serializer for /api/health: exactly these seven keys."""
    return {
        "key": item.key,
        "label": item.label,
        "status": item.status,
        "last_success_utc": item.last_success_utc.isoformat() if item.last_success_utc is not None else None,
        "age_seconds": int(round(item.age_seconds)) if item.age_seconds is not None else None,
        "expected_every_seconds": item.expected_every_seconds,
        "detail": item.detail,
    }


def _close_all(conns) -> None:
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass


def open_data_connections() -> tuple[sqlite3.Connection, sqlite3.Connection, sqlite3.Connection]:
    """(dashboard, backtest, alerts) connections; the opened ones are closed if a later open fails."""
    opened: list[sqlite3.Connection] = []
    try:
        for opener in (webapp_store.get_connection, backtest_store.get_connection, alerting_store.get_connection):
            opened.append(opener())
    except Exception:
        _close_all(opened)
        raise
    return opened[0], opened[1], opened[2]


def open_health_connections() -> tuple[sqlite3.Connection, sqlite3.Connection, sqlite3.Connection, sqlite3.Connection]:
    """(dashboard, backtest, alerts, ops) connections; the opened ones are closed if a later open fails."""
    data = open_data_connections()
    try:
        return (*data, ops_state.get_connection())
    except Exception:
        _close_all(data)
        raise


def health_notice_text(red_items: list[HealthItem], now: dt.datetime) -> str:
    lines = [f"🩺 News engine health ({_sast(now)}): {len(red_items)} item(s) need attention"]
    for item in red_items:
        detail = item.detail or (f"last success {_sast(item.last_success_utc)}" if item.last_success_utc else "no success")
        lines.append(f"- {item.label}: {detail}")
    lines.append("Full list on the dashboard. Sent at most once per UTC day.")
    return "\n".join(lines)


def maybe_send_health_notice(
    now: Optional[dt.datetime] = None, *, send: Optional[Callable[[str], bool]] = None,
    connections: Optional[tuple] = None,
) -> bool:
    """
    At most one Telegram notice per UTC day listing the RED items (B2's
    once-per-day pattern). The ops ledger is checked first, so the other
    700-odd polls of the day cost one small DB open and one query (the
    dashboard, backtest and alerts DBs are opened only while the day is
    still open). The day is claimed (atomic INSERT OR IGNORE) before the
    send, so the shock poll and the outcome job cannot both send; a failed
    send deletes the claim, so the next trigger retries. Never raises: it
    runs at the end of the shock poll and the outcome job, and must never
    fail them. Closes connections it opened (those passed in stay open).
    """
    opened: list[sqlite3.Connection] = []
    try:
        now = _as_utc(now) if now is not None else dt.datetime.now(UTC)
        utc_day = now.date()
        if connections is None:
            ops = ops_state.get_connection()
            opened.append(ops)
            if ops_state.health_notice_sent(ops, utc_day):
                return False
            data = open_data_connections()
            opened.extend(data)
            dash, bt, alerts = data
        else:
            dash, bt, alerts, ops = connections
            if ops_state.health_notice_sent(ops, utc_day):
                return False
        items = build_health(now, dash_conn=dash, bt_conn=bt, alerts_conn=alerts, ops_conn=ops)
        red = [item for item in items if item.status == "red"]
        if not red:
            return False
        if not ops_state.claim_health_notice(ops, utc_day, now, ", ".join(item.key for item in red)[:300]):
            return False  # the other trigger claimed the day first
        sender = send if send is not None else notify_telegram.send_notice
        try:
            sent = sender(health_notice_text(red, now))
        except Exception:
            ops_state.release_health_notice(ops, utc_day)
            raise
        if not sent:
            ops_state.release_health_notice(ops, utc_day)
            return False
        return True
    except Exception as exc:  # fail-open: the notice must never break the job that triggered it
        print(f"[ops.health] WARNING: health notice skipped: {exc}")
        return False
    finally:
        _close_all(opened)
