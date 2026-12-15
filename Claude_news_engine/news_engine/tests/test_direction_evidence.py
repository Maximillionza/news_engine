"""
"Direction unproven" label for US30 on growth releases (owner approved 2026-12-15). Display only: the label is
added beside the stored direction on every endpoint that serves one; the direction, the grading and gold are not
touched. The last tests pin that.
"""
import datetime as dt
import sqlite3
from types import SimpleNamespace

import pytest

import scoring.backtest_store as bs
import webapp.app as app_module
import webapp.store as ws
from config.settings import ACCUMULATOR_MEDIUM_ALLOWLIST, EVENT_SURPRISE_DIRECTION, RELEVANCE_FAMILY_BY_TITLE
from data_layer import brent_feed
from data_layer.calendar_feed import EconomicEvent
from data_layer.direction_evidence import (
    DIRECTION_UNPROVEN, GROWTH_TITLES, direction_note, direction_note_suffix, direction_notes,
)
from data_layer.event_title_mapping import EVENT_TITLE_TO_METHODOLOGY
from data_layer.tier1_events import TIER1_EVENTS
from webapp.tier1_market import MARKET_SERIES

UTC = dt.timezone.utc
RETAIL = "Retail Sales m/m"
GROWTH_FAMILIES = {"ism", "retail_sales", "gdp"}
# Titles the engine maps that are not growth prints. A new mapped title must be added here or to GROWTH_TITLES.
NOT_GROWTH = {
    "Non-Farm Employment Change", "ADP Non-Farm Employment Change", "Average Hourly Earnings m/m",
    "Unemployment Rate", "Unemployment Claims", "Challenger Job Cuts y/y", "Prelim Benchmark Payrolls Revision",
    "CPI m/m", "CPI y/y", "Core CPI m/m", "Core CPI y/y", "PPI m/m", "Core PPI m/m", "Import Prices m/m",
    "Core PCE Price Index m/m",
    "FOMC Meeting Minutes", "FOMC Statement", "Federal Funds Rate", "FOMC Press Conference",
    "FOMC Economic Projections", "Fed Chairman Warsh Speaks",
}


# ---- the title list -------------------------------------------------------------------------------------

def test_growth_titles_are_the_growth_part_of_the_engines_own_title_maps():
    mapped = (set(EVENT_SURPRISE_DIRECTION) | set(RELEVANCE_FAMILY_BY_TITLE) | set(TIER1_EVENTS)
              | set(EVENT_TITLE_TO_METHODOLOGY) | set(MARKET_SERIES) | set(ACCUMULATOR_MEDIUM_ALLOWLIST))
    assert mapped - NOT_GROWTH == set(GROWTH_TITLES)
    assert {t for t, family in RELEVANCE_FAMILY_BY_TITLE.items() if family in GROWTH_FAMILIES} <= set(GROWTH_TITLES)
    assert len(GROWTH_TITLES) == len(set(GROWTH_TITLES)) == 9


@pytest.mark.parametrize("title", GROWTH_TITLES)
def test_only_us30_is_labelled_on_a_growth_title(title):
    assert direction_note(title, "US30") == DIRECTION_UNPROVEN == "direction unproven"
    for symbol in ("XAUUSD", "EURUSD", "US500", None):
        assert direction_note(title, symbol) is None


@pytest.mark.parametrize("title", sorted(NOT_GROWTH) + ["Some New Event"])
def test_us30_is_not_labelled_on_any_other_title(title):
    assert direction_note(title, "US30") is None


def test_suffix_and_per_symbol_forms():
    assert direction_note_suffix(RETAIL, "US30") == " (direction unproven)"
    assert direction_note_suffix(RETAIL, "XAUUSD") == ""
    assert direction_notes(RETAIL, ("XAUUSD", "US30")) == {"US30": "direction unproven"}
    assert direction_notes("CPI m/m", ("XAUUSD", "US30")) == {}


# ---- the endpoints --------------------------------------------------------------------------------------

@pytest.fixture
def dbs(tmp_path, monkeypatch):
    """Both databases on disk behind the app's own paths, gold and US30 tracked."""
    monkeypatch.setattr(ws, "DB_PATH", tmp_path / "dashboard.db")
    monkeypatch.setattr(bs, "DB_PATH", tmp_path / "backtest.db")
    dash, bt = ws.get_connection(tmp_path / "dashboard.db"), bs.get_connection(tmp_path / "backtest.db")
    for symbol in ("XAUUSD", "US30"):
        ws.add_tracked_symbol(dash, symbol)
    yield dash, bt
    dash.close()
    bt.close()


def _predict(bt: sqlite3.Connection, title: str, when: dt.datetime) -> None:
    for symbol in ("XAUUSD", "US30"):
        bs.record_prediction(bt, title, symbol, when, 0.3, "bearish", 0.6, 8, False,
                             scored_at_utc=when - dt.timedelta(hours=2))


def _event(title: str, when: dt.datetime, actual=None) -> EconomicEvent:
    return EconomicEvent(title=title, country="USD", impact="High", event_time_utc=when, forecast="0.2%",
                         previous="0.1%", actual=actual)


def _client():
    return app_module.app.test_client()


def test_dashboard_events_carry_the_label_and_keep_the_stored_direction(dbs):
    dash, bt = dbs
    when = (dt.datetime.now(UTC) + dt.timedelta(days=1)).replace(microsecond=0)
    events = [_event(RETAIL, when), _event("CPI m/m", when + dt.timedelta(days=1))]
    ws.save_calendar_snapshot_if_changed(dash, events, dt.datetime.now(UTC))
    for e in events:
        _predict(bt, e.title, e.event_time_utc)

    served = {p["symbol"]: {e["event_title"]: e for e in p["events"]}
              for p in _client().get("/api/predictions").get_json()["predictions"]}
    assert served["US30"][RETAIL]["direction_note"] == "direction unproven"
    assert served["US30"]["CPI m/m"]["direction_note"] is None
    assert served["XAUUSD"][RETAIL]["direction_note"] is None
    assert served["US30"][RETAIL]["article_prediction"]["direction"] == "bearish"   # shown as stored

    [day] = _client().get(f"/api/calendar/date/{when.date().isoformat()}").get_json()["events"]
    assert day["calls"]["US30"]["direction_note"] == "direction unproven"
    assert day["calls"]["US30"]["article_prediction"]["direction"] == "bearish"
    assert day["calls"]["XAUUSD"]["direction_note"] is None


def test_article_history_carries_the_label_once(dbs):
    def note(symbol: str, title: str):
        resp = _client().get(f"/api/predictions/{symbol}/article_history", query_string={"event_title": title})
        return resp.get_json()["direction_note"]

    assert note("US30", RETAIL) == "direction unproven"
    assert note("us30", RETAIL) == "direction unproven"      # the route upper-cases the symbol
    assert note("XAUUSD", RETAIL) is None and note("US30", "CPI m/m") is None


def test_history_rows_carry_the_label_and_grade_exactly_as_before(dbs):
    dash, bt = dbs
    when = dt.datetime(2026, 11, 17, 13, 30, tzinfo=UTC)
    for title, at in ((RETAIL, when), ("CPI m/m", when - dt.timedelta(days=7))):
        ws.upsert_event_history(dash, _event(title, at, actual="0.5%"), "higher", now=at)
        _predict(bt, title, at)

    rows = {(r["event_title"], r["instrument"]): r for r in _client().get("/api/history").get_json()["rows"]}
    assert rows[(RETAIL, "US30")]["direction_note"] == "direction unproven"
    assert [k for k, r in rows.items() if r["direction_note"]] == [(RETAIL, "US30")] and len(rows) == 4
    assert rows[(RETAIL, "US30")]["ne_prediction"] == "bearish"          # not flipped
    assert rows[(RETAIL, "US30")]["outcome"] == "Confirmed"              # still graded against the number


def test_stats_rows_and_reaction_releases_carry_the_label(monkeypatch):
    monkeypatch.setattr(brent_feed, "get_brent_series", lambda *a, **kw: [])
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    when = dt.datetime(2026, 11, 17, 13, 30, tzinfo=UTC)
    for symbol in ("XAUUSD", "US30"):
        ws.add_tracked_symbol(dash, symbol)
    for title in (RETAIL, "Unemployment Claims"):      # released in the same minute
        ws.upsert_event_history(dash, _event(title, when, actual="0.5%"), "higher", now=when)
    call = SimpleNamespace(direction="higher", confidence=0.5, article_count=7)
    assert bs.record_print_prediction_if_changed(bt, RETAIL, when, call, now=when - dt.timedelta(hours=2))

    rows = {r["event_title"]: r for r in _client().get("/api/stats/events").get_json()["rows"]}
    assert rows[RETAIL]["direction_notes"] == {"US30": "direction unproven"}
    assert rows["Unemployment Claims"]["direction_notes"] == {}

    def releases(instrument: str, title: str) -> dict:
        return _client().get("/api/stats/reaction/releases",
                             query_string={"instrument": instrument, "event": title}).get_json()

    us30 = releases("US30", RETAIL)
    assert us30["direction_note"] == "direction unproven" and us30["releases"][0]["lean"] == "sell"
    notes = {m["event_title"]: m["direction_note"] for m in us30["releases"][0]["cluster"]}
    assert notes == {RETAIL: "direction unproven", "Unemployment Claims": None}
    claims = releases("US30", "Unemployment Claims")
    assert claims["direction_note"] is None
    assert {m["event_title"]: m["direction_note"] for m in claims["releases"][0]["cluster"]} == notes
    gold = releases("XAUUSD", RETAIL)
    assert gold["direction_note"] is None and gold["releases"][0]["lean"] == "sell"


# ---- the command-line checks -----------------------------------------------------------------------------

def test_outcome_queue_prints_the_label_for_us30_only(dbs, capsys, monkeypatch):
    from scripts import confirm_backtest_outcomes as confirm
    _, bt = dbs
    _predict(bt, RETAIL, dt.datetime(2026, 11, 17, 13, 30, tzinfo=UTC))
    monkeypatch.setattr("sys.argv", ["confirm_backtest_outcomes", "--list"])
    confirm.main()
    lines = {line.split("/")[0].strip(): line for line in capsys.readouterr().out.splitlines() if " / " in line}
    assert "predicted BEARISH 30% (direction unproven)," in lines["US30"]
    assert "unproven" not in lines["XAUUSD"]


def test_manual_check_prints_the_label_for_us30_only(dbs, capsys, monkeypatch):
    from scripts import run_manual_sentiment_check as manual
    event = _event(RETAIL, (dt.datetime.now(UTC) + dt.timedelta(days=1)).replace(microsecond=0))
    result = SimpleNamespace(summary=lambda: "BEARISH (30%)")
    monkeypatch.setattr(manual, "fetch_calendar", lambda *a, **kw: [event])
    monkeypatch.setattr(manual, "build_all_preview_sources", lambda: [])
    monkeypatch.setattr(manual, "score_and_record_event", lambda *a, **kw: {"XAUUSD": result, "US30": result})
    manual.run(RETAIL)
    out = capsys.readouterr().out
    assert "US30: BEARISH (30%) (direction unproven)\n" in out and "XAUUSD: BEARISH (30%)\n" in out
