"""
Tests for data_layer/kalshi_feed.py — no live network, requests.get is
mocked with synthetic Kalshi API responses.
"""
import sys
import os
import datetime as dt
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import data_layer.kalshi_feed as kalshi_feed


def _fake_response(json_body, status_ok=True):
    resp = MagicMock()
    resp.json.return_value = json_body
    if status_ok:
        resp.raise_for_status.return_value = None
    else:
        resp.raise_for_status.side_effect = Exception("HTTP error")
    return resp


def _fake_events_response(event_ticker):
    return {"events": [{"event_ticker": event_ticker}]}


def _fake_multi_events_response(*event_tickers):
    return {"events": [{"event_ticker": t} for t in event_tickers]}


def _fake_markets_response(strikes, strike_type="greater"):
    """strikes: list of (floor_strike, yes_bid, yes_ask, open_interest_fp) tuples, all of one strike_type."""
    return {
        "markets": [
            {
                "floor_strike": s, "yes_bid_dollars": str(bid), "yes_ask_dollars": str(ask),
                "open_interest_fp": str(oi), "strike_type": strike_type,
            }
            for s, bid, ask, oi in strikes
        ]
    }


def _read(strikes, target_strike, tick, series="KXU3", event="KXU3-26NOV", strike_type="greater"):
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response(event)),
            _fake_response(_fake_markets_response(strikes, strike_type)),
        ]
        return kalshi_feed.get_market_read(series, dt.date(2026, 11, 1), target_strike=target_strike, tick=tick)


# The live KXU3-26NOV ladder read 2026-12-04 (bid, ask): 3.9 .92/.93, 4.0 .63/.65, 4.1 .32/.35, 4.2 .05/.06.
_U3_LADDER = [
    (3.9, "0.92", "0.93", "500"),
    (4.0, "0.63", "0.65", "500"),
    (4.1, "0.32", "0.35", "500"),
    (4.2, "0.05", "0.06", "500"),
]


def test_get_market_read_no_at_the_forecast_strike_is_not_lower():
    print("=== kalshi_feed: a 33.5% yes at the forecast strike is NOT 'lower': the no side holds the in-line print ===")
    # The old single-strike read called this 'lower' (midpoint 0.335 < 0.45). From the ladder:
    # P(above 4.1) = 0.335, P(below 4.1) = 1 - P(above 4.0) = 0.36, in line = 0.305: no side has 55%.
    result = _read(_U3_LADDER, target_strike=4.1, tick=0.1)
    assert result is not None
    assert result.implied_direction == "in_line"
    assert abs(result.p_higher - 0.335) < 1e-9
    assert abs(result.p_lower - 0.36) < 1e-9
    assert abs(result.p_in_line - 0.305) < 1e-9
    assert abs(result.implied_probability - 0.305) < 1e-9
    assert result.strike == 4.1
    print("PASS\n")


def test_get_market_read_three_way_thresholds():
    print("=== kalshi_feed: 'higher' needs P(above forecast) > 0.55, 'lower' needs P(below forecast) > 0.55 ===")
    higher = _read([(0.1, "0.85", "0.87", "50"), (0.2, "0.60", "0.62", "50")], target_strike=0.2, tick=0.1)
    assert higher.implied_direction == "higher" and abs(higher.implied_probability - 0.61) < 1e-9
    lower = _read([(0.1, "0.30", "0.32", "50"), (0.2, "0.10", "0.12", "50")], target_strike=0.2, tick=0.1)
    assert lower.implied_direction == "lower" and abs(lower.implied_probability - 0.69) < 1e-9
    # Exactly at the bar is not over it.
    edge = _read([(0.1, "0.95", "0.95", "50"), (0.2, "0.55", "0.55", "50")], target_strike=0.2, tick=0.1)
    assert edge.implied_direction == "in_line" and abs(edge.p_higher - 0.55) < 1e-9
    print("PASS\n")


def test_get_market_read_interpolates_between_strikes():
    print("=== kalshi_feed: a forecast between strikes (NFP 92K on a 25K ladder) is read off the line between them ===")
    strikes = [(75000, "0.80", "0.82", "300"), (100000, "0.60", "0.62", "300"), (125000, "0.30", "0.32", "300")]
    result = _read(strikes, target_strike=92000.0, tick=1000.0, series="KXPAYROLLS", event="KXPAYROLLS-26NOV")
    # S(92K) = 0.81 - 0.20 * 17/25 = 0.674; S(91K) = 0.81 - 0.20 * 16/25 = 0.682.
    assert abs(result.p_higher - 0.674) < 1e-9
    assert abs(result.p_lower - 0.318) < 1e-9
    assert result.implied_direction == "higher"
    assert result.open_interest == 300.0
    print("PASS\n")


def test_get_market_read_needs_liquid_strikes_on_both_sides_of_the_band():
    print("=== kalshi_feed: no read when the liquid strikes do not reach forecast - tick (no extrapolation past the ladder) ===")
    # Forecast sits on the lowest strike: P(above forecast - tick) is unknown.
    assert _read([(0.2, "0.60", "0.62", "50"), (0.3, "0.20", "0.22", "50")], target_strike=0.2, tick=0.1) is None
    # The lower strike exists but is illiquid (spread 0.40 > MAX_SPREAD): same, no read.
    assert _read([(0.1, "0.40", "0.80", "50"), (0.2, "0.60", "0.62", "50")], target_strike=0.2, tick=0.1) is None
    print("PASS\n")


def test_get_market_read_crossed_quotes_are_made_non_increasing():
    print("=== kalshi_feed: P(above) never rises with the strike; a crossed quote takes the lower neighbour's value ===")
    # 0.2 quotes above 0.1 (noise): forced down to 0.5, so P(above 0.2) = 0.5, P(below 0.2) = 0.5.
    result = _read([(0.1, "0.49", "0.51", "50"), (0.2, "0.69", "0.71", "50")], target_strike=0.2, tick=0.1)
    assert abs(result.p_higher - 0.5) < 1e-9 and abs(result.p_lower - 0.5) < 1e-9
    assert result.implied_direction == "in_line"
    print("PASS\n")


def test_get_market_read_at_least_ladder_is_shifted_one_step():
    print("=== kalshi_feed: an 'at least X' ladder (KXISMPMI, KXJOBLESSCLAIMS) is read as 'above X - tick' ===")
    # Review case: ISM forecast 49.0. 'At least 49' = 0.58 already holds a 49.0 print, so it is not
    # P(higher). As 'above': 47.9 -> .85, 48.9 -> .58, 49.9 -> .25. S(49.0) = .58 - .33 * 0.1 = .547,
    # P(below 49.0) = 1 - S(48.9) = .42: no side over 0.55, in line (the unshifted read said 'higher' .58).
    strikes = [(48, "0.84", "0.86", "100"), (49, "0.57", "0.59", "100"), (50, "0.24", "0.26", "100")]
    result = _read(strikes, target_strike=49.0, tick=0.1, series="KXISMPMI", event="KXISMPMI-26NOV",
                   strike_type="greater_or_equal")
    assert result is not None
    assert abs(result.p_higher - 0.547) < 1e-9
    assert abs(result.p_lower - 0.42) < 1e-9
    assert result.implied_direction == "in_line"
    print("PASS\n")


def test_get_market_read_refuses_an_unknown_strike_type():
    print("=== kalshi_feed: a strike_type other than greater / greater_or_equal (or none) gives no read ===")
    for kind in ("less", "between", None):
        assert _read(_U3_LADDER, target_strike=4.1, tick=0.1, strike_type=kind) is None, kind
    print("PASS\n")


def test_get_market_read_rejects_a_non_positive_tick():
    print("=== kalshi_feed: a missing or zero tick is a caller bug, reported as no read (the fetch wrapper swallows it) ===")
    assert _read(_U3_LADDER, target_strike=4.1, tick=0.0) is None
    print("PASS\n")


def test_get_market_read_returns_none_when_no_events():
    print("=== kalshi_feed: get_market_read returns None when the series has no current event ===")
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [_fake_response({"events": []})]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.1, tick=0.1)
        assert result is None
    print("PASS\n")


def test_get_market_read_returns_none_when_no_markets():
    print("=== kalshi_feed: get_market_read returns None when the event has no markets listed ===")
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXCPI-26AUG")),
            _fake_response({"markets": []}),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.1, tick=0.1)
        assert result is None
    print("PASS\n")


def test_get_market_read_returns_none_on_request_failure():
    print("=== kalshi_feed: get_market_read returns None (not a crash) when the request fails ===")
    with patch.object(kalshi_feed.requests, "get", side_effect=Exception("network down")):
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.1, tick=0.1)
        assert result is None
    print("PASS\n")


def test_get_market_read_filters_markets_by_event_ticker_not_series_ticker():
    print("=== kalshi_feed: get_market_read filters /markets by event_ticker, not series_ticker, to scope to exactly one event ===")
    strikes_response = _fake_markets_response([
        (0.1, "0.80", "0.90", "80"),
        (0.2, "0.60", "0.70", "80"),
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXCPI-26AUG")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.2, tick=0.1)
        assert result is not None
        # Verify the second call (markets fetch) uses event_ticker, not series_ticker
        markets_call_params = mock_get.call_args_list[1].kwargs["params"]
        assert "event_ticker" in markets_call_params
        assert markets_call_params["event_ticker"] == "KXCPI-26AUG"
        assert "series_ticker" not in markets_call_params
        assert markets_call_params["status"] == "open"
    print("PASS\n")


def test_get_market_read_returns_none_when_open_interest_below_floor():
    print("=== kalshi_feed: get_market_read returns None when the strikes around the forecast are below MIN_KALSHI_OPEN_INTEREST ===")
    strikes_response = _fake_markets_response([
        (0.1, "0.80", "0.90", str(kalshi_feed.MIN_KALSHI_OPEN_INTEREST - 1)),  # below the floor
        (0.2, "0.60", "0.70", str(kalshi_feed.MIN_KALSHI_OPEN_INTEREST - 1)),  # below the floor
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXCPI-26AUG")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.2, tick=0.1)
        assert result is None
    print("PASS\n")


def test_get_market_read_uses_strike_exactly_at_open_interest_floor():
    print("=== kalshi_feed: get_market_read uses strikes whose open_interest_fp is exactly AT MIN_KALSHI_OPEN_INTEREST (at/above floor -> used) ===")
    strikes_response = _fake_markets_response([
        (0.1, "0.80", "0.90", str(kalshi_feed.MIN_KALSHI_OPEN_INTEREST)),  # exactly at the floor
        (0.2, "0.60", "0.70", str(kalshi_feed.MIN_KALSHI_OPEN_INTEREST)),  # exactly at the floor
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXCPI-26AUG")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.2, tick=0.1)
        assert result is not None
        assert result.open_interest == kalshi_feed.MIN_KALSHI_OPEN_INTEREST
    print("PASS\n")


def test_get_market_read_selects_event_matching_event_month_among_multiple():
    print("=== kalshi_feed: get_market_read selects the event whose ticker matches event_month when multiple events are open at once ===")
    strikes_response = _fake_markets_response([
        (0.1, "0.80", "0.90", "80"),
        (0.2, "0.60", "0.70", "80"),
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_multi_events_response("KXCPI-26AUG", "KXCPI-26SEP")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.2, tick=0.1)
        assert result is not None
        markets_call_params = mock_get.call_args_list[1].kwargs["params"]
        assert markets_call_params["event_ticker"] == "KXCPI-26AUG"
    print("PASS\n")


def test_get_market_read_returns_none_when_no_event_matches_event_month():
    print("=== kalshi_feed: get_market_read returns None when no open event matches the requested event_month ===")
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_multi_events_response("KXCPI-26SEP", "KXCPI-26OCT")),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.2, tick=0.1)
        assert result is None
        # Only the /events call should have happened — no /markets fetch
        # for a month that was never resolved to an event ticker.
        assert mock_get.call_count == 1
    print("PASS\n")


def test_get_market_read_returns_none_on_strike_unit_mismatch():
    print("=== kalshi_feed: get_market_read returns None when target_strike is wildly outside all floor_strike values (simulated units mismatch) ===")
    # Simulates a K-suffix forecast (e.g. "175K" -> 175000.0) hitting a
    # market whose floor_strike values are actually already in thousands.
    strikes_response = _fake_markets_response([
        (100, "0.40", "0.50", "50"),
        (200, "0.40", "0.50", "50"),
        (300, "0.40", "0.50", "50"),
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXPAYROLLS-26AUG")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXPAYROLLS", dt.date(2026, 8, 1), target_strike=175000.0, tick=1000.0)
        assert result is None
    print("PASS\n")


def test_get_market_read_does_not_reject_target_strike_near_ladder_edge():
    print("=== kalshi_feed: get_market_read does NOT falsely reject a target_strike near the edge of a realistically-spaced strike ladder ===")
    # Realistic NFP-style strike ladder (25K spacing), forecast landing
    # right at the top edge of the ladder — must still produce a real read.
    strikes_response = _fake_markets_response([
        (100000, "0.40", "0.50", "50"),
        (125000, "0.40", "0.50", "50"),
        (150000, "0.40", "0.50", "50"),
        (175000, "0.60", "0.70", "80"),  # top of the ladder, nearest to target
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXPAYROLLS-26AUG")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXPAYROLLS", dt.date(2026, 8, 1), target_strike=175000.0, tick=1000.0)
        assert result is not None
        assert result.strike == 175000.0
    print("PASS\n")


def test_get_market_read_fetches_events_with_series_ticker_as_query_param():
    print("=== kalshi_feed: get_market_read fetches /events with series_ticker as a query param, not a /series/{ticker}/events path ===")
    strikes_response = _fake_markets_response([
        (0.1, "0.80", "0.90", "80"),
        (0.2, "0.60", "0.70", "80"),
    ])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXCPI-26AUG")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read("KXCPI", dt.date(2026, 8, 1), target_strike=0.2, tick=0.1)
        assert result is not None
        # Verify the first call (events fetch) hits the plain /events endpoint
        # with series_ticker passed as a query param, not baked into the path.
        events_call = mock_get.call_args_list[0]
        events_call_url = events_call.args[0] if events_call.args else events_call.kwargs.get("url")
        assert events_call_url == f"{kalshi_feed.KALSHI_BASE_URL}/events"
        assert "/series/" not in events_call_url
        events_call_params = events_call.kwargs["params"]
        assert events_call_params == {"series_ticker": "KXCPI"}
    print("PASS\n")


def test_resolve_event_ticker_by_date_matches_exact_date():
    print("=== R4: get_market_read_by_date resolves a date-ticketed event on an exact date match ===")
    strikes_response = _fake_markets_response([(0.1, "0.80", "0.90", "80"), (0.2, "0.60", "0.70", "80")])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_multi_events_response("KXUSRETAIL-26JUL16", "KXUSRETAIL-26AUG14")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read_by_date("KXUSRETAIL", dt.date(2026, 8, 14), target_strike=0.2, tick=0.1)
        assert result is not None
        markets_call_params = mock_get.call_args_list[1].kwargs["params"]
        assert markets_call_params["event_ticker"] == "KXUSRETAIL-26AUG14"
    print("PASS\n")


def test_resolve_event_ticker_by_date_falls_back_to_one_day_tolerance():
    print("=== R4: get_market_read_by_date falls back to +/-1 day when no event matches the exact date ===")
    strikes_response = _fake_markets_response([(0.1, "0.80", "0.90", "80"), (0.2, "0.60", "0.70", "80")])
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        # Ticket dated one day AFTER the requested date — the exact-date
        # pass finds nothing, the tolerance pass should still resolve it.
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXUSRETAIL-26AUG15")),
            _fake_response(strikes_response),
        ]
        result = kalshi_feed.get_market_read_by_date("KXUSRETAIL", dt.date(2026, 8, 14), target_strike=0.2, tick=0.1)
        assert result is not None
        markets_call_params = mock_get.call_args_list[1].kwargs["params"]
        assert markets_call_params["event_ticker"] == "KXUSRETAIL-26AUG15"
    print("PASS\n")


def test_resolve_event_ticker_by_date_fails_closed_with_no_match():
    print("=== R4: get_market_read_by_date returns None (fail closed) when nothing matches within tolerance ===")
    with patch.object(kalshi_feed.requests, "get") as mock_get:
        mock_get.side_effect = [
            _fake_response(_fake_events_response("KXUSRETAIL-26SEP16")),  # far outside +/-1 day
        ]
        result = kalshi_feed.get_market_read_by_date("KXUSRETAIL", dt.date(2026, 8, 14), target_strike=0.2, tick=0.1)
        assert result is None
        assert mock_get.call_count == 1  # never reached the /markets fetch
    print("PASS\n")


# --- B12 T10: get_ladder (full strike ladder for the market-implied Tier 1 rule) ---------------------

class _Router:
    """Fake requests.get: answers /events and /markets from fixed bodies and records every call."""

    def __init__(self, events, markets_by_event):
        self.events = events
        self.markets_by_event = markets_by_event
        self.calls = []

    def __call__(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if url.endswith("/events"):
            return _fake_response({"events": [{"event_ticker": t} for t in self.events]})
        body = {"markets": self.markets_by_event.get((params or {}).get("event_ticker"), [])}
        return _fake_response(body)


def _ladder_markets(strikes):
    """strikes: list of (floor_strike, yes_bid, yes_ask, open_interest) - deliberately NOT in strike order."""
    return [
        {"floor_strike": s, "yes_bid_dollars": f"{bid:.4f}", "yes_ask_dollars": f"{ask:.4f}",
         "open_interest_fp": f"{oi:.2f}", "strike_type": "greater"}
        for s, bid, ask, oi in strikes
    ]


def test_get_ladder_reference_month_uses_the_month_before_release():
    router = _Router(
        ["KXPAYROLLS-26NOV", "KXPAYROLLS-26OCT"],
        {"KXPAYROLLS-26OCT": _ladder_markets([(70000, 0.49, 0.51, 23497.53), (-25000, 0.91, 0.94, 3784.9),
                                               (50000, 0.55, 0.59, 20239.13)])},
    )
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        ladder = kalshi_feed.get_ladder("KXPAYROLLS", "reference_month",
                                        dt.datetime(2026, 11, 6, 13, 30, tzinfo=dt.timezone.utc))
    assert ladder.event_ticker == "KXPAYROLLS-26OCT"
    assert router.calls[-1] == (kalshi_feed.KALSHI_BASE_URL + "/markets",
                                {"event_ticker": "KXPAYROLLS-26OCT", "status": "open"})
    assert [s.strike for s in ladder.strikes] == [-25000.0, 50000.0, 70000.0]
    first = ladder.strikes[0]
    assert (first.yes_bid, first.yes_ask, first.open_interest) == (0.91, 0.94, 3784.9)


def test_get_ladder_meeting_month_uses_the_release_month():
    router = _Router(["KXFED-26OCT", "KXFED-26DEC"],
                     {"KXFED-26DEC": _ladder_markets([(4.0, 0.79, 0.82, 26971.19)])})
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        ladder = kalshi_feed.get_ladder("KXFED", "meeting_month",
                                        dt.datetime(2026, 12, 9, 19, 0, tzinfo=dt.timezone.utc))
    assert ladder.event_ticker == "KXFED-26DEC"
    assert router.calls[-1][1]["event_ticker"] == "KXFED-26DEC"


def test_get_ladder_release_date_tolerates_one_day():
    router = _Router(["KXGDP-26OCT30"], {"KXGDP-26OCT30": _ladder_markets([(3.0, 0.53, 0.55, 21369.42)])})
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        ladder = kalshi_feed.get_ladder("KXGDP", "release_date",
                                        dt.datetime(2026, 10, 29, 12, 30, tzinfo=dt.timezone.utc))
    assert ladder.event_ticker == "KXGDP-26OCT30"


def test_get_ladder_none_when_no_event_matches():
    release = dt.datetime(2026, 11, 6, 13, 30, tzinfo=dt.timezone.utc)
    router = _Router(["KXPAYROLLS-26SEP"], {})
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        assert kalshi_feed.get_ladder("KXPAYROLLS", "reference_month", release) is None
    assert len(router.calls) == 1   # never reached /markets
    # An event that resolves but has no open markets is also no ladder.
    router = _Router(["KXPAYROLLS-26OCT"], {})
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        assert kalshi_feed.get_ladder("KXPAYROLLS", "reference_month", release) is None


def test_get_ladder_raises_on_http_error():
    release = dt.datetime(2026, 11, 6, 13, 30, tzinfo=dt.timezone.utc)
    failing = MagicMock()
    failing.raise_for_status.side_effect = kalshi_feed.requests.HTTPError("503 Service Unavailable")
    with patch.object(kalshi_feed.requests, "get", return_value=failing):
        with pytest.raises(kalshi_feed.KalshiFetchError):
            kalshi_feed.get_ladder("KXPAYROLLS", "reference_month", release)
    with patch.object(kalshi_feed.requests, "get", side_effect=kalshi_feed.requests.ConnectionError("down")):
        with pytest.raises(kalshi_feed.KalshiFetchError):
            kalshi_feed.get_ladder("KXPAYROLLS", "reference_month", release)
    # Unparseable JSON and a market missing its strike are shape errors, not a silent None.
    bad_json = MagicMock()
    bad_json.raise_for_status.return_value = None
    bad_json.json.side_effect = ValueError("Expecting value")
    with patch.object(kalshi_feed.requests, "get", return_value=bad_json):
        with pytest.raises(kalshi_feed.KalshiFetchError):
            kalshi_feed.get_ladder("KXPAYROLLS", "reference_month", release)
    router = _Router(["KXPAYROLLS-26OCT"], {"KXPAYROLLS-26OCT": [{"yes_bid_dollars": "0.5"}]})
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        with pytest.raises(kalshi_feed.KalshiFetchError):
            kalshi_feed.get_ladder("KXPAYROLLS", "reference_month", release)
    with pytest.raises(ValueError):
        kalshi_feed.get_ladder("KXPAYROLLS", "weekly", release)


def test_get_ladder_carries_the_strike_wording_and_refuses_an_unknown_one():
    release = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.timezone.utc)
    markets = _ladder_markets([(55.0, 0.5, 0.6, 100.0)])
    markets[0]["strike_type"] = "greater_or_equal"
    router = _Router(["KXISMPMI-26NOV"], {"KXISMPMI-26NOV": markets})
    with patch.object(kalshi_feed.requests, "get", side_effect=router):
        assert kalshi_feed.get_ladder("KXISMPMI", "reference_month", release).strikes[0].strike_type == "greater_or_equal"
    # Which side of the strike the price covers is then unknown: refuse the ladder, never guess.
    for kind in ("between", None):
        markets[0]["strike_type"] = kind
        with patch.object(kalshi_feed.requests, "get", side_effect=router):
            with pytest.raises(kalshi_feed.KalshiFetchError):
                kalshi_feed.get_ladder("KXISMPMI", "reference_month", release)


def test_get_ladder_only_reads_events_and_markets():
    cases = [
        ("KXPAYROLLS", "reference_month", dt.datetime(2026, 11, 6, 13, 30, tzinfo=dt.timezone.utc),
         ["KXPAYROLLS-26OCT"]),
        ("KXFED", "meeting_month", dt.datetime(2026, 12, 9, 19, 0, tzinfo=dt.timezone.utc), ["KXFED-26DEC"]),
        ("KXGDP", "release_date", dt.datetime(2026, 10, 29, 12, 30, tzinfo=dt.timezone.utc), ["KXGDP-26OCT30"]),
    ]
    allowed = {kalshi_feed.KALSHI_BASE_URL + "/events", kalshi_feed.KALSHI_BASE_URL + "/markets"}
    for series, ticketing, release, events in cases:
        router = _Router(events, {events[0]: _ladder_markets([(1.0, 0.4, 0.5, 100.0)])})
        with patch.object(kalshi_feed.requests, "get", side_effect=router):
            assert kalshi_feed.get_ladder(series, ticketing, release) is not None
        assert router.calls and {url for url, _ in router.calls} <= allowed


if __name__ == "__main__":
    test_get_market_read_no_at_the_forecast_strike_is_not_lower()
    test_get_market_read_three_way_thresholds()
    test_get_market_read_interpolates_between_strikes()
    test_get_market_read_needs_liquid_strikes_on_both_sides_of_the_band()
    test_get_market_read_crossed_quotes_are_made_non_increasing()
    test_get_market_read_at_least_ladder_is_shifted_one_step()
    test_get_market_read_refuses_an_unknown_strike_type()
    test_get_market_read_rejects_a_non_positive_tick()
    test_get_market_read_returns_none_when_no_events()
    test_get_market_read_returns_none_when_no_markets()
    test_get_market_read_returns_none_on_request_failure()
    test_get_market_read_filters_markets_by_event_ticker_not_series_ticker()
    test_get_market_read_returns_none_when_open_interest_below_floor()
    test_get_market_read_uses_strike_exactly_at_open_interest_floor()
    test_get_market_read_selects_event_matching_event_month_among_multiple()
    test_get_market_read_returns_none_when_no_event_matches_event_month()
    test_get_market_read_returns_none_on_strike_unit_mismatch()
    test_get_market_read_does_not_reject_target_strike_near_ladder_edge()
    test_get_market_read_fetches_events_with_series_ticker_as_query_param()
    test_resolve_event_ticker_by_date_matches_exact_date()
    test_resolve_event_ticker_by_date_falls_back_to_one_day_tolerance()
    test_resolve_event_ticker_by_date_fails_closed_with_no_match()
    print("All kalshi_feed tests passed.")
