"""
Tests for the display-only Tier 1 odds (webapp/tier1_odds.py and every reader of tier1_predictions): the split
read from a Kalshi ladder, the append-only odds rows, and the proof that those rows never change a call, a
history badge, a late check, Combined or a health state. No network; databases are in-memory.
"""
import datetime as dt
import sqlite3
from unittest.mock import patch

import pytest

from data_layer.calendar_feed import EconomicEvent
from data_layer.kalshi_feed import KalshiLadder, KalshiStrike
from data_layer.tier1_events import (
    TIER1_MARKET_IMPLIED, TIER1_MARKET_IMPLIED_SOURCE, TIER1_ODDS_INSTRUMENT, TIER1_ODDS_SOURCE, tier1_row_tier,
    tier1_titles,
)
from scoring import backtest_store as bs
from scripts import tier1_research
from tests.test_webapp_app import _seed_calendar
from webapp import app as webapp_app
from webapp import predictions_service, stats_service as svc
from webapp import store as ws
from webapp import tier1_odds as to
from webapp import tier1_odds_view as tv

UTC = dt.timezone.utc
CPI_RELEASE = dt.datetime(2026, 12, 10, 13, 30, tzinfo=UTC)
NOW = dt.datetime(2026, 12, 9, 5, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_live_brent(monkeypatch):
    from data_layer import brent_feed
    monkeypatch.setattr(brent_feed, "get_brent_series", lambda *a, **kw: None)


def _ladder(ticker: str, points: list, strike_type: str = "greater", oi: float = 100.0) -> KalshiLadder:
    return KalshiLadder(ticker, tuple(KalshiStrike(float(s), p, p, oi, strike_type) for s, p in points))


CPI = _ladder("KXCPI-26NOV", [(0.1, 0.95), (0.2, 0.60), (0.3, 0.22), (0.4, 0.05)])


# --- the split ------------------------------------------------------------------------------------------

def test_full_split_around_the_forecast():
    odds = to.ladder_odds("CPI m/m", CPI, "0.3%")
    assert (odds.p_higher, odds.p_in_line, odds.p_lower) == pytest.approx((0.22, 0.38, 0.40))
    assert odds.status == "full" and odds.event_ticker == "KXCPI-26NOV" and tv.odds_lean(odds) is None


def test_at_least_wording_gives_the_same_split():
    same = _ladder("KXISMPMI-26NOV", [(55.2, 0.60), (55.3, 0.22)], "greater_or_equal")
    odds = to.ladder_odds("ISM Manufacturing PMI", same, "55.2")     # "at least 55.2" / "at least 55.3"
    assert (odds.p_higher, odds.p_in_line, odds.p_lower) == pytest.approx((0.22, 0.38, 0.40))


def test_one_sided_ladder_keeps_only_the_priced_side():
    # The 2026-12-15 PPI case: forecast -0.1%, lowest strike -0.1. "In line" and "cooler" cannot be split.
    ppi = _ladder("KXUSPPI-26DEC15", [(-0.1, 0.28), (0.0, 0.10), (0.1, 0.03)])
    odds = to.ladder_odds("PPI m/m", ppi, "-0.1%")
    assert (odds.p_higher, odds.p_in_line, odds.p_lower, odds.status) == (0.28, None, None, "one_sided")
    # The other end: 0.3 and above are listed but nobody trades them.
    top = KalshiLadder("KXUSPPI-26DEC15", _ladder("", [(0.1, 0.90), (0.2, 0.70)]).strikes
                       + _ladder("", [(0.3, 0.40), (0.4, 0.20)], oi=0.0).strikes)
    odds = to.ladder_odds("PPI m/m", top, "0.3%")
    assert odds.status == "one_sided" and odds.p_lower == pytest.approx(0.30)
    assert odds.p_higher is None and odds.p_in_line is None


def test_no_odds_when_nothing_is_priced_near_the_forecast():
    assert to.ladder_odds("CPI m/m", CPI, "0.7%") is None            # both sides outside the liquid strikes
    assert to.ladder_odds("CPI m/m", CPI, "30%") is None             # units mismatch
    assert to.ladder_odds("CPI m/m", CPI, None) is None
    illiquid = _ladder("KXCPI-26NOV", [(0.2, 0.60), (0.3, 0.22)], oi=0.0)
    assert to.ladder_odds("CPI m/m", illiquid, "0.3%") is None


def test_nfp_is_read_in_thousands_with_one_step_of_1k():
    nfp = _ladder("KXPAYROLLS-26NOV", [(90000, 0.61), (100000, 0.51)])
    odds = to.ladder_odds("Non-Farm Employment Change", nfp, "92K")
    assert odds.p_higher == pytest.approx(0.59) and odds.p_in_line == pytest.approx(0.01)
    assert odds.p_lower == pytest.approx(0.40) and tv.odds_lean(odds) == "higher"


def test_fed_odds_need_the_exact_25bp_strikes():
    fed = _ladder("KXFED-26DEC", [(4.0, 0.81), (4.25, 0.085), (4.5, 0.03)])
    odds = to.ladder_odds("Federal Funds Rate", fed, "4.25%")
    assert (odds.p_higher, odds.p_in_line, odds.p_lower) == pytest.approx((0.085, 0.725, 0.19))
    assert tv.odds_lean(odds) == "in_line"
    gap = _ladder("KXFED-26DEC", [(3.75, 0.98), (4.25, 0.085)])      # 4.00 not liquid: never interpolated
    odds = to.ladder_odds("Federal Funds Rate", gap, "4.25%")
    assert odds.status == "one_sided" and odds.p_higher == 0.085


def test_titles_with_odds():
    assert set(to.ODDS_SERIES) == set(tier1_titles(TIER1_MARKET_IMPLIED)) | {
        "CPI m/m", "Core CPI m/m", "Unemployment Rate"}
    for untested in ("CPI y/y", "Core CPI y/y", "Core PCE Price Index m/m"):
        assert untested not in to.ODDS_SERIES


# --- storing --------------------------------------------------------------------------------------------

def _rows(bt) -> list:
    return bt.execute("SELECT * FROM tier1_predictions ORDER BY id").fetchall()


def _record(bt, points, when, forecast="0.3%", title="CPI m/m", release=CPI_RELEASE) -> str:
    return to.record_odds(bt, title, release, to.ladder_odds(title, _ladder("KXCPI-26NOV", points), forecast),
                          forecast, when)


def test_an_odds_row_is_neutral_guessing_and_belongs_to_no_instrument():
    bt = bs.get_connection(":memory:")
    assert _record(bt, [(0.2, 0.60), (0.3, 0.22)], NOW) == "written"
    (row,) = _rows(bt)
    assert (row["instrument"], row["predicted_direction"], row["confidence"], row["source"]) == (
        TIER1_ODDS_INSTRUMENT, "neutral", "Guessing", TIER1_ODDS_SOURCE)
    assert (row["p_higher"], row["p_in_line"], row["p_lower"]) == pytest.approx((0.22, 0.38, 0.40))
    assert row["p_source"] == "kalshi_ladder" and row["p_status"] == "full"
    assert row["value"] == ("Kalshi KXCPI-26NOV odds vs forecast 0.3%: higher 22%, in line 38%, lower 40% "
                            "(read 2026-12-09 07:00 SAST)")
    assert tv.odds_forecast_in_value_text(row["value"]) == "0.3%"


def test_a_new_row_only_when_a_probability_moves_5_points_or_the_forecast_changes():
    bt = bs.get_connection(":memory:")
    day = dt.timedelta(hours=1)
    assert _record(bt, [(0.2, 0.60), (0.3, 0.22)], NOW) == "written"
    assert _record(bt, [(0.2, 0.63), (0.3, 0.24)], NOW + day) == "unchanged"
    assert _record(bt, [(0.2, 0.65), (0.3, 0.24)], NOW + 2 * day) == "written"       # lower 40 -> 35: 5 points
    assert _record(bt, [(0.2, 0.65), (0.3, 0.24), (0.1, 0.9)], NOW + 3 * day, "0.2%") == "written"
    assert _record(bt, [(0.3, 0.24)], NOW + 4 * day) == "written"                    # forecast back, now one-sided
    assert _record(bt, [(0.3, 0.25)], NOW + 5 * day) == "unchanged"
    one_sided = _rows(bt)[-1]
    assert one_sided["p_status"] == "one_sided" and one_sided["p_in_line"] is None and one_sided["p_lower"] is None
    assert "higher 24%, in line or lower 76%, cannot be split" in one_sided["value"]
    assert len(_rows(bt)) == 4


def test_odds_are_never_stored_at_or_after_the_release():
    bt = bs.get_connection(":memory:")
    for late in (CPI_RELEASE, CPI_RELEASE + dt.timedelta(minutes=1), NOW.replace(tzinfo=None)):
        with pytest.raises(ValueError):
            _record(bt, [(0.2, 0.60), (0.3, 0.22)], late)
    assert _rows(bt) == []
    odds = to.ladder_odds("CPI m/m", CPI, "0.3%")
    assert to.record_odds(None, "CPI m/m", CPI_RELEASE, odds, "0.3%", NOW, dry_run=True) == "written"


def test_the_store_refuses_bad_odds_and_a_call_posing_as_odds():
    bt = bs.get_connection(":memory:")
    good = dict(p_higher=0.2, p_in_line=0.4, p_lower=0.4, p_status="full")
    for bad in (dict(good, p_status="half"), dict(good, p_lower=None), dict(good, p_higher=1.2, p_lower=-0.6),
                dict(good, p_lower=0.1), dict(good, p_status="one_sided"),
                dict(p_higher=None, p_in_line=0.4, p_lower=None, p_status="one_sided")):
        with pytest.raises(ValueError):
            bs.record_tier1_odds(bt, "CPI m/m", CPI_RELEASE, "v", logged_at_utc=NOW, **bad)
    with pytest.raises(ValueError):
        bs.record_tier1_prediction(bt, "CPI m/m", "XAUUSD", CPI_RELEASE, "v", "Likely", TIER1_ODDS_SOURCE, "bullish",
                                   logged_at_utc=NOW)
    assert _rows(bt) == []


def test_schema_migration_is_additive_idempotent_and_leaves_old_rows_alone(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE tier1_predictions (id INTEGER PRIMARY KEY AUTOINCREMENT, event_title TEXT NOT NULL, "
                "instrument TEXT NOT NULL, event_time_utc TEXT NOT NULL, value TEXT NOT NULL, confidence TEXT NOT NULL, "
                "source TEXT NOT NULL, predicted_direction TEXT NOT NULL, logged_at_utc TEXT NOT NULL)")
    old.execute("INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, confidence, source, "
                "predicted_direction, logged_at_utc) VALUES ('CPI m/m','XAUUSD',?,'v','Likely','s','bullish',?)",
                (CPI_RELEASE.isoformat(), NOW.isoformat()))
    old.commit()
    old.row_factory = sqlite3.Row
    # A reader on a not yet migrated file sees no odds, it does not crash.
    assert bs.get_latest_tier1_odds_bulk(old, ["CPI m/m"]) == {}
    old.close()
    for _ in range(2):
        bs._schema_ready_paths.discard(str(path.resolve()))
        conn = bs.get_connection(path)
        (row,) = _rows(conn)
        assert (row["value"], row["predicted_direction"]) == ("v", "bullish")
        assert [row[c] for c in ("p_higher", "p_in_line", "p_lower", "p_source", "p_status")] == [None] * 5
        conn.close()


# --- readers: an odds row never counts as a call -------------------------------------------------------

def _call(bt, title="CPI m/m", release=CPI_RELEASE, symbol="XAUUSD", direction="bearish", source="LLM research",
          value="v", when=NOW) -> int:
    return bs.record_tier1_prediction(bt, title, symbol, release, value, "Likely", source, direction, logged_at_utc=when)


def _plant_odds_under_a_symbol(bt, title, release, symbol="XAUUSD", when=NOW + dt.timedelta(hours=2)) -> None:
    """The worst case the source filter must survive: an odds row stored under a real instrument, newer than the call."""
    bt.execute("INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, confidence, source, "
               "predicted_direction, logged_at_utc, p_higher, p_source, p_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (title, symbol, release.isoformat(), "Kalshi X odds vs forecast 0.3%: higher 28%, in line or lower 72%",
                "Guessing", TIER1_ODDS_SOURCE, "neutral", when.isoformat(), 0.28, "kalshi_ladder", "one_sided"))
    bt.commit()


def test_call_of_record_ignores_newer_odds_rows():
    bt = bs.get_connection(":memory:")
    assert bs.get_latest_tier1_prediction_for_occurrence(bt, "CPI m/m", "XAUUSD", CPI_RELEASE) is None
    _plant_odds_under_a_symbol(bt, "CPI m/m", CPI_RELEASE)
    assert bs.get_latest_tier1_prediction_for_occurrence(bt, "CPI m/m", "XAUUSD", CPI_RELEASE) is None
    assert bs.get_latest_tier1_predictions_bulk(bt, ["CPI m/m"], ["XAUUSD"]) == {}
    call_id = _call(bt)
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], NOW + dt.timedelta(hours=3))
    assert bs.get_latest_tier1_prediction_for_occurrence(bt, "CPI m/m", "XAUUSD", CPI_RELEASE).id == call_id
    key = ("CPI m/m", "XAUUSD", CPI_RELEASE.isoformat())
    assert bs.get_latest_tier1_predictions_bulk(bt, ["CPI m/m"], ["XAUUSD"])[key].id == call_id
    check = bs.record_tier1_late_check(bt, "CPI m/m", "XAUUSD", CPI_RELEASE, "v2", "Likely", "bearish", "s",
                                       "release_within_24h", checked_at_utc=NOW + dt.timedelta(hours=4))
    assert check and bs.get_tier1_late_checks_for_occurrence(
        bt, "CPI m/m", "XAUUSD", CPI_RELEASE)[0].call_of_record_id == call_id


def test_latest_odds_readers_return_the_newest_pre_release_row():
    bt = bs.get_connection(":memory:")
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], NOW)
    _record(bt, [(0.2, 0.40), (0.3, 0.10)], NOW + dt.timedelta(hours=1))
    late = CPI_RELEASE + dt.timedelta(minutes=5)
    bt.execute("INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, confidence, source, "
               "predicted_direction, logged_at_utc, p_higher, p_source, p_status) "
               "VALUES ('CPI m/m','*',?,'hindsight','Guessing',?,'neutral',?,0.99,'kalshi_ladder','one_sided')",
               (CPI_RELEASE.isoformat(), TIER1_ODDS_SOURCE, late.isoformat()))
    bt.commit()
    one = bs.get_latest_tier1_odds(bt, "CPI m/m", CPI_RELEASE)
    assert one.p_higher == pytest.approx(0.10) and one.p_status == "full"
    assert bs.get_latest_tier1_odds_bulk(bt, ["CPI m/m"])[("CPI m/m", CPI_RELEASE.isoformat())].id == one.id
    assert bs.get_latest_tier1_odds(bt, "CPI m/m", CPI_RELEASE + dt.timedelta(days=30)) is None


def test_an_odds_row_never_blocks_the_research_call():
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    ws.add_tracked_symbol(dash, "XAUUSD")
    title, release = "GDP q/q", dt.datetime(2026, 12, 12, 13, 30, tzinfo=UTC)
    _event(dash, title, release, "2.0%", None)
    _plant_odds_under_a_symbol(bt, title, release)
    (event,) = tier1_research.build_plan(dash, bt, NOW, 8)
    assert event["instruments"]["XAUUSD"] == {"status": "needs_call"}


def test_odds_source_displays_as_market_implied():
    assert tier1_row_tier(TIER1_ODDS_SOURCE, "x", "CPI m/m") == TIER1_MARKET_IMPLIED


# --- dashboard payload ----------------------------------------------------------------------------------

def _event(dash, title, when, forecast, actual):
    dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (title, when.isoformat(), forecast, None, actual, None, when.isoformat(), when.isoformat(), "t", "High", "USD"))
    dash.commit()


def test_odds_payload_words_and_lean():
    bt = bs.get_connection(":memory:")
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], NOW)
    payload = tv.odds_payload(bs.get_latest_tier1_odds(bt, "CPI m/m", CPI_RELEASE))
    assert payload == {
        "forecast_text": "0.3%", "forecast_changed": False,
        "p_higher": pytest.approx(0.22), "p_in_line": pytest.approx(0.38),
        "p_lower": pytest.approx(0.40), "status": "full", "lean": None, "wording": "hot_cool", "odds_only": False,
        "read_at_utc": NOW.isoformat()}
    _record(bt, [(0.2, 0.90), (0.3, 0.80)], NOW + dt.timedelta(hours=1))
    assert tv.odds_payload(bs.get_latest_tier1_odds(bt, "CPI m/m", CPI_RELEASE))["lean"] == "higher"
    # Unemployment Rate: odds only, never a direction, however lopsided the market is.
    _record(bt, [(4.1, 0.95), (4.2, 0.90)], NOW, "4.2%", "Unemployment Rate")
    u3 = tv.odds_payload(bs.get_latest_tier1_odds(bt, "Unemployment Rate", CPI_RELEASE))
    assert u3["lean"] is None and u3["odds_only"] is True and u3["wording"] == "above_at_below"
    _record(bt, [(90000, 0.61), (100000, 0.51)], NOW, "92K", "Non-Farm Employment Change")
    nfp = tv.odds_payload(bs.get_latest_tier1_odds(bt, "Non-Farm Employment Change", CPI_RELEASE))
    assert nfp["wording"] == "above_below" and nfp["lean"] == "higher"
    assert tv.odds_payload(None) is None


def test_odds_payload_says_when_the_forecast_was_revised_after_the_read():
    bt = bs.get_connection(":memory:")
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], NOW)
    row = bs.get_latest_tier1_odds(bt, "CPI m/m", CPI_RELEASE)
    assert tv.odds_payload(row, "0.4%")["forecast_changed"] is True
    assert tv.odds_payload(row, "0.30%")["forecast_changed"] is False   # same number, other text
    assert tv.odds_payload(row, None)["forecast_changed"] is False      # nothing to compare with


# --- Stats: the odds' own line --------------------------------------------------------------------------

@pytest.fixture
def conns():
    return ws.get_connection(":memory:"), bs.get_connection(":memory:")


def _t(day):
    return dt.datetime(2026, 1, 1, 13, 30, tzinfo=UTC) + dt.timedelta(days=day)


def test_odds_are_graded_by_brier_against_prior_outcomes_only(conns):
    dash, bt = conns
    _event(dash, "CPI m/m", _t(0), "0.3%", "0.4%")       # hotter
    _event(dash, "CPI m/m", _t(30), "0.3%", "0.3%")      # in line
    release = _t(60)
    _event(dash, "CPI m/m", release, "0.3%", "0.2%")     # cooler
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], release - dt.timedelta(hours=8), release=release)
    row = svc.build_rows(dash, bt)[-1]
    assert row.odds.outcome == -1 and row.odds.ungraded is None
    assert row.odds.brier == pytest.approx(0.22 ** 2 + 0.38 ** 2 + 0.60 ** 2)
    # One hotter + one in line before it, plus one each: 2/5, 2/5, 1/5. Its own result is not in its base rate.
    assert row.odds.base_brier == pytest.approx(0.4 ** 2 + 0.4 ** 2 + 0.8 ** 2)


def test_odds_leave_every_graded_number_unchanged(conns):
    dash, bt = conns
    for i in range(3):
        _event(dash, "CPI m/m", _t(30 * i), "0.3%", "0.4%")
        bs.record_nowcast_snapshot(bt, "CPI m/m", _t(30 * i), 0.45, _t(30 * i) - dt.timedelta(hours=48), "c", "live")
        _event(dash, "PPI m/m", _t(30 * i + 2), "0.3%", "0.4%")
        _call(bt, "PPI m/m", _t(30 * i + 2), when=_t(30 * i), source=TIER1_MARKET_IMPLIED_SOURCE,
              value="Kalshi KXUSPPI-X implied median 0.4100 vs forecast 0.3%: hotter than forecast (3 liquid strikes, x)")
    before = svc.build_rows(dash, bt)
    for i in range(3):
        for title, day in (("CPI m/m", 30 * i), ("PPI m/m", 30 * i + 2)):
            when = _t(day) - dt.timedelta(hours=1)
            _record(bt, [(0.2, 0.60), (0.3, 0.22)], when, title=title, release=_t(day))
            _plant_odds_under_a_symbol(bt, title, _t(day), when=when)
    after = svc.build_rows(dash, bt)
    fields = ("status", "tier1_tracked", "tier1", "news", "combined", "detail", "agreement", "tier1_tier", "news_call")
    assert [[getattr(r, f) for f in fields] for r in after] == [[getattr(r, f) for f in fields] for r in before]
    score_before, score_after = svc.build_scoreboard(before), svc.build_scoreboard(after)
    assert score_after["methods"] == score_before["methods"] and score_after["methods"]["tier1"]["scored"] == 6
    assert score_after["in_line_baseline"] == score_before["in_line_baseline"]


def test_one_sided_stale_forecast_and_unemployment_odds_are_not_graded(conns):
    dash, bt = conns
    _event(dash, "PPI m/m", _t(0), "-0.1%", "0.1%")
    to.record_odds(bt, "PPI m/m", _t(0), to.ladder_odds("PPI m/m", _ladder("K", [(-0.1, 0.28), (0.0, 0.1)]), "-0.1%"),
                   "-0.1%", _t(-1))
    _event(dash, "CPI m/m", _t(1), "0.2%", "0.3%")
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], _t(0), "0.3%", release=_t(1))           # forecast revised afterwards
    _event(dash, "Unemployment Rate", _t(2), "4.2%", "4.3%")
    _record(bt, [(4.1, 0.7), (4.2, 0.3)], _t(0), "4.2%", "Unemployment Rate", _t(2))
    _event(dash, "CPI m/m", _t(400), "0.3%", None)
    _record(bt, [(0.2, 0.60), (0.3, 0.22)], _t(399), release=_t(400))               # not printed yet
    rows = svc.build_rows(dash, bt)
    assert [r.odds.ungraded for r in rows] == ["one_sided", "forecast_changed", "odds_only", "pending"]
    assert all(r.odds.brier is None for r in rows)
    unemployment = rows[2]
    assert unemployment.tier1 is None and unemployment.combined is None and unemployment.tier1_tracked is False
    board = svc.build_scoreboard(rows)["odds"]
    assert board == {"prints": 0, "brier": None, "base_brier": None, "shown": False, "one_sided": 1,
                     "forecast_changed": 1, "min_prints": 20}


def test_odds_score_is_hidden_under_20_prints_and_shown_at_20(conns):
    dash, bt = conns
    for i in range(20):
        release = _t(i)
        _event(dash, "CPI m/m", release, "0.3%", "0.4%")
        _record(bt, [(0.2, 0.60), (0.3, 0.22)], release - dt.timedelta(hours=8), release=release)
    rows = svc.build_rows(dash, bt)
    few = svc.build_odds_score(rows[:19])
    assert few["prints"] == 19 and few["shown"] is False and few["brier"] is None and few["base_brier"] is None
    full = svc.build_odds_score(rows)
    assert full["prints"] == 20 and full["shown"] is True
    assert full["brier"] == pytest.approx(0.78 ** 2 + 0.38 ** 2 + 0.40 ** 2)
    assert full["base_brier"] == pytest.approx(sum(r.odds.base_brier for r in rows) / 20)


def test_predictions_payload_shows_odds_beside_an_unchanged_call(tmp_path):
    release = dt.datetime.now(UTC).replace(microsecond=0) + dt.timedelta(days=1)
    dash_path, bt_path = tmp_path / "dash.db", tmp_path / "bt.db"
    with patch.object(ws, "DB_PATH", dash_path), patch.object(bs, "DB_PATH", bt_path):
        dash = ws.get_connection(dash_path)
        ws.add_tracked_symbol(dash, "XAUUSD")
        dash.close()
        _seed_calendar(dash_path, [
            EconomicEvent(title=title, country="USD", impact="High", event_time_utc=release, forecast=forecast,
                          previous="0.1%", actual=None)
            for title, forecast in (("CPI m/m", "0.3%"), ("PPI m/m", "-0.1%"), ("Unemployment Rate", "4.2%"))])
        bt = bs.get_connection(bt_path)
        logged = release - dt.timedelta(hours=30)
        _call(bt, "CPI m/m", release, when=logged)
        bs.record_prediction(bt, "CPI m/m", "XAUUSD", release, 0.7, "bullish", 0.5, 9, False, scored_at_utc=logged)
        client = webapp_app.app.test_client()

        def by_title() -> dict:
            (entry,) = client.get("/api/predictions").get_json()["predictions"]
            return {e["event_title"]: e for e in entry["events"]}

        before = by_title()["CPI m/m"]
        assert before["tier1_odds"] is None and before["tier1_sentiment_conflict"] is not None
        later = logged + dt.timedelta(hours=1)
        _record(bt, [(0.2, 0.60), (0.3, 0.22)], later, release=release)
        _record(bt, [(-0.1, 0.28), (0.0, 0.1)], later, "-0.1%", "PPI m/m", release)
        _record(bt, [(4.1, 0.7), (4.2, 0.3)], later, "4.2%", "Unemployment Rate", release)
        bt.close()
        after = by_title()
    assert after["CPI m/m"]["tier1_odds"]["p_in_line"] == pytest.approx(0.38)
    assert {k: v for k, v in after["CPI m/m"].items() if k != "tier1_odds"} == {
        k: v for k, v in before.items() if k != "tier1_odds"}
    # No call was made for PPI: the odds never turn into one.
    assert after["PPI m/m"]["tier1_prediction"] is None and after["PPI m/m"]["tier1_odds"]["status"] == "one_sided"
    assert after["Unemployment Rate"]["tier1_prediction"] is None
    assert after["Unemployment Rate"]["tier1_odds"]["odds_only"] is True


def test_scoreboard_route_serves_the_event_and_the_pooled_odds_line(conns, monkeypatch):
    dash, bt = conns
    for i in range(20):
        title = "CPI m/m" if i % 2 else "Core CPI m/m"
        _event(dash, title, _t(i), "0.3%", "0.4%")
        _record(bt, [(0.2, 0.60), (0.3, 0.22)], _t(i) - dt.timedelta(hours=8), title=title, release=_t(i))
    monkeypatch.setattr(webapp_app, "_stats_connections", lambda: (dash, bt))
    client = webapp_app.app.test_client()
    data = client.get("/api/stats/scoreboard?event=CPI%20m/m").get_json()
    assert (data["odds"]["prints"], data["odds"]["shown"], data["odds"]["brier"]) == (10, False, None)
    assert (data["odds_all"]["prints"], data["odds_all"]["shown"]) == (20, True)
    assert data["odds_all"]["brier"] == pytest.approx(0.78 ** 2 + 0.38 ** 2 + 0.40 ** 2)
    row = client.get("/api/stats/events?event=CPI%20m/m").get_json()["rows"][0]
    assert row["odds"] == {"p_higher": pytest.approx(0.22), "p_in_line": pytest.approx(0.38),
                           "p_lower": pytest.approx(0.40), "status": "full", "forecast_text": "0.3%",
                           "read_at_utc": (_t(1) - dt.timedelta(hours=8)).isoformat(), "ungraded": None}


def test_history_badge_and_conflict_ignore_odds(tmp_path):
    from webapp.history import build_print_call_history
    release = dt.datetime.now(UTC).replace(microsecond=0) - dt.timedelta(days=2)
    dash_path, bt_path = tmp_path / "dash.db", tmp_path / "bt.db"
    with patch.object(ws, "DB_PATH", dash_path), patch.object(bs, "DB_PATH", bt_path):
        dash, bt = ws.get_connection(dash_path), bs.get_connection(bt_path)
        ws.add_tracked_symbol(dash, "XAUUSD")
        for title in ("CPI m/m", "PPI m/m"):            # PPI: odds only, no call was ever made
            ws.upsert_event_history(dash, EconomicEvent(
                title=title, country="USD", impact="High", event_time_utc=release, forecast="0.3%", previous="0.1%",
                actual="0.4%"), "higher", now=release)
            bs.record_prediction(bt, title, "XAUUSD", release, 0.7, "bullish", 0.5, 9, False,
                                 scored_at_utc=release - dt.timedelta(hours=9))
        _call(bt, "CPI m/m", release, when=release - dt.timedelta(hours=30))
        before = build_print_call_history()
        assert {r.event_title: r.tier1_conflict is not None for r in before} == {"CPI m/m": True, "PPI m/m": False}
        for title in ("CPI m/m", "PPI m/m"):
            _record(bt, [(0.2, 0.60), (0.3, 0.22)], release - dt.timedelta(hours=8), title=title, release=release)
            _plant_odds_under_a_symbol(bt, title, release, when=release - dt.timedelta(hours=1))
        assert build_print_call_history() == before
        dash.close()
        bt.close()


def test_a_broken_odds_lookup_never_takes_down_the_dashboard(monkeypatch):
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")

    def boom(*a, **kw):
        raise RuntimeError("odds")

    monkeypatch.setattr(predictions_service, "get_latest_tier1_odds_bulk", boom)
    assert predictions_service._tier1_odds_by_occurrence(bt, ["CPI m/m"]) == {}
    dash.close()
