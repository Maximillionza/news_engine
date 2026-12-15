"""
Tests for scripts/capture_tier1.py (B12 T10): the Windows Tier 1 task runs the Cleveland formula phase, then the
Kalshi market-implied phase. No network: both fetchers are injected; databases live under tmp_path.
"""
import datetime as dt

from data_layer.kalshi_feed import KalshiFetchError, KalshiLadder, KalshiStrike
from data_layer.tier1_events import (
    TIER1_FORMULA_SOURCE, TIER1_MARKET_IMPLIED, TIER1_MARKET_IMPLIED_SOURCE, TIER1_ODDS_SOURCE, tier1_titles,
)
from scoring import backtest_store as bs
from scripts import capture_tier1 as ct
from scripts import tier1_research
from tests.test_capture_nowcast_from_cleveland import PCE_MONTH
from tests.test_tier1_market import GDP, PAYROLLS, RETAIL
from webapp import stats_service as svc
from webapp import store as ws
from webapp.tier1_market import MARKET_SERIES

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 28, 5, 0, tzinfo=UTC)
PCE_RELEASE = dt.datetime(2026, 10, 29, 12, 30, tzinfo=UTC)
GDP_RELEASE = dt.datetime(2026, 10, 29, 12, 30, tzinfo=UTC)
NFP_RELEASE = dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC)
RETAIL_RELEASE = dt.datetime(2026, 11, 17, 13, 30, tzinfo=UTC)
FED_RELEASE = dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC)
# Live-shaped KXFED-26DEC: a priced hike (P(>4.00) = 0.81, P(>4.25) = 0.085) -> discrete median 4.25.
FED = KalshiLadder("KXFED-26DEC", tuple(KalshiStrike(s, p, p, 500.0) for s, p in
                                        ((3.75, 0.975), (4.0, 0.81), (4.25, 0.085), (4.5, 0.03))))
LADDERS = {"KXGDP": GDP, "KXPAYROLLS": PAYROLLS, "KXUSRETAIL": RETAIL, "KXFED": FED}


def _event(dash, title, when, forecast):
    dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (title, when.isoformat(), forecast, None, None, None, when.isoformat(), when.isoformat(), "t", "High", "USD"))
    dash.commit()


def _setup(tmp_path, events):
    """Returns (dash_path, bt_path); XAUUSD and US30 tracked; events = [(title, release, forecast)]."""
    dash_path, bt_path = tmp_path / "dash.db", tmp_path / "bt.db"
    dash = ws.get_connection(str(dash_path))
    for symbol in ("XAUUSD", "US30"):
        ws.add_tracked_symbol(dash, symbol)
    for title, when, forecast in events:
        _event(dash, title, when, forecast)
    dash.close()
    return dash_path, bt_path


def _args(paths, *extra, window="192"):
    return [*extra, "--window-hours", window, "--dash-db", str(paths[0]), "--bt-db", str(paths[1])]


def _ladder_fetch(calls=None):
    def fetch(series_ticker, ticketing, release):
        if calls is not None:
            calls.append((series_ticker, ticketing, release))
        return LADDERS.get(series_ticker)
    return fetch


def _cleveland(key):
    return PCE_MONTH


def _rows(bt_path, title=None, odds=False):
    """The call rows, or with odds=True the display-only odds rows."""
    conn = bs.get_connection(bt_path)
    try:
        sql, params = f"SELECT * FROM tier1_predictions WHERE source {'=' if odds else '!='} ?", [TIER1_ODDS_SOURCE]
        if title is not None:
            sql, params = sql + " AND event_title = ?", [*params, title]
        return conn.execute(sql + " ORDER BY instrument, id", params).fetchall()
    finally:
        conn.close()


def test_market_series_cover_exactly_the_market_implied_titles():
    assert set(MARKET_SERIES) == set(tier1_titles(TIER1_MARKET_IMPLIED))


def test_dry_run_lists_both_tiers_and_creates_no_bt_db(tmp_path, capsys):
    # NFP 2026-11-06 13:30Z is 224.5 h after NOW, so this run uses the 240 h ceiling (192 h would leave it out).
    paths = _setup(tmp_path, [("Core PCE Price Index m/m", PCE_RELEASE, "0.3%"),
                              ("Advance GDP q/q", GDP_RELEASE, "3.4%"),
                              ("Non-Farm Employment Change", NFP_RELEASE, "50K")])
    calls: list = []
    code = ct.main(_args(paths, "--dry-run", window="240"), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(calls), now=NOW)
    out = capsys.readouterr().out
    assert code == 0
    assert "TIER1 Core PCE Price Index m/m XAUUSD: neutral (would write)" in out
    assert "TIER1 [market-implied] Advance GDP q/q XAUUSD: bullish (would write)" in out
    assert "TIER1 [market-implied] Non-Farm Employment Change XAUUSD: bearish (would write)" in out
    assert "MARKET CALL Advance GDP q/q release 2026-10-29T12:30:00+00:00: implied 3.12353 (cooler than forecast)" in out
    assert "MARKET CALL Non-Farm Employment Change release 2026-11-06T13:30:00+00:00: implied 70.5 (hotter than forecast)" in out
    assert not paths[1].exists()
    assert sorted(c[:2] for c in calls) == [("KXGDP", "release_date"), ("KXPAYROLLS", "reference_month")]


def test_live_run_writes_market_implied_rows_and_a_rerun_is_unchanged(tmp_path, capsys):
    paths = _setup(tmp_path, [("Advance GDP q/q", GDP_RELEASE, "3.4%")])
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=NOW) == 0
    rows = _rows(paths[1])
    assert [(r["instrument"], r["predicted_direction"], r["source"], r["confidence"]) for r in rows] == [
        ("US30", "bullish", TIER1_MARKET_IMPLIED_SOURCE, "Likely"),
        ("XAUUSD", "bullish", TIER1_MARKET_IMPLIED_SOURCE, "Likely")]
    assert rows[0]["value"].startswith("Kalshi KXGDP-26OCT30 implied median 3.1235 vs forecast 3.4%: cooler")
    capsys.readouterr()
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(),
                   now=NOW + dt.timedelta(hours=1)) == 0
    assert "TIER1 [market-implied] Advance GDP q/q XAUUSD: bullish (unchanged)" in capsys.readouterr().out
    assert len(_rows(paths[1])) == 2


def test_market_phase_runs_when_cleveland_fetch_fails(tmp_path, capsys):
    paths = _setup(tmp_path, [("Core PCE Price Index m/m", PCE_RELEASE, "0.3%"),
                              ("Advance GDP q/q", GDP_RELEASE, "3.4%")])

    def down(key):
        raise ConnectionError("clevelandfed.org unreachable")

    code = ct.main(_args(paths), cleveland_fetch=down, ladder_fetch=_ladder_fetch(), now=NOW)
    captured = capsys.readouterr()
    assert code == 1
    assert "Cleveland" in captured.err and "unreachable" in captured.err
    assert [r["event_title"] for r in _rows(paths[1])] == ["Advance GDP q/q", "Advance GDP q/q"]
    assert "TIER1 [market-implied] Advance GDP q/q XAUUSD: bullish (written)" in captured.out


def test_kalshi_fetch_error_is_a_skip_exit_2(tmp_path, capsys):
    paths = _setup(tmp_path, [("Advance GDP q/q", GDP_RELEASE, "3.4%")])

    def broken(series_ticker, ticketing, release):
        raise KalshiFetchError("KXGDP (release_date) ladder read failed: 503")

    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=broken, now=NOW) == 2
    out = capsys.readouterr().out
    assert "SKIPPED Advance GDP q/q release 2026-10-29T12:30:00+00:00:" in out and "503" in out
    assert _rows(paths[1]) == []


def test_run_market_no_call_writes_nothing_and_exits_0(tmp_path, capsys):
    paths = _setup(tmp_path, [("Retail Sales m/m", RETAIL_RELEASE, "0.4%")])
    now = dt.datetime(2026, 11, 10, 5, 0, tzinfo=UTC)
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=now) == 0
    out = capsys.readouterr().out
    assert ("MARKET NO CALL Retail Sales m/m release 2026-11-17T13:30:00+00:00: "
            "no 50% crossing among liquid strikes") in out
    assert _rows(paths[1]) == []


def test_no_open_event_is_a_no_call_not_a_skip(tmp_path, capsys):
    paths = _setup(tmp_path, [("ISM Manufacturing PMI", dt.datetime(2026, 11, 2, 15, 0, tzinfo=UTC), "52.0")])
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=NOW) == 0
    assert "MARKET NO CALL ISM Manufacturing PMI" in capsys.readouterr().out
    assert _rows(paths[1]) == []


def test_missing_forecast_is_pending_and_a_skip_inside_24h(tmp_path, capsys):
    paths = _setup(tmp_path, [("Advance GDP q/q", GDP_RELEASE, None)])
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=NOW) == 0
    assert "TIER1 PENDING Advance GDP q/q release 2026-10-29T12:30:00+00:00: no readable forecast yet" in (
        capsys.readouterr().out)
    eve = GDP_RELEASE - dt.timedelta(hours=6)
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=eve) == 2
    assert "SKIPPED Advance GDP q/q" in capsys.readouterr().out
    assert _rows(paths[1]) == []


def test_capture_never_writes_a_past_release(tmp_path, capsys):
    paths = _setup(tmp_path, [("Advance GDP q/q", GDP_RELEASE, "3.4%")])
    calls: list = []
    after = GDP_RELEASE + dt.timedelta(minutes=1)
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(calls), now=after) == 0
    assert calls == [] and _rows(paths[1]) == []
    assert "No market-implied release within 192 hours" in capsys.readouterr().out


def test_fed_funds_has_one_producer(tmp_path, capsys):
    paths = _setup(tmp_path, [("Federal Funds Rate", FED_RELEASE, "4.00%")])
    now = dt.datetime(2026, 12, 2, 5, 0, tzinfo=UTC)
    refused = tier1_research.main(
        ["record-call", "--dash-db", str(paths[0]), "--bt-db", str(paths[1]), "--event", "Federal Funds Rate",
         "--release", FED_RELEASE.isoformat(), "--instrument", "XAUUSD", "--value", "FedWatch: hike priced",
         "--confidence", "Likely", "--source", "CME FedWatch", "--direction", "bearish"], now=now)
    assert refused == 2
    assert ("'Federal Funds Rate' is a market-implied event: the Kalshi capture (capture_tier1.py) writes its "
            "call, do not log one by hand") in capsys.readouterr().err
    assert _rows(paths[1]) == []

    # An older FedWatch row from the research task (pre-B12) and a newer Kalshi row: the Kalshi row is the call.
    conn = bs.get_connection(paths[1])
    try:
        bs.record_tier1_prediction(conn, "Federal Funds Rate", "XAUUSD", FED_RELEASE,
                                   "CME FedWatch (via FXStreet): ~85% hike priced", "Likely", "https://fxstreet.com/x",
                                   "bearish", logged_at_utc=now - dt.timedelta(days=2))
    finally:
        conn.close()
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=now) == 0
    out = capsys.readouterr().out
    assert "MARKET CALL Federal Funds Rate release 2026-12-09T19:00:00+00:00: implied 4.25 (hotter than forecast)" in out
    dash, bt = ws.get_connection(str(paths[0])), bs.get_connection(paths[1])
    try:
        row = svc.build_rows(dash, bt, event_title="Federal Funds Rate")[-1]
    finally:
        dash.close()
        bt.close()
    assert row.tier1_tier == "market_implied"
    assert row.detail.hand_logged["source"] == "Kalshi market-implied"
    # B12 review: Federal Funds Rate is outside the shared surprise map; the Kalshi row's own sign still gives
    # it a side (implied 4.25 vs forecast 4.00% = hotter = +1), so it is scored once the actual lands.
    assert row.tier1.side == 1


# --- FIX Task 6: forecast-change refresh and unconfirmed releases --------------------------------------

def _set_forecast(paths, title, forecast):
    dash = ws.get_connection(str(paths[0]))
    try:
        dash.execute("UPDATE event_history SET forecast = ? WHERE event_title = ?", (forecast, title))
        dash.commit()
    finally:
        dash.close()


def test_daily_run_refreshes_market_row_when_forecast_changed(tmp_path, capsys):
    paths = _setup(tmp_path, [("Non-Farm Employment Change", NFP_RELEASE, "63K")])
    day1 = dt.datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=day1) == 0
    assert len(_rows(paths[1])) == 2 and all("vs forecast 63K" in r["value"] for r in _rows(paths[1]))
    _set_forecast(paths, "Non-Farm Employment Change", "65K")
    day2 = dt.datetime(2026, 11, 3, 5, 0, tzinfo=UTC)                     # release 80.5 h out: beyond the 48 h window
    calls: list = []
    assert ct.main(_args(paths, window="48"), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(calls),
                   now=day2) == 0
    rows = _rows(paths[1])
    assert len(rows) == 4 and len(calls) == 1
    assert sorted(("65K" in r["value"]) for r in rows) == [False, False, True, True]   # old rows intact, one new each
    bt = bs.get_connection(paths[1])
    try:
        latest = bs.get_latest_tier1_prediction_for_occurrence(bt, "Non-Farm Employment Change", "XAUUSD", NFP_RELEASE)
    finally:
        bt.close()
    assert "vs forecast 65K" in latest.value
    capsys.readouterr()
    assert ct.main(_args(paths, window="48"), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(),
                   now=day2 + dt.timedelta(hours=1)) == 0
    assert len(_rows(paths[1])) == 4                                      # second run writes 0


def test_unchanged_forecast_beyond_window_is_not_read(tmp_path):
    paths = _setup(tmp_path, [("Non-Farm Employment Change", NFP_RELEASE, "63K")])
    day1 = dt.datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=day1)
    calls: list = []
    ct.main(_args(paths, window="48"), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(calls),
            now=dt.datetime(2026, 11, 3, 5, 0, tzinfo=UTC))
    assert calls == [] and len(_rows(paths[1])) == 2


def test_market_phase_unconfirmed_no_forecast_is_pending(tmp_path, capsys):
    paths = _setup(tmp_path, [])
    dash = ws.get_connection(str(paths[0]))
    ws.upsert_macro_calendar_event(dash, "Non-Farm Employment Change", "2026-11-06", "2026-11-06T12:30:00+00:00",
                                   "history_derived", NOW)
    dash.close()
    calls: list = []
    now = dt.datetime(2026, 11, 5, 5, 0, tzinfo=UTC)                      # 32.5 h out
    assert ct.main(_args(paths, window="48"), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(calls),
                   now=now) == 0
    out = capsys.readouterr().out
    assert ("TIER1 PENDING Non-Farm Employment Change release 2026-11-06T13:30:00+00:00 (UNCONFIRMED date): "
            "no readable forecast yet") in out
    eve = dt.datetime(2026, 11, 6, 5, 0, tzinfo=UTC)                      # 8.5 h out: too late for tomorrow's run
    assert ct.main(_args(paths, window="48"), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(calls),
                   now=eve) == 2
    assert "SKIPPED Non-Farm Employment Change" in capsys.readouterr().out
    assert calls == [] and _rows(paths[1]) == []


def test_a_release_captured_before_the_half_step_fix_is_not_flipped_mid_release(tmp_path, capsys):
    paths = _setup(tmp_path, [("Advance GDP q/q", GDP_RELEASE, "3.2%")])
    # As the old code stored it: cooler at 3.0735. The corrected median (3.1235) would be in line.
    conn = bs.get_connection(paths[1])
    try:
        for symbol in ("XAUUSD", "US30"):
            bs.record_tier1_prediction(
                conn, "Advance GDP q/q", symbol, GDP_RELEASE,
                "Kalshi KXGDP-26OCT30 implied median 3.0735 vs forecast 3.2%: cooler than forecast "
                "(4 liquid strikes, read 2026-10-27 07:00 SAST)", "Likely", TIER1_MARKET_IMPLIED_SOURCE, "bullish",
                logged_at_utc=NOW - dt.timedelta(days=1))
    finally:
        conn.close()
    before = [tuple(r) for r in _rows(paths[1])]
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=NOW) == 0
    assert "Advance GDP q/q XAUUSD: bullish (unchanged)" in capsys.readouterr().out
    assert [tuple(r)[:len(before[0])] for r in _rows(paths[1])] == before


# --- display-only odds (2026-12-15) ---------------------------------------------------------------------

CPI_RELEASE = dt.datetime(2026, 11, 10, 13, 30, tzinfo=UTC)
CPI_NOW = dt.datetime(2026, 11, 9, 5, 0, tzinfo=UTC)


def _mids(ticker, points):
    return KalshiLadder(ticker, tuple(KalshiStrike(float(s), p, p, 100.0) for s, p in points))


ODDS_LADDERS = {"KXCPI": _mids("KXCPI-26OCT", [(0.1, 0.95), (0.2, 0.60), (0.3, 0.22), (0.4, 0.05)]),
                "KXU3": _mids("KXU3-26OCT", [(4.1, 0.80), (4.2, 0.45), (4.3, 0.15)]),
                "KXUSPPI": _mids("KXUSPPI-26NOV13", [(-0.1, 0.28), (0.0, 0.10), (0.1, 0.03)])}


def _odds_fetch(calls=None, ladders=ODDS_LADDERS):
    def fetch(series_ticker, ticketing, release):
        if calls is not None:
            calls.append((series_ticker, ticketing))
        return ladders.get(series_ticker)
    return fetch


def _no_cleveland(key):
    raise ConnectionError("not needed here")


def test_odds_phase_stores_cpi_and_unemployment_odds_without_any_call(tmp_path, capsys):
    paths = _setup(tmp_path, [("CPI m/m", CPI_RELEASE, "0.3%"), ("CPI y/y", CPI_RELEASE, "3.1%"),
                              ("Unemployment Rate", CPI_RELEASE, "4.2%")])
    calls: list = []
    ct.main(_args(paths, window="48"), cleveland_fetch=_no_cleveland, ladder_fetch=_odds_fetch(calls), now=CPI_NOW)
    assert sorted(calls) == [("KXCPI", "reference_month"), ("KXU3", "reference_month")]
    assert _rows(paths[1]) == []
    odds = {r["event_title"]: r for r in _rows(paths[1], odds=True)}
    assert set(odds) == {"CPI m/m", "Unemployment Rate"}
    assert all(r["predicted_direction"] == "neutral" and r["p_status"] == "full" for r in odds.values())
    out = capsys.readouterr().out
    assert "ODDS CPI m/m release 2026-11-10T13:30:00+00:00: Kalshi KXCPI-26OCT odds vs forecast 0.3%:" in out
    ct.main(_args(paths, window="48"), cleveland_fetch=_no_cleveland, ladder_fetch=_odds_fetch(),
            now=CPI_NOW + dt.timedelta(hours=1))
    assert "(unchanged)" in capsys.readouterr().out and len(_rows(paths[1], odds=True)) == 2


def test_one_sided_market_ladder_is_still_a_no_call_with_odds(tmp_path, capsys):
    release = dt.datetime(2026, 11, 13, 13, 30, tzinfo=UTC)
    paths = _setup(tmp_path, [("PPI m/m", release, "-0.1%")])
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_odds_fetch(), now=CPI_NOW) == 0
    out = capsys.readouterr().out
    assert "MARKET NO CALL PPI m/m release 2026-11-13T13:30:00+00:00: no 50% crossing among liquid strikes" in out
    assert _rows(paths[1]) == []
    (row,) = _rows(paths[1], odds=True)
    assert row["p_status"] == "one_sided" and row["p_higher"] == 0.28 and row["p_lower"] is None


def test_a_moved_probability_adds_an_odds_row_and_leaves_the_call_rows_alone(tmp_path):
    paths = _setup(tmp_path, [("Advance GDP q/q", GDP_RELEASE, "2.7%")])
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=NOW) == 0
    calls, odds = [tuple(r) for r in _rows(paths[1])], _rows(paths[1], odds=True)
    assert len(calls) == 2 and len(odds) == 1
    # The 3.0 / 3.5 strikes around the 50% crossing hold, so the median does; the odds around 2.7% move 15 points.
    moved = {"KXGDP": _mids("KXGDP-26OCT30", [(2.5, 0.90), (3.0, 0.55), (3.5, 0.21), (4.0, 0.035)])}
    ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_ladder_fetch(), now=NOW + dt.timedelta(hours=1))
    assert len(_rows(paths[1], odds=True)) == 1
    ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_odds_fetch(ladders=moved),
            now=NOW + dt.timedelta(hours=2))
    assert len(_rows(paths[1], odds=True)) == 2
    assert [tuple(r) for r in _rows(paths[1])] == calls


def test_an_unreadable_odds_ladder_is_logged_but_never_fails_the_job_or_a_call(tmp_path, capsys, monkeypatch):
    paths = _setup(tmp_path, [("Unemployment Rate", GDP_RELEASE, "4.2%"), ("Advance GDP q/q", GDP_RELEASE, "3.4%")])

    def fetch(series_ticker, ticketing, release):
        if series_ticker == "KXU3":
            raise KalshiFetchError("503")
        return LADDERS[series_ticker]

    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=fetch, now=NOW) == 0
    assert "ODDS FAILED Unemployment Rate release 2026-10-29T12:30:00+00:00: 503" in capsys.readouterr().out

    def boom(*args, **kwargs):
        raise RuntimeError("odds bug")

    monkeypatch.setattr(ct, "record_odds", boom)
    later = {"KXGDP": _mids("KXGDP-26OCT30", [(3.0, 0.60), (3.5, 0.20)])}
    assert ct.main(_args(paths), cleveland_fetch=_cleveland, ladder_fetch=_odds_fetch(ladders=later),
                   now=NOW + dt.timedelta(hours=1)) == 0
    assert "ODDS FAILED Advance GDP q/q" in capsys.readouterr().out
    assert len(_rows(paths[1])) == 4                                      # the new median's call rows were written


def test_revised_forecast_beyond_the_window_refreshes_the_odds(tmp_path):
    paths = _setup(tmp_path, [("CPI m/m", CPI_RELEASE, "0.3%")])
    early = CPI_RELEASE - dt.timedelta(days=6)
    run = lambda window, now, calls=None: ct.main(  # noqa: E731
        _args(paths, window=window), cleveland_fetch=_no_cleveland, ladder_fetch=_odds_fetch(calls), now=now)
    run("192", early)
    calls: list = []
    run("48", early + dt.timedelta(days=1), calls)
    assert calls == []
    _set_forecast(paths, "CPI m/m", "0.2%")
    run("48", early + dt.timedelta(days=2), calls)
    run("48", early + dt.timedelta(days=3), calls)
    assert calls == [("KXCPI", "reference_month")]
    assert ["vs forecast 0.2%" in r["value"] for r in _rows(paths[1], odds=True)] == [False, True]


def test_dry_run_prints_odds_and_writes_nothing(tmp_path, capsys):
    paths = _setup(tmp_path, [("CPI m/m", CPI_RELEASE, "0.3%")])
    ct.main(_args(paths, "--dry-run", window="48"), cleveland_fetch=_no_cleveland, ladder_fetch=_odds_fetch(), now=CPI_NOW)
    assert "higher 22%, in line 38%, lower 40%" in capsys.readouterr().out
    assert not paths[1].exists()


def test_the_cleveland_call_stays_the_graded_call_beside_the_odds(tmp_path):
    paths = _setup(tmp_path, [("CPI m/m", CPI_RELEASE, "0.3%")])
    conn = bs.get_connection(paths[1])
    try:
        bs.record_tier1_prediction(conn, "CPI m/m", "XAUUSD", CPI_RELEASE, "Cleveland Fed nowcast 0.4200% vs forecast "
                                   "0.3%: hotter than forecast (x)", "Likely", TIER1_FORMULA_SOURCE, "bearish",
                                   logged_at_utc=CPI_NOW - dt.timedelta(hours=1))
        bs.record_nowcast_snapshot(conn, "CPI m/m", CPI_RELEASE, 0.42, CPI_NOW - dt.timedelta(hours=1), "c", "live")
    finally:
        conn.close()
    ct.main(_args(paths, window="48"), cleveland_fetch=_no_cleveland, ladder_fetch=_odds_fetch(), now=CPI_NOW)
    dash, bt = ws.get_connection(str(paths[0])), bs.get_connection(paths[1])
    try:
        row = svc.build_rows(dash, bt, event_title="CPI m/m", brent_series_fn=lambda: None)[-1]
        latest = bs.get_latest_tier1_prediction_for_occurrence(bt, "CPI m/m", "XAUUSD", CPI_RELEASE)
    finally:
        dash.close()
        bt.close()
    assert latest.source == TIER1_FORMULA_SOURCE and latest.predicted_direction == "bearish"
    assert row.tier1.predicted == 0.42 and row.tier1.side == 1 and round(row.odds.p_higher, 6) == 0.22
