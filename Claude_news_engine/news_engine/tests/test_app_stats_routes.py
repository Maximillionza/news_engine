# Stats tab API routes: explicit serializers over webapp.stats_service.
import datetime as dt
import sqlite3
from types import SimpleNamespace

import pytest

import webapp.app as app_module
from data_layer import brent_feed
from scoring import backtest_store as bs
from webapp import store as ws

UTC = dt.timezone.utc
WHEN = dt.datetime(2026, 10, 14, 12, 30, tzinfo=UTC)
AS_OF = WHEN - dt.timedelta(hours=40)

ROW_KEYS = {"event_title", "event_time_utc", "forecast", "actual", "forecast_text", "actual_text", "status",
            "tier1_tracked", "nowcast_as_of_utc", "pre_news_period", "tier1", "news", "combined", "detail",
            "impact", "impact_effective", "impact_inferred", "impact_bucket", "agreement", "tier1_tier",
            "news_call", "news_no_call_reason", "news_low_trust", "odds", "direction_notes"}
CALL_KEYS = {"predicted", "surprise", "verdict", "miss", "leans", "note", "kind", "implied", "direction_word"}
DETAIL_KEYS = {"forecast_text", "nowcast_value", "nowcast_as_of_utc", "tier1_surprise", "news_lean", "news_scale",
               "news_surprise", "combined_surprise", "weights", "hand_logged", "news_article_count", "brent"}
BRENT_KEYS = {"snapshot_price", "snapshot_price_date", "release_price", "release_price_date", "change_pct", "source"}
# AS_OF is 2026-10-12 22:30Z; WHEN is 2026-10-14. The 10-14 and 10-15 prices must not appear in the served line.
BRENT_SERIES = [(dt.date(2026, 10, 9), 89.0), (dt.date(2026, 10, 12), 90.0), (dt.date(2026, 10, 13), 92.0),
                (dt.date(2026, 10, 14), 99.0), (dt.date(2026, 10, 15), 120.0)]


@pytest.fixture(autouse=True)
def brent_series(monkeypatch):
    """No test reaches FRED: the feed serves a fixed series (tests may re-patch it to None)."""
    monkeypatch.setattr(brent_feed, "get_brent_series", lambda *a, **kw: list(BRENT_SERIES))


def _insert_event(dash, when, forecast, actual):
    dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("CPI m/m", when.isoformat(), forecast, "0.1%", actual, None, when.isoformat(), when.isoformat(),
         "t", "High", "USD"))
    dash.commit()


@pytest.fixture
def client(monkeypatch):
    """One scored CPI print with a Tier 1 snapshot only: no news, no prior history."""
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    _insert_event(dash, WHEN, "0.3%", "0.4%")
    bs.record_nowcast_snapshot(bt, "CPI m/m", WHEN, 0.4, AS_OF, "cleveland", "live")
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    return app_module.app.test_client()


@pytest.fixture
def full_client(monkeypatch):
    """Tier 1 snapshot + a print call stamped before the release + 3 prior USD prints (scale = median 0.2)."""
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    for when, actual in ((dt.datetime(2026, 7, 14, 12, 30, tzinfo=UTC), "0.3%"),    # |a-f| 0.1
                         (dt.datetime(2026, 8, 13, 12, 30, tzinfo=UTC), "0.4%"),    # 0.2
                         (dt.datetime(2026, 9, 11, 12, 30, tzinfo=UTC), "0.5%")):   # 0.3
        _insert_event(dash, when, "0.2%", actual)
    _insert_event(dash, WHEN, "0.3%", "0.4%")
    bs.record_nowcast_snapshot(bt, "CPI m/m", WHEN, 0.4, AS_OF, "cleveland", "live")
    call = SimpleNamespace(direction="higher", confidence=0.5, article_count=7)
    assert bs.record_print_prediction_if_changed(bt, "CPI m/m", WHEN, call, now=WHEN - dt.timedelta(hours=2))
    # n is read from the final accumulator row: three signal-bearing articles clear the evidence floor
    pid = bs.record_prediction(bt, "CPI m/m", "XAUUSD", WHEN, 0.5, "neutral", 0.5, 3, False,
                               scored_at_utc=WHEN - dt.timedelta(hours=2))
    bs.record_prediction_article_contributions(bt, pid, "CPI m/m", WHEN, "XAUUSD", [
        {"title": f"a{i}", "url": f"https://x/{i}", "source": "s", "source_type": "rss",
         "published_utc": WHEN.isoformat(), "status": "included", "reason": None, "usd_sentiment": 0.4,
         "trust_weight": 1.0, "time_weight": 1.0, "combined_weight": 1.0, "weight_pct": 33.0, "matched_terms": []}
        for i in range(3)])
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    return app_module.app.test_client()


def test_events_route_serves_every_field_the_tab_renders(client):
    data = client.get("/api/stats/events?event=CPI%20m/m").get_json()
    row = data["rows"][0]
    assert set(row) == ROW_KEYS
    assert row["event_title"] == "CPI m/m" and row["event_time_utc"] == WHEN.isoformat()
    assert row["forecast"] == 0.3 and row["actual"] == 0.4
    assert row["forecast_text"] == "0.3%" and row["actual_text"] == "0.4%"
    assert row["status"] == "scored" and row["tier1_tracked"] is True
    assert row["pre_news_period"] is False
    assert (row["impact"], row["impact_effective"], row["impact_inferred"], row["impact_bucket"]) == (
        "High", "High", False, "High")
    assert row["nowcast_as_of_utc"] == AS_OF.isoformat()
    assert set(row["tier1"]) == CALL_KEYS                       # side stays unserved
    assert row["tier1_tier"] == "formula" and row["agreement"] is None   # snapshot call; news is None
    assert row["news_call"] is None                             # no News MethodCall at all
    assert row["news_no_call_reason"] is None and row["news_low_trust"] is True     # CPI family
    assert row["tier1"]["verdict"] == "right" and row["tier1"]["leans"]["XAUUSD"] == "sell"
    assert row["tier1"]["predicted"] == 0.4 and row["tier1"]["kind"] == "live"
    assert row["news"] is None                                  # no articles and no scale history
    assert row["combined"]["note"] == "news_missing"            # Tier 1 only, flagged
    assert data["news_start_utc"] == "2026-08-12T00:00:00+00:00"
    assert data["disclaimers"] == {
        "pre_news": "No news predictions exist for releases before 12 Aug 2026. Combined for these months is Tier 1 only.",
        "reconstructed": "Reconstructed after the fact from the stated rule; not a live call.",
        "typical_reaction": "Typical reaction, not a trade signal.",
    }


def test_events_route_serves_real_news_and_combined_calls(full_client):
    rows = full_client.get("/api/stats/events?event=CPI%20m/m&month=10").get_json()["rows"]
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == ROW_KEYS
    assert row["agreement"] in ("agree", "disagree")
    assert row["news_call"] == "higher"                         # B9 ST1: lean 0.5 >= 0.2, 3 signal articles
    assert row["news_no_call_reason"] is None and row["detail"]["news_article_count"] == 3
    tier1, news, combined = row["tier1"], row["news"], row["combined"]
    for call in (tier1, news, combined):
        assert set(call) == CALL_KEYS
        assert call["verdict"] == "right"
        assert call["leans"]["XAUUSD"] == "sell"
        assert call["predicted"] == pytest.approx(0.4)
        assert call["surprise"] == pytest.approx(0.1)           # tier1 0.1; news 0.5 x 0.2; blend 0.7x0.1+0.3x0.1
        assert call["miss"] == pytest.approx(0.0)
    assert tier1["note"] is None and tier1["kind"] == "live"
    assert news["note"] == "scaled" and news["kind"] is None
    assert combined["note"] is None and combined["kind"] == "live"  # real blend; carries the Tier 1 snapshot kind
    detail = row["detail"]
    assert set(detail) == DETAIL_KEYS
    assert detail["forecast_text"] == "0.3%"
    assert detail["nowcast_value"] == pytest.approx(0.4)
    assert detail["nowcast_as_of_utc"] == AS_OF.isoformat()
    assert detail["tier1_surprise"] == pytest.approx(0.1)
    assert detail["news_lean"] == pytest.approx(0.5)
    assert detail["news_scale"] == pytest.approx(0.2)
    assert detail["news_surprise"] == pytest.approx(0.1)
    assert detail["combined_surprise"] == pytest.approx(0.1)
    assert detail["weights"] == {"tier1": 0.7, "news": 0.3}
    assert detail["hand_logged"] is None
    assert detail["news_article_count"] == 3
    assert set(detail["brent"]) == BRENT_KEYS
    assert detail["brent"] == {
        "snapshot_price": 90.0, "snapshot_price_date": "2026-10-12", "release_price": 92.0,
        "release_price_date": "2026-10-13", "change_pct": 2.22, "source": "FRED DCOILBRENTEU (EIA daily Brent)"}


def test_events_route_serves_brent_null_when_the_series_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(brent_feed, "get_brent_series", lambda *a, **kw: None)
    row = client.get("/api/stats/events?event=CPI%20m/m").get_json()["rows"][0]
    assert set(row["detail"]) == DETAIL_KEYS and row["detail"]["brent"] is None
    assert row["detail"]["nowcast_value"] == pytest.approx(0.4)       # the rest of the row is untouched


def test_events_route_serves_the_hand_logged_detail(monkeypatch):
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("PPI m/m", WHEN.isoformat(), "0.2%", "0.1%", "0.5%", None, WHEN.isoformat(), WHEN.isoformat(), "t", "High", "USD"))
    dash.commit()
    bs.record_tier1_prediction(bt, "PPI m/m", "XAUUSD", WHEN, "0.4% hot", "Likely", "BLS", "bearish",
                               logged_at_utc=WHEN - dt.timedelta(days=2))
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    detail = app_module.app.test_client().get("/api/stats/events").get_json()["rows"][0]["detail"]
    assert detail == {
        "forecast_text": "0.2%", "nowcast_value": None, "nowcast_as_of_utc": None, "tier1_surprise": None,
        "news_lean": None, "news_scale": None, "news_surprise": None, "combined_surprise": None,
        "weights": {"tier1": 0.7, "news": 0.3}, "news_article_count": None, "brent": None,
        "hand_logged": {"value": "0.4% hot", "confidence": "Likely", "source": "BLS"},
    }


def test_events_route_serves_market_implied_for_a_fedwatch_row(monkeypatch):
    """B12: the live 2026-10-26 Fed rows cite FedWatch only in the value; the Stats row still says market_implied."""
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    ppi_when = WHEN + dt.timedelta(days=1)
    for title, when, forecast in (("Federal Funds Rate", WHEN, "4.00%"), ("PPI m/m", ppi_when, "0.2%")):
        dash.execute(
            "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
            "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (title, when.isoformat(), forecast, forecast, forecast, None, when.isoformat(), when.isoformat(), "t",
             "High", "USD"))
    dash.commit()
    bs.record_tier1_prediction(
        bt, "Federal Funds Rate", "XAUUSD", WHEN,
        "CME FedWatch (via FXStreet 2026-10-26 and Longbon 2026-10-22): ~90.6-91% hold at 3.75-4.00%", "Likely",
        "https://fxstreet.com/news/us-dollar-index-falls-to-near-10150-amid-fed-rate-pause-odds-easing-safe-haven-"
        "demand-202610260532 ; https://alanlongbon.substack.com/p/the-us-feds-october-meeting-a-pause",
        "neutral", logged_at_utc=WHEN - dt.timedelta(days=2))
    bs.record_tier1_prediction(bt, "PPI m/m", "XAUUSD", ppi_when, "0.4% hot", "Likely", "BLS", "bearish",
                               logged_at_utc=ppi_when - dt.timedelta(days=2))
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    rows = {row["event_title"]: row
            for row in app_module.app.test_client().get("/api/stats/events").get_json()["rows"]}
    assert set(rows["Federal Funds Rate"]) == ROW_KEYS and set(rows["PPI m/m"]) == ROW_KEYS
    assert rows["Federal Funds Rate"]["tier1_tier"] == "market_implied"
    assert rows["PPI m/m"]["tier1_tier"] == "judgment"


def test_market_implied_call_serves_its_word_and_number_and_the_chart_plots_it(monkeypatch):
    # FIX 5, the 2026-11-06 NFP shape: hotter, 75K, Right; predicted stays empty so nothing grades the number.
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    title, when = "Non-Farm Employment Change", dt.datetime(2026, 11, 6, 13, 30, tzinfo=UTC)
    dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (title, when.isoformat(), "65K", "50K", "165K", None, when.isoformat(), when.isoformat(), "t", "High", "USD"))
    dash.commit()
    bs.record_tier1_prediction(bt, title, "XAUUSD", when,
                               "Kalshi KXPAYROLLS-26OCT implied median 75.0000 vs forecast 65K: hotter than forecast",
                               "Likely", "Kalshi market-implied", "bearish", logged_at_utc=when - dt.timedelta(hours=8))
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    client = app_module.app.test_client()
    call = client.get("/api/stats/events").get_json()["rows"][0]["tier1"]
    assert call["direction_word"] == "hotter" and call["implied"] == 75.0
    assert call["verdict"] == "right" and call["predicted"] is None and call["miss"] is None
    point = client.get("/api/stats/chart?event=Non-Farm%20Employment%20Change&method=tier1").get_json()["points"][0]
    assert point["predicted"] == 75.0 and point["verdict"] == "right"


def test_filters_and_empty_result(client):
    assert client.get("/api/stats/events?year=2025").get_json()["rows"] == []
    assert len(client.get("/api/stats/events?year=2026&month=10").get_json()["rows"]) == 1


@pytest.mark.parametrize("value", ["abc", "²", "0", "-3"])
def test_garbage_year_is_ignored_not_a_500(client, value):
    resp = client.get(f"/api/stats/events?year={value}")
    assert resp.status_code == 200 and len(resp.get_json()["rows"]) == 1


def test_chart_route(client):
    data = client.get("/api/stats/chart?event=CPI%20m/m&method=combined").get_json()
    assert data["method"] == "combined" and data["unit"] == "%"
    point = data["points"][0]
    assert point["month"] == "2026-10" and point["label"] == "2026-10"
    assert point["event_time_utc"] == WHEN.isoformat()
    assert point["forecast"] == 0.3 and point["actual"] == 0.4
    assert point["predicted"] == pytest.approx(0.4) and point["verdict"] == "right"
    assert client.get("/api/stats/chart?event=CPI%20m/m&method=nope").status_code == 400
    assert client.get("/api/stats/chart?method=tier1").status_code == 400


def test_scoreboard_route_has_the_fixed_weight_footnote(client):
    data = client.get("/api/stats/scoreboard?event=CPI%20m/m").get_json()
    assert set(data["methods"]) == {"tier1", "news", "combined"}
    assert data["footnote"] == "Weights fixed at 70/30 until the 2027-01-15 review."


def test_scoreboard_route_serves_live_reconstructed_and_with_news_counts(full_client):
    data = full_client.get("/api/stats/scoreboard?event=CPI%20m/m&month=10").get_json()
    zero = {"scored": 0, "right": 0}
    one_right = {"scored": 1, "right": 1}
    directional = {"scored": 1, "right": 1, "accuracy": None, "accuracy_shown": False}   # B9 ST2
    for name in ("tier1", "news"):
        expected = {
            "scored": 1, "right": 1, "accuracy": None, "accuracy_shown": False,
            "mean_miss": pytest.approx(0.0), "by_kind": {"live": one_right, "reconstructed": zero},
            "directional": directional,
        }
        if name == "news":
            expected.update(no_call=0, no_call_weak_lean=0, no_call_floor=0)
        assert data["methods"][name] == expected
    assert data["methods"]["combined"] == {
        "scored": 1, "right": 1, "accuracy": None, "accuracy_shown": False, "mean_miss": pytest.approx(0.0),
        "by_kind": {"live": one_right, "reconstructed": zero}, "with_news": one_right,
        "directional": directional,
    }
    assert data["min_for_percent"] == 20


def test_scoreboard_route_serves_the_honest_baselines_exactly(full_client):
    data = full_client.get("/api/stats/scoreboard?event=CPI%20m/m&month=10").get_json()
    rate_keys = {"scored", "right", "accuracy", "accuracy_shown"}
    assert set(data) == {"methods", "min_for_percent", "footnote", "in_line_baseline", "odds", "odds_all"}
    assert set(data["in_line_baseline"]) == {"tier1", "news", "combined"}
    base = {"mean_miss", "by_kind", "directional"} | rate_keys
    assert set(data["methods"]["tier1"]) == base
    assert set(data["methods"]["news"]) == base | {"no_call", "no_call_weak_lean", "no_call_floor"}
    assert set(data["methods"]["combined"]) == base | {"with_news"}
    for name in ("tier1", "news", "combined"):
        assert set(data["methods"][name]["directional"]) == rate_keys
        assert set(data["in_line_baseline"][name]) == rate_keys
        # actual 0.4 vs forecast 0.3 is higher: a directional release, not an in-line one
        assert data["methods"][name]["directional"]["scored"] == 1
        assert data["methods"][name]["directional"]["right"] == 1
        assert data["in_line_baseline"][name]["scored"] == 1
        assert data["in_line_baseline"][name]["right"] == 0
    assert data["methods"]["news"]["no_call"] == 0


# --- impacts filter (market-reaction spec section 5): shared by events, chart and scoreboard ---------------------

@pytest.fixture
def mixed_client(monkeypatch):
    """Two CPI prints with a Tier 1 snapshot each: WHEN tagged High, one month earlier tagged Low."""
    dash, bt = ws.get_connection(":memory:"), bs.get_connection(":memory:")
    earlier = WHEN - dt.timedelta(days=30)
    dash.execute(
        "INSERT INTO event_history (event_title, event_time_utc, forecast, previous, actual, surprise_direction, "
        "recorded_at_utc, updated_at_utc, source, impact, country) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("CPI m/m", earlier.isoformat(), "0.3%", "0.1%", "0.5%", None, earlier.isoformat(), earlier.isoformat(),
         "t", "Low", "USD"))
    dash.commit()
    _insert_event(dash, WHEN, "0.3%", "0.4%")
    bs.record_nowcast_snapshot(bt, "CPI m/m", earlier, 0.5, earlier - dt.timedelta(hours=40), "cleveland", "live")
    bs.record_nowcast_snapshot(bt, "CPI m/m", WHEN, 0.4, AS_OF, "cleveland", "live")
    monkeypatch.setattr(app_module, "_stats_connections", lambda: (dash, bt))
    return app_module.app.test_client()


def _impacts_of(client, query):
    rows = client.get("/api/stats/events?event=CPI%20m/m" + query).get_json()["rows"]
    return [r["impact"] for r in rows]


def test_events_impacts_filter(mixed_client):
    assert _impacts_of(mixed_client, "") == ["Low", "High"]                    # default: no filtering
    assert _impacts_of(mixed_client, "&impacts=High") == ["High"]
    assert _impacts_of(mixed_client, "&impacts=Low") == ["Low"]
    assert _impacts_of(mixed_client, "&impacts=High,Low") == ["Low", "High"]
    assert _impacts_of(mixed_client, "&impacts=Medium") == []
    assert _impacts_of(mixed_client, "&impacts=Unrated") == []                 # both rows carry their own tag


@pytest.mark.parametrize("query", ["&impacts=", "&impacts=Bogus", "&impacts=high", "&impacts=,"])
def test_events_unknown_or_empty_impacts_mean_no_filter(mixed_client, query):
    assert _impacts_of(mixed_client, query) == ["Low", "High"]
    assert _impacts_of(mixed_client, "&impacts=Bogus,High") == ["High"]        # unknown values are ignored


def test_events_serves_inferred_impact_for_an_untagged_row(mixed_client):
    dash = app_module._stats_connections()[0]
    dash.execute("UPDATE event_history SET impact = NULL WHERE impact = 'Low'")
    dash.commit()
    low, high = mixed_client.get("/api/stats/events?event=CPI%20m/m").get_json()["rows"]
    assert (low["impact"], low["impact_effective"], low["impact_inferred"], low["impact_bucket"]) == (
        None, "High", True, "Unrated")
    assert (high["impact"], high["impact_effective"], high["impact_inferred"], high["impact_bucket"]) == (
        "High", "High", False, "High")
    assert _impacts_of(mixed_client, "&impacts=Unrated") == [None]
    assert _impacts_of(mixed_client, "&impacts=High") == ["High"]


def test_chart_impacts_filter(mixed_client):
    def points(query):
        return mixed_client.get("/api/stats/chart?event=CPI%20m/m&method=tier1" + query).get_json()["points"]
    assert len(points("")) == 2
    assert [p["event_time_utc"] for p in points("&impacts=High")] == [WHEN.isoformat()]
    assert [p["actual"] for p in points("&impacts=Low")] == [0.5]
    assert len(points("&impacts=Bogus")) == 2 and len(points("&impacts=")) == 2


def test_scoreboard_impacts_filter(mixed_client):
    def scored(query):
        return mixed_client.get("/api/stats/scoreboard?event=CPI%20m/m" + query).get_json()["methods"]["tier1"]["scored"]
    assert scored("") == 2
    assert scored("&impacts=High") == 1 and scored("&impacts=Low") == 1
    assert scored("&impacts=Medium") == 0
    assert scored("&impacts=Bogus") == 2 and scored("&impacts=") == 2


def test_components_route(client):
    data = client.get("/api/stats/components/cleveland_nowcast").get_json()
    assert set(data) == {"metric", "title", "summary", "components", "note"}
    assert data["metric"] == "cleveland_nowcast" and data["components"]
    assert client.get("/api/stats/components/nope").status_code == 404


# --- connection handling (default factory only; the seam above shares in-memory DBs across requests) ---------

def test_default_connections_are_closed_after_each_request(monkeypatch):
    opened = []

    def fake_dash(*a, **kw):
        opened.append(ws.get_connection(":memory:"))
        return opened[-1]

    def fake_bt(*a, **kw):
        opened.append(bs.get_connection(":memory:"))
        return opened[-1]

    monkeypatch.setattr(app_module, "get_connection", fake_dash)
    monkeypatch.setattr(app_module, "get_backtest_connection", fake_bt)
    client = app_module.app.test_client()
    for url in ("/api/stats/events", "/api/stats/scoreboard", "/api/stats/chart?event=CPI%20m/m&method=tier1"):
        opened.clear()
        assert client.get(url).status_code == 200
        assert len(opened) == 2
        for conn in opened:
            with pytest.raises(sqlite3.ProgrammingError):       # closed
                conn.execute("SELECT 1")


def test_first_connection_is_closed_if_opening_the_second_fails(monkeypatch):
    opened = []

    def fake_dash(*a, **kw):
        opened.append(ws.get_connection(":memory:"))
        return opened[-1]

    def boom(*a, **kw):
        raise sqlite3.OperationalError("cannot open")

    monkeypatch.setattr(app_module, "get_connection", fake_dash)
    monkeypatch.setattr(app_module, "get_backtest_connection", boom)
    with pytest.raises(sqlite3.OperationalError):
        app_module._open_stats_connections()
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


# --- review round: only the events route may touch the Brent source --------------------------------

def test_chart_and_scoreboard_routes_never_call_the_brent_source(client, monkeypatch):
    calls = []
    monkeypatch.setattr(brent_feed, "get_brent_series", lambda *a, **kw: calls.append(1) or list(BRENT_SERIES))
    assert client.get("/api/stats/chart?event=CPI%20m/m&method=tier1").status_code == 200
    assert client.get("/api/stats/scoreboard?event=CPI%20m/m").status_code == 200
    assert calls == []
    assert client.get("/api/stats/events?event=CPI%20m/m").status_code == 200
    assert calls == [1]                                   # the events route (which shows Brent) still does
