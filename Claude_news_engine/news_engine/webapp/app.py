"""
Flask API for the symbol impact dashboard — serves tracked symbols,
calendar events, and current/previous predictions to the frontend in
webapp/static/. Does not do any scoring itself; that's webapp/scheduler.py's
job, running in a background thread started at app startup.
"""
from __future__ import annotations

import sys
import os
import logging
import datetime as dt
from contextlib import contextmanager
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask, jsonify, request, send_from_directory

from data_layer.calendar_feed import get_last_successful_fetch_age_seconds
from webapp.scheduler import start_scheduler
from webapp.store import (
    get_connection, get_latest_two, get_history,
    add_tracked_symbol, remove_tracked_symbol, list_tracked_symbols,
    get_calendar_snapshot, get_event_history,
    get_macro_calendar_events,
)
from webapp.trend import summarize_trend
from webapp.history import build_print_call_history, compute_history_stats, STATS_LOOKBACK_LIMIT
from webapp.symbols import classify_symbol, UnrecognizedSymbolError
from scoring.backtest_store import (
    get_connection as get_backtest_connection, get_pre_release_prediction_for_occurrence,
    get_pre_release_print_prediction, get_latest_kalshi_read, get_pre_release_prediction_history,
    # Aliased — webapp/app.py already has its own route handler FUNCTION
    # named get_prediction_history() (the essence-only one, further down
    # this file) which would otherwise shadow this import at module scope.
    get_prediction_history as get_article_prediction_history,
)
from webapp.predictions_service import build_predictions_payload, _print_prediction_dict
from webapp import stats_service
from webapp import reaction_service
from webapp.metric_components import get_components
from alerting import store as alerting_store
from alerting import freshness as alerting_freshness
from ops import health as ops_health

app = Flask(__name__, static_folder="static")

logger = logging.getLogger(__name__)

DEFAULT_SYMBOLS = ["XAUUSD", "US30"]


def _ensure_defaults() -> None:
    conn = get_connection()
    if not list_tracked_symbols(conn):
        for symbol in DEFAULT_SYMBOLS:
            add_tracked_symbol(conn, symbol)
    conn.close()


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/symbols", methods=["GET"])
def get_symbols():
    conn = get_connection()
    symbols = list_tracked_symbols(conn)
    conn.close()
    return jsonify([
        {"symbol": s.symbol, "symbol_class": s.symbol_class, "usd_relationship": s.usd_relationship}
        for s in (classify_symbol(sym) for sym in symbols)
    ])


# CSRF note on the two state-changing routes below (POST/DELETE /api/symbols):
# no CSRF token, because there's no session/auth to bind one to (single-user,
# no login anywhere in this app). This is not an open hole today — no CORS
# headers are configured anywhere in this codebase (grep confirms it), so the
# browser's own same-origin policy already blocks a cross-site page's fetch()
# from completing a JSON POST here (it requires a preflight this server never
# answers with Access-Control-Allow-Origin), and DELETE isn't issuable by a
# plain HTML <form> at all. If real auth is ever added, revisit this — a
# session existing is what would make a token-based CSRF defense meaningful,
# not the other way around.
@app.route("/api/symbols", methods=["POST"])
def add_symbol():
    data = request.get_json(silent=True) or {}
    ticker = (data.get("ticker") or "").strip().upper()
    if not ticker:
        return jsonify({"error": "ticker is required"}), 400
    try:
        symbol_class = classify_symbol(ticker)
    except UnrecognizedSymbolError as exc:
        return jsonify({"error": str(exc)}), 400

    conn = get_connection()
    add_tracked_symbol(conn, symbol_class.symbol)
    conn.close()
    return jsonify({
        "symbol": symbol_class.symbol,
        "symbol_class": symbol_class.symbol_class,
        "usd_relationship": symbol_class.usd_relationship,
    }), 201


@app.route("/api/symbols/<ticker>", methods=["DELETE"])
def remove_symbol(ticker: str):
    conn = get_connection()
    remove_tracked_symbol(conn, ticker.strip().upper())
    conn.close()
    return "", 204


@app.route("/api/calendar", methods=["GET"])
def get_calendar():
    # No live fetch here at all — webapp/scheduler.py's background loop is
    # the SOLE writer of the calendar snapshot (see its comments); this route just
    # reads whatever it last persisted, instantly, regardless of the live
    # feed's health right now. `error` here means "nothing has ever been
    # fetched successfully yet" (fresh install, scheduler hasn't completed
    # its first cycle) — not "a live request just failed," since no live
    # request happens in this code path anymore.
    conn = get_connection()
    snapshot = get_calendar_snapshot(conn)
    conn.close()
    # R6 (docs/calendar-feed-staleness-policy.md): how long since anything
    # last talked to FF, regardless of tracked-symbol/prediction state —
    # None if no fetch attempt has ever been recorded on this machine.
    feed_staleness_seconds = get_last_successful_fetch_age_seconds()
    if snapshot is None:
        return jsonify({
            "error": "Calendar data not yet available — waiting for the first background fetch.",
            "events": [], "fetched_at_utc": None, "feed_staleness_seconds": feed_staleness_seconds,
        })
    return jsonify({
        "events": snapshot.events, "fetched_at_utc": snapshot.fetched_at_utc,
        "feed_staleness_seconds": feed_staleness_seconds,
    })


@app.route("/api/event_history", methods=["GET"])
def get_event_history_route():
    title = request.args.get("title", "")
    conn = get_connection()
    rows = get_event_history(conn, title)
    conn.close()
    return jsonify({
        "occurrences": [
            {
                "event_time_utc": r.event_time_utc, "forecast": r.forecast,
                "previous": r.previous, "actual": r.actual, "surprise_direction": r.surprise_direction,
            }
            for r in rows
        ],
        "trend_summary": summarize_trend(rows),
    })


@app.route("/api/predictions", methods=["GET"])
def get_predictions():
    conn = get_connection()
    # Separate connection to the article-based accumulator's own DB
    # (scoring/backtest_log.db), read-only here — this dashboard route
    # still computes nothing from articles itself (scoring_service.py is
    # untouched); it only displays a count the accumulator already
    # produced independently, purely for context alongside the essence-
    # only score below.
    backtest_conn = get_backtest_connection()
    try:
        payload = build_predictions_payload(conn, backtest_conn)
    finally:
        conn.close()
        backtest_conn.close()
    return jsonify(payload)


@app.route("/api/calendar/monthahead", methods=["GET"])
def get_calendar_month_ahead():
    """
    Macro/micro merged calendar view (docs/macro-calendar-design-2026-08-16.md):
    Forex Factory's persisted calendar_snapshot ("micro lens" — exact,
    near-term) plus webapp.store's macro_calendar table ("macro view" —
    FRED-sourced, month-ahead, estimated) for any (title, date) FF
    doesn't have yet. Display-only — this route computes nothing that
    feeds scoring; it exists purely so the Calendar tab can show the rest
    of the month FF's own "thisweek" feed hasn't populated.

    Every returned event carries "estimated": true/false so the frontend
    can render macro-only entries distinctly (e.g. a hollow/dashed dot)
    from FF-confirmed ones. A macro row already covered by a real FF
    event at the same (title, date) is skipped — FF is always the
    higher-trust source once it has the occurrence.
    """
    conn = get_connection()
    snapshot = get_calendar_snapshot(conn)
    ff_events = snapshot.events if snapshot is not None else []
    ff_keys = {(e["title"], e["event_time_utc"][:10]) for e in ff_events}

    today = dt.date.today()
    horizon = today + dt.timedelta(days=35)
    macro_rows = get_macro_calendar_events(conn, today.isoformat(), horizon.isoformat())
    conn.close()

    merged = [{**e, "estimated": False} for e in ff_events]
    for row in macro_rows:
        if (row.event_title, row.event_date) in ff_keys:
            continue  # FF already has this occurrence — it's the higher-trust source, skip the macro duplicate
        display_time = row.display_time_utc or f"{row.event_date}T00:00:00+00:00"
        merged.append({
            "title": row.event_title,
            "country": "USD",
            "impact": None,  # macro rows don't carry FF's impact tag — never fabricated
            "event_time_utc": display_time,
            "forecast": None, "previous": None, "actual": None,
            "estimated": row.confirmed_event_time_utc is None,
            "source": "fred_macro",
        })

    merged.sort(key=lambda e: e["event_time_utc"])
    return jsonify({"events": merged, "ff_fetched_at_utc": snapshot.fetched_at_utc if snapshot is not None else None})


@app.route("/api/calendar/date/<date_str>", methods=["GET"])
def get_calendar_for_date(date_str: str):
    """
    Every event on this exact calendar date, each with every tracked
    symbol's CURRENT call for it — the essence-only score plus the
    article- and print-based accumulator calls, same three read-only
    sources /api/predictions already reads, filtered down to this one
    date (not a new scoring path). date_str is YYYY-MM-DD.
    """
    try:
        target_date = dt.date.fromisoformat(date_str)
    except ValueError:
        return jsonify({"error": "date must be YYYY-MM-DD"}), 400

    conn = get_connection()
    backtest_conn = get_backtest_connection()
    snapshot = get_calendar_snapshot(conn)
    all_events = snapshot.events if snapshot is not None else []
    day_events = [e for e in all_events if dt.datetime.fromisoformat(e["event_time_utc"]).date() == target_date]

    # Macro-view (FRED) rows for this exact date not already covered by a
    # real FF event — same "FF always wins once it has the occurrence"
    # rule /api/calendar/monthahead uses. These carry no `calls` (macro
    # rows aren't instrument-scored — see docs/macro-calendar-design-2026-08-16.md,
    # scoring stays untouched) so the frontend can render them as a
    # simple "estimated" entry rather than a full prediction panel.
    ff_titles_this_date = {e["title"] for e in day_events}
    macro_rows = [
        r for r in get_macro_calendar_events(conn, date_str, date_str)
        if r.event_title not in ff_titles_this_date
    ]

    symbols = list_tracked_symbols(conn)
    result_events = []
    for event in day_events:
        event_time = dt.datetime.fromisoformat(event["event_time_utc"])
        calls = {}
        for ticker in symbols:
            runs = get_latest_two(conn, ticker, event["title"])
            latest = runs[0] if runs else None

            # Same accumulator read as /api/predictions (Task 7's pattern)
            # — a real, independently-made article-based call, not derived
            # from the essence-only score above. 2026-12-15: this occurrence's
            # last pre-release row only (was title-wide, newest row, so it
            # showed last month's or a post-release call); None when none.
            accumulator_prediction = get_pre_release_prediction_for_occurrence(
                backtest_conn, event["title"], ticker, event_time,
            )
            article_prediction = None
            if accumulator_prediction is not None:
                article_prediction = {
                    "direction": accumulator_prediction.direction,
                    "probability": accumulator_prediction.probability,
                    "article_count": accumulator_prediction.article_count,
                }

            print_call = get_pre_release_print_prediction(backtest_conn, event["title"], event_time)
            print_prediction = None
            if print_call is not None:
                print_prediction = _print_prediction_dict(print_call)

            if latest is None and article_prediction is None and print_prediction is None:
                calls[ticker] = None
            else:
                calls[ticker] = {
                    "direction": latest.direction if latest else None,
                    "probability": latest.probability if latest else None,
                    "article_prediction": article_prediction,
                    "print_prediction": print_prediction,
                    "direction_note": direction_note(event["title"], ticker),
                }

        result_events.append({
            "title": event["title"], "event_time_utc": event["event_time_utc"],
            "impact": event.get("impact"), "forecast": event.get("forecast"),
            "previous": event.get("previous"), "actual": event.get("actual"),
            "calls": calls, "estimated": False, "news_low_trust": news_low_trust(event["title"]),
        })

    for row in macro_rows:
        result_events.append({
            "title": row.event_title,
            "event_time_utc": row.display_time_utc or f"{row.event_date}T00:00:00+00:00",
            "impact": None, "forecast": None, "previous": None, "actual": None,
            "calls": {}, "estimated": row.confirmed_event_time_utc is None,
            "news_low_trust": news_low_trust(row.event_title),
        })

    conn.close()
    backtest_conn.close()
    return jsonify({"events": result_events})


@app.route("/api/predictions/<symbol>/history", methods=["GET"])
def get_prediction_history(symbol: str):
    event_title = request.args.get("event_title", "")
    conn = get_connection()
    runs = get_history(conn, symbol.strip().upper(), event_title)
    conn.close()
    return jsonify([
        {"scored_at_utc": r.scored_at_utc, "probability": r.probability, "direction": r.direction}
        for r in runs
    ])


@app.route("/api/predictions/<symbol>/article_history", methods=["GET"])
def get_article_prediction_history_route(symbol: str):
    """
    The full recorded progression of the ARTICLE-based accumulator's calls
    for this (symbol, event_title) pair (2026-08-17's "why did this call
    change" feature) — every material-change snapshot, most recent first,
    each carrying its own top_contributions. This is the "flip the card
    over" data: e.g. 51% indecisive -> 52% Sell, with the top-3 articles
    that drove each step. Distinct from /history above, which is the
    essence-only (no-articles) score's progression — a different pipeline
    entirely (see webapp/scheduler.py's module docstring).

    With event_time_utc (the History tab's "why" panel) the progression is that
    one occurrence's pre-release snapshots only, so the panel explains the call
    the row shows and grades. Without it (the Dashboard flip card) it is the
    whole title progression, minus post-release rows (2026-12-15).
    """
    event_title = request.args.get("event_title", "")
    if not event_title:
        return jsonify({"error": "event_title is required"}), 400
    event_time_text = request.args.get("event_time_utc")
    event_time = None
    if event_time_text:
        try:
            event_time = dt.datetime.fromisoformat(event_time_text)
        except ValueError:
            return jsonify({"error": "event_time_utc must be an ISO 8601 time"}), 400
    backtest_conn = get_backtest_connection()
    if event_time is None:
        runs = get_article_prediction_history(backtest_conn, event_title, symbol.strip().upper())
    else:
        runs = get_pre_release_prediction_history(backtest_conn, event_title, symbol.strip().upper(), event_time)
    backtest_conn.close()
    return jsonify({
        "progression": [
            {
                "scored_at_utc": r.scored_at_utc, "probability": r.probability, "direction": r.direction,
                "article_count": r.article_count, "top_contributions": r.top_contributions,
            }
            for r in runs
        ],
        "direction_note": direction_note(event_title, symbol.strip().upper()),
    })


@app.route("/api/history", methods=["GET"])
def get_print_call_history():
    rows = build_print_call_history()
    return jsonify({
        "rows": [
            {
                "event_title": r.event_title, "event_time_utc": r.event_time_utc,
                "instrument": r.instrument,
                "previous": r.previous, "forecast": r.forecast, "actual": r.actual,
                "unchanged_vs_previous": r.unchanged_vs_previous,
                "ne_prediction": r.ne_prediction, "ne_confidence": r.ne_confidence,
                "outcome": r.outcome, "unjudged_reason": r.unjudged_reason,
                "source": r.source,
                "tier1_conflict": r.tier1_conflict,
                "tier1_prediction": r.tier1_prediction,
                "direction_note": direction_note(r.event_title, r.instrument),
            }
            for r in rows
        ],
    })


# B10 (2026-10-28) K13 imports sit here, not in the header block: docs/b8-deploy.md cites webapp/app.py line numbers
# above this point and tests/test_b8_deploy_doc.py pins them.
from typing import Mapping  # noqa: E402
from alerting import lean_grading  # noqa: E402
from config.settings import LOCAL_TZ  # noqa: E402
from data_layer.direction_evidence import direction_note, direction_notes  # noqa: E402
from data_layer.subject_rules import news_low_trust  # noqa: E402

# B10 (2026-10-28) K13: the tab takes SAST calendar days, inclusive. Default: today and the 6 days before.
SHOCK_RANGE_DEFAULT_DAYS = 7
SHOCK_RANGE_MAX_DAYS = 366
SHOCK_SYMBOL_FALLBACK = ["US30", "XAUUSD"]  # columns shown when no grade names a symbol yet


def _parse_range_day(raw: str, name: str) -> dt.date:
    # fromisoformat also accepts compact forms ("20261020"); the query contract is YYYY-MM-DD only.
    if len(raw) != 10:
        raise ValueError(f"{name} must be YYYY-MM-DD")
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"{name} must be YYYY-MM-DD") from None


def _shock_range(args: Mapping[str, str], now: dt.datetime) -> tuple[dt.date, dt.date]:
    """(from, to) as SAST dates, inclusive. ValueError on a bad format, from > to, or a span over 366 days."""
    today = now.astimezone(LOCAL_TZ).date()
    raw_from, raw_to = (args.get("from") or "").strip(), (args.get("to") or "").strip()
    end = _parse_range_day(raw_to, "to") if raw_to else today
    start = _parse_range_day(raw_from, "from") if raw_from else end - dt.timedelta(days=SHOCK_RANGE_DEFAULT_DAYS - 1)
    if start > end:
        raise ValueError("from must not be after to")
    if (end - start).days + 1 > SHOCK_RANGE_MAX_DAYS:
        raise ValueError(f"range is limited to {SHOCK_RANGE_MAX_DAYS} days")
    return start, end


def _sast_midnight_utc(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(0, 0), tzinfo=LOCAL_TZ).astimezone(dt.timezone.utc)


def _shock_grade_dict(g: dict) -> dict:
    return {
        "symbol": g["symbol"], "anchor": g["anchor"], "window_minutes": g["window_minutes"],
        "lean": g["lean"], "anchor_utc": g["anchor_utc"], "move": g["move"],
        "baseline": g["baseline"], "verdict": g["verdict"],
    }


@app.route("/api/shock-alerts", methods=["GET"])
def get_shock_alerts():
    try:
        start, end = _shock_range(request.args, dt.datetime.now(dt.timezone.utc))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    conn = alerting_store.get_connection()
    rows = alerting_store.list_alerts_between(
        conn, _sast_midnight_utc(start), _sast_midnight_utc(end + dt.timedelta(days=1)))
    grades_by_alert = alerting_store.list_grades(conn, [r.id for r in rows])
    out = []
    for r in rows:
        # Pre-B2 rows have NULL new columns; first_published_utc is derived from sources[0]
        # by the store, and is None when that is unavailable (age then stays null).
        age = alerting_freshness.age_minutes(r.first_published_utc, r.detected_at_utc)
        out.append({
            "id": r.id, "headline": r.headline, "sources": r.sources,
            "detected_at_utc": r.detected_at_utc.isoformat(),
            "category": r.category, "severity": r.severity,
            "classification_method": r.classification_method,
            "rationale": r.rationale, "affected_symbols": r.affected_symbols,
            "delivery_status": r.delivery_status,
            "reality_mismatch": r.reality_mismatch,
            "polarity": r.polarity, "country": r.country, "us_link": r.us_link,
            "capped_no_us_link": r.capped_no_us_link,
            "original_severity": r.original_severity,
            "first_published_utc": r.first_published_utc.isoformat() if r.first_published_utc else None,
            "age_minutes": age,
            "freshness_band": alerting_freshness.freshness_band(age),
            # B7 (2026-10-22): the reader already fills incident_id with the row's own id for NULL.
            "incident_id": r.incident_id, "incident_role": r.incident_role,
            "incident_rule": r.incident_rule,
            "grades": [_shock_grade_dict(g) for g in grades_by_alert.get(r.id, [])],
        })
    every_grade = [g for r in rows for g in grades_by_alert.get(r.id, [])]
    totals = lean_grading.summarize_grades(every_grade)
    return jsonify({
        "rows": out,
        "range": {"from": start.isoformat(), "to": end.isoformat()},
        "summary": {
            "window_minutes": lean_grading.GRADE_WINDOW_MINUTES,
            "symbols": list(totals["by_symbol"]) or list(SHOCK_SYMBOL_FALLBACK),
            "overall": totals["overall"],
            "by_symbol": totals["by_symbol"],
            "incidents": lean_grading.summarize_incidents(rows, grades_by_alert),
            "ungraded_alerts": sum(1 for r in rows if not grades_by_alert.get(r.id)),
        },
    })


# ---------------------------------------------------------------------------
# Stats tab API. Explicit serializers: every field the tab renders is listed.
# ---------------------------------------------------------------------------
STATS_FOOTNOTE = "Weights fixed at 70/30 until the 2027-01-15 review."
STATS_DISCLAIMERS = {
    "pre_news": "No news predictions exist for releases before 12 Aug 2026. Combined for these months is Tier 1 only.",
    "reconstructed": "Reconstructed after the fact from the stated rule; not a live call.",
    "typical_reaction": "Typical reaction, not a trade signal.",
}


def _open_stats_connections():
    """Open (dashboard DB, backtest DB); the first is closed if opening the second fails."""
    dash = get_connection()
    try:
        return dash, get_backtest_connection()
    except Exception:
        dash.close()
        raise


# Test seam: tests replace this with a factory returning shared in-memory connections.
_stats_connections = _open_stats_connections


@contextmanager
def _stats_conns():
    """Yield the connection pair and close it afterwards, but only for connections this module opened."""
    owned = _stats_connections is _open_stats_connections
    dash, bt = _stats_connections()
    try:
        yield dash, bt
    finally:
        if owned:
            try:
                dash.close()
            finally:
                bt.close()


# StatsRow.tol and MethodCall.side are internal scoring inputs and are deliberately not served;
# StatsRow.agreement, StatsRow.news_call and MethodCall.direction_word are the only things derived from side that
# leave the server.
def _method_dict(call):
    if call is None:
        return None
    return {"predicted": call.predicted, "surprise": call.surprise, "verdict": call.verdict, "miss": call.miss,
            "leans": call.leans, "note": call.note, "kind": call.kind,
            "implied": call.implied, "direction_word": call.direction_word}


def _detail_dict(d):
    """Readings for the click-through panel and the News table; every key is listed explicitly."""
    if d is None:
        return None
    return {
        "forecast_text": d.forecast_text, "nowcast_value": d.nowcast_value, "nowcast_as_of_utc": d.nowcast_as_of_utc,
        "tier1_surprise": d.tier1_surprise, "news_lean": d.news_lean, "news_scale": d.news_scale,
        "news_surprise": d.news_surprise, "combined_surprise": d.combined_surprise,
        "weights": {"tier1": d.weights["tier1"], "news": d.weights["news"]},
        "hand_logged": None if d.hand_logged is None else {
            "value": d.hand_logged["value"], "confidence": d.hand_logged["confidence"],
            "source": d.hand_logged["source"]},
        "news_article_count": d.news_article_count,
        "brent": None if d.brent is None else {
            "snapshot_price": d.brent["snapshot_price"], "snapshot_price_date": d.brent["snapshot_price_date"],
            "release_price": d.brent["release_price"], "release_price_date": d.brent["release_price_date"],
            "change_pct": d.brent["change_pct"], "source": d.brent["source"]},
    }


def _odds_dict(o):
    """Display-only market odds of one release; the Brier scores leave only through the scoreboard's own line."""
    if o is None:
        return None
    return {"p_higher": o.p_higher, "p_in_line": o.p_in_line, "p_lower": o.p_lower, "status": o.status,
            "forecast_text": o.forecast_text, "read_at_utc": o.read_at_utc, "ungraded": o.ungraded}


def _stats_row_dict(r):
    return {
        "event_title": r.event_title, "event_time_utc": r.event_time_utc.isoformat(),
        "forecast": r.forecast, "actual": r.actual, "forecast_text": r.forecast_text, "actual_text": r.actual_text,
        "status": r.status, "tier1_tracked": r.tier1_tracked, "nowcast_as_of_utc": r.nowcast_as_of_utc,
        "pre_news_period": r.pre_news_period,
        "tier1": _method_dict(r.tier1), "news": _method_dict(r.news), "combined": _method_dict(r.combined),
        "detail": _detail_dict(r.detail),
        "impact": r.impact, "impact_effective": r.impact_effective,
        "impact_inferred": r.impact_inferred, "impact_bucket": r.impact_bucket,
        "agreement": r.agreement, "tier1_tier": r.tier1_tier, "news_call": r.news_call,
        "news_no_call_reason": r.news_no_call_reason, "news_low_trust": r.news_low_trust,
        "odds": _odds_dict(r.odds),
        "direction_notes": direction_notes(r.event_title, stats_service.TRACKED_SYMBOLS),   # keyed like the leans
    }


def _int_arg(name):
    """Positive int query arg, or None (absent, non-numeric, or <= 0 means no filter)."""
    try:
        value = int(request.args.get(name, ""))
    except ValueError:      # also covers "" and digit-like text such as a superscript two
        return None
    return value if value > 0 else None


# Filter chips shared by every Stats sub-tab (market-reaction spec section 5); case-sensitive.
_IMPACT_BUCKETS = frozenset({"High", "Medium", "Low", "Unrated"})


def _impacts_arg():
    """`impacts` query arg (comma list) as a frozenset of known buckets; None (no filtering) if absent, empty or all unknown."""
    tokens = (token.strip() for token in request.args.get("impacts", "").split(","))
    return frozenset(t for t in tokens if t in _IMPACT_BUCKETS) or None


@app.route("/api/stats/events", methods=["GET"])
def get_stats_events():
    with _stats_conns() as (dash, bt):
        rows = stats_service.build_rows(dash, bt, year=_int_arg("year"), month=_int_arg("month"),
                                        event_title=request.args.get("event"), impacts=_impacts_arg())
    return jsonify({"rows": [_stats_row_dict(r) for r in rows],
                    "news_start_utc": stats_service.NEWS_START_UTC.isoformat(), "disclaimers": STATS_DISCLAIMERS})


@app.route("/api/stats/chart", methods=["GET"])
def get_stats_chart():
    event, method = request.args.get("event"), request.args.get("method", "combined")
    if not event or method not in stats_service.METHODS:
        return jsonify({"error": "event and a valid method (tier1|news|combined) are required"}), 400
    with _stats_conns() as (dash, bt):
        # These routes never show Brent, so they must not trigger (or wait on) a FRED fetch.
        rows = stats_service.build_rows(dash, bt, year=_int_arg("year"), event_title=event,
                                        brent_series_fn=lambda: None, impacts=_impacts_arg())
    return jsonify(stats_service.build_chart(rows, method))


@app.route("/api/stats/scoreboard", methods=["GET"])
def get_stats_scoreboard():
    event = request.args.get("event")
    with _stats_conns() as (dash, bt):
        all_rows = stats_service.build_rows(dash, bt, year=_int_arg("year"), month=_int_arg("month"),
                                            brent_series_fn=lambda: None, impacts=_impacts_arg())
    rows = all_rows if event is None else [r for r in all_rows if r.event_title == event]
    # One title prints about 12 times a year, so the odds line also pools every title under the same filters.
    return jsonify({**stats_service.build_scoreboard(rows), "odds_all": stats_service.build_odds_score(all_rows),
                    "footnote": STATS_FOOTNOTE})


# --- Market reaction sub-tab: explicit serializers over webapp.reaction_service (read-only) ---------------------
REACTION_DEFAULT_INSTRUMENT = "XAUUSD"
REACTION_WINDOW_LABEL = "5 min after release"


def _rate_dict(rate):
    return {"k": rate["k"], "n": rate["n"], "percent": rate["percent"], "interval": rate["interval"],
            "few": rate["few"]}


def _leaderboard_row_dict(r):
    return {
        "event_title": r["event_title"], "impact_effective": r["impact_effective"],
        "impact_inferred": r["impact_inferred"], "releases": r["releases"], "solo": r["solo"],
        "shared": r["shared"], "in_conflict": r["in_conflict"],
        "reaction": _rate_dict(r["reaction"]), "hit": _rate_dict(r["hit"]),
        "avg_move_pct": r["avg_move_pct"],
        "engine": None if r["engine"] is None else {"k": r["engine"]["k"], "n": r["engine"]["n"]},
        "few": r["few"],
    }


def _reaction_release_dict(r, instrument):
    return {
        "event_time_utc": r["event_time_utc"], "move": r["move"], "move_pct": r["move_pct"],
        "threshold": r["threshold"], "reaction": r["reaction"], "lean": r["lean"], "credit": r["credit"],
        "cluster_size": r["cluster_size"], "hidden_in_cluster": r["hidden_in_cluster"],
        "cluster": [{"event_title": m["event_title"], "lean": m["lean"], "credit": m["credit"],
                     "impact_effective": m["impact_effective"],
                     "direction_note": direction_note(m["event_title"], instrument)} for m in r["cluster"]],
        "engine_call": (None if r["engine_call"] is None
                        else {"method": r["engine_call"]["method"], "verdict": r["engine_call"]["verdict"]}),
        "note": r["note"],
    }


def _reaction_instrument(dash):
    """(instrument, tracked symbols) or (None, error response): `instrument` must be a tracked symbol."""
    tracked = list_tracked_symbols(dash)
    requested = request.args.get("instrument") or None
    if requested is not None:
        if requested not in tracked:
            return None, (jsonify({"error": f"instrument must be one of the tracked symbols: {', '.join(tracked)}"}), 400)
        return requested, tracked
    if REACTION_DEFAULT_INSTRUMENT in tracked:
        return REACTION_DEFAULT_INSTRUMENT, tracked
    if tracked:
        return tracked[0], tracked
    return None, (jsonify({"error": "instrument is required: no symbols are tracked"}), 400)


@app.route("/api/stats/reaction/leaderboard", methods=["GET"])
def get_reaction_leaderboard():
    with _stats_conns() as (dash, bt):
        instrument, tracked = _reaction_instrument(dash)
        if instrument is None:
            return tracked
        board = reaction_service.build_leaderboard(
            dash, bt, instrument, _impacts_arg(), _int_arg("year"), _int_arg("month"))
    return jsonify({
        "instrument": board["instrument"], "instruments": tracked, "window": REACTION_WINDOW_LABEL,
        "quantile": board["quantile"], "rows": [_leaderboard_row_dict(r) for r in board["rows"]],
        "disclaimers": {"association": board["disclaimers"]["association"],
                        "cluster": board["disclaimers"]["cluster"]},
        "reactions_available": bool(board["reactions_available"]),
    })


@app.route("/api/stats/reaction/releases", methods=["GET"])
def get_reaction_releases():
    event = request.args.get("event")
    if not event:
        return jsonify({"error": "event is required"}), 400
    with _stats_conns() as (dash, bt):
        instrument, tracked = _reaction_instrument(dash)
        if instrument is None:
            return tracked
        payload = reaction_service.build_event_releases(
            dash, bt, instrument, event, _impacts_arg(), _int_arg("year"), _int_arg("month"))
    return jsonify({"event_title": payload["event_title"], "instrument": payload["instrument"],
                    "direction_note": direction_note(payload["event_title"], payload["instrument"]),
                    "releases": [_reaction_release_dict(r, payload["instrument"]) for r in payload["releases"]]})


@app.route("/api/stats/components/<metric>", methods=["GET"])
def get_stats_components(metric):
    data = get_components(metric)
    return (jsonify(data), 200) if data else (jsonify({"error": "unknown metric"}), 404)


# ---------------------------------------------------------------------------
# Health check (B4 O6): every scheduled job, feed, classifier and Tier 1 capture
# graded ok/amber/red against its expected interval. Read-only.
# ---------------------------------------------------------------------------
# Test seams: tests replace the factory with shared in-memory connections and fix the clock.
_health_connections = ops_health.open_health_connections
_health_clock = lambda: dt.datetime.now(dt.timezone.utc)  # noqa: E731


@contextmanager
def _health_conns():
    """Yield (dashboard, backtest, alerts, ops) and close them afterwards, only if this module opened them."""
    owned = _health_connections is ops_health.open_health_connections
    conns = _health_connections()
    try:
        yield conns
    finally:
        if owned:
            for conn in conns:
                try:
                    conn.close()
                except Exception:
                    pass


@app.route("/api/health", methods=["GET"])
def get_health():
    now = _health_clock()
    with _health_conns() as (dash, bt, alerts, ops):
        items = ops_health.build_health(now, dash_conn=dash, bt_conn=bt, alerts_conn=alerts, ops_conn=ops)
    return jsonify({
        "generated_at_utc": now.isoformat(),
        "overall": ops_health.overall_status(items),
        "items": [ops_health.health_item_dict(item) for item in items],
    })


@app.route("/api/history/stats", methods=["GET"])
def get_history_stats():
    rows = build_print_call_history(limit=STATS_LOOKBACK_LIMIT)
    stats = compute_history_stats(rows)

    def _stats_dict(s):
        return {"correct": s.correct, "wrong": s.wrong, "no_call": s.no_call, "accuracy": s.accuracy}

    return jsonify({
        "overall": _stats_dict(stats.overall),
        "by_event_title": {
            title: _stats_dict(s)
            for title, s in sorted(stats.by_event_title.items(), key=lambda kv: kv[0])
        },
        # Final whole-branch review, 2026-09-11 — Finding 3: lets the
        # frontend disclose the rollup's real window instead of implying
        # unbounded history. The number must come from the real constant,
        # not be hardcoded client-side.
        "window_limit": STATS_LOOKBACK_LIMIT,
    })


def _get_tracked_symbols() -> list[str]:
    conn = get_connection()
    try:
        return list_tracked_symbols(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    # webapp/scheduler.py's background thread (started below) logs
    # non-ASCII characters (e.g. the ⚠ in ProbabilityResult.summary) —
    # Windows' default console codepage (cp1252) can't encode those and
    # raises UnicodeEncodeError on print(), which reached this app once
    # this session (confirmed live 2026-08-19, same root cause as
    # scripts/run_accumulator.py's identical crash). reconfigure() (3.7+)
    # forces real UTF-8 on stdout/stderr regardless of the console's
    # codepage; errors="replace" so a still-unencodable character prints
    # a placeholder instead of crashing the process outright.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    # B4 O8: only one engine copy may run (a second one doubles the Forex
    # Factory calls). Exits with code 3 BEFORE the scheduler starts;
    # scripts/_restart_loop.bat treats 3 as "stop, don't relaunch". Module-level
    # name so the lock lives as long as the process.
    from ops.single_instance import claim_or_exit
    _INSTANCE_LOCK = claim_or_exit("webapp", port=5001)
    _ensure_defaults()
    start_scheduler(_get_tracked_symbols)
    # dashboard-review-2026-09-11.md: Flask's own dev server is
    # single-threaded by default and shares this process with the
    # scheduler + release-poller background threads, all contending for
    # SQLite file locks — not meant for anything beyond local
    # development. waitress is a real, pure-Python WSGI server (no
    # platform-specific build step, matters on Windows) and threads
    # requests by default, so one slow request no longer blocks every
    # other tab/poll hitting this same process.
    from waitress import serve
    serve(app, host="127.0.0.1", port=5001)
