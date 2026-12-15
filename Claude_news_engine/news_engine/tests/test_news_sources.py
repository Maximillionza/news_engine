"""
Tests for the Alpha Vantage wiring added to data_layer/news_feed.py and
data_layer/rss_sources.py — synthetic, no live network needed (requests
is patched). Same plain-assert/__main__ style as tests/test_scoring_smoke.py.
"""
import contextlib
import io
import sys
import os
import datetime as dt
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import data_layer.news_feed as news_feed
import data_layer.rss_sources as rss_sources
from data_layer.news_feed import AlphaVantageNewsSource


def _fake_response(articles):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        "feed": [
            {
                "title": a["title"],
                "summary": "",
                "source": "test",
                "time_published": a["time_published"],
                "url": "https://example.com",
                "overall_sentiment_score": a.get("sentiment"),
            }
            for a in articles
        ]
    }
    return resp


def test_no_key_raises_value_error():
    print("=== AlphaVantageNewsSource: no api_key raises ValueError, never silently no-ops ===")
    try:
        AlphaVantageNewsSource(api_key="")
        assert False, "expected ValueError"
    except ValueError:
        pass
    print("PASS\n")


def test_empty_query_maps_to_default_topics_not_sent_literally_empty():
    print("=== AlphaVantageNewsSource: query='' maps to DEFAULT_TOPICS, not a literal empty topics param ===")
    AlphaVantageNewsSource.reset_shared_state()  # 2026-12-15: class-level cache
    source = AlphaVantageNewsSource(api_key="fake-key-for-test")
    since = dt.datetime(2026, 8, 9, tzinfo=dt.timezone.utc)

    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _fake_response([])
        source.fetch(query="", since_utc=since)

        call_kwargs = mock_requests.get.call_args.kwargs
        assert call_kwargs["params"]["topics"] == AlphaVantageNewsSource.DEFAULT_TOPICS, (
            f"expected DEFAULT_TOPICS ({AlphaVantageNewsSource.DEFAULT_TOPICS!r}) when query='', "
            f"got {call_kwargs['params']['topics']!r} — an empty string sent literally isn't "
            "the same as 'no filter' for Alpha Vantage's topics param"
        )
    print("PASS\n")


def test_explicit_query_passed_through_unchanged():
    print("=== AlphaVantageNewsSource: a real query string is passed through as-is, not overridden ===")
    AlphaVantageNewsSource.reset_shared_state()  # 2026-12-15: class-level cache
    source = AlphaVantageNewsSource(api_key="fake-key-for-test")
    since = dt.datetime(2026, 8, 9, tzinfo=dt.timezone.utc)

    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _fake_response([])
        source.fetch(query="earnings,technology", since_utc=since)

        call_kwargs = mock_requests.get.call_args.kwargs
        assert call_kwargs["params"]["topics"] == "earnings,technology"
    print("PASS\n")


def test_native_sentiment_and_published_date_parsed_correctly():
    print("=== AlphaVantageNewsSource: response parses into NewsArticle with native_sentiment set ===")
    AlphaVantageNewsSource.reset_shared_state()  # 2026-12-15: class-level cache
    source = AlphaVantageNewsSource(api_key="fake-key-for-test")
    since = dt.datetime(2026, 8, 9, tzinfo=dt.timezone.utc)

    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _fake_response([
            {"title": "Fed signals hawkish tilt", "time_published": "20260809T143000", "sentiment": 0.42},
        ])
        articles = source.fetch(query="", since_utc=since)

        assert len(articles) == 1
        assert articles[0].native_sentiment == 0.42
        assert articles[0].source_type == "alpha_vantage_news"
        assert articles[0].published_utc == dt.datetime(2026, 8, 9, 14, 30, tzinfo=dt.timezone.utc)
    print("PASS\n")


def test_combined_builder_leaves_alpha_vantage_out_by_default_even_with_a_key():
    print("=== build_all_preview_sources: Alpha Vantage is switched off, key or no key ===")
    # Owner decision 2026-12-15: the news endpoint is premium-only.
    assert rss_sources.ALPHA_VANTAGE_ENABLED is False
    with patch.object(rss_sources, "ALPHA_VANTAGE_API_KEY", "fake-key-for-test"):
        names = [s.name for s in rss_sources.build_all_preview_sources()]
    assert names == list(rss_sources.FREE_PREVIEW_FEEDS)
    print("PASS\n")


def test_combined_builder_includes_alpha_vantage_when_enabled_with_key():
    print("=== build_all_preview_sources: includes Alpha Vantage when enabled and the key is set ===")
    with patch.object(rss_sources, "ALPHA_VANTAGE_ENABLED", True), \
            patch("data_layer.news_feed.AlphaVantageNewsSource.__init__.__defaults__", ("fake-key-for-test",)), \
            patch.object(rss_sources, "ALPHA_VANTAGE_API_KEY", "fake-key-for-test"):
        sources = rss_sources.build_all_preview_sources()
        names = [s.name for s in sources]
        assert "alpha_vantage_news" in names
        # RSS sources must still all be present too — additive, not a replacement.
        for rss_name in rss_sources.FREE_PREVIEW_FEEDS:
            assert rss_name in names
    print("PASS\n")


def test_combined_builder_excludes_alpha_vantage_when_key_absent():
    print("=== build_all_preview_sources: RSS-only when ALPHA_VANTAGE_API_KEY is not set ===")
    with patch.object(rss_sources, "ALPHA_VANTAGE_ENABLED", True), \
            patch.object(rss_sources, "ALPHA_VANTAGE_API_KEY", ""):
        sources = rss_sources.build_all_preview_sources()
        names = [s.name for s in sources]
        assert "alpha_vantage_news" not in names
        assert len(sources) == len(rss_sources.FREE_PREVIEW_FEEDS)
    print("PASS\n")


# --- 2026-12-15: visible failures, shared cache and daily cap -------------
# The cache and the call counter are class-level (they must outlive the
# accumulator's per-run rebuild of its sources), so every test below starts
# from a clean slate. tests/conftest.py resets them for pytest runs too.

FAKE_KEY = "fake-key-for-test-SECRET123"
T0 = dt.datetime(2026, 12, 15, 9, 0, tzinfo=dt.timezone.utc)


def _payload_response(payload):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = payload
    return resp


def _one_article_response():
    return _fake_response([{"title": "Producer prices rise", "time_published": "20261215T080000", "sentiment": 0.1}])


def test_av_fetch_raises_on_information_payload():
    print("=== AlphaVantageNewsSource: quota 'Information' payload raises, never echoes the key ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        mock_requests.get.return_value = _payload_response(
            {"Information": "We have detected your API key as " + FAKE_KEY + " and our standard rate limit is 25 requests per day."}
        )
        try:
            source.fetch(query="", since_utc=T0 - dt.timedelta(hours=72))
            assert False, "expected RuntimeError on a payload with no 'feed'"
        except RuntimeError as exc:
            msg = str(exc)
            assert "Information" in msg, msg
            assert "alpha_vantage_news" in msg, msg
            assert FAKE_KEY not in msg, "the api key must never appear in the error"
            assert "apikey" not in msg and "alphavantage.co" not in msg, "params/URL must never appear in the error"
    print("PASS\n")


def test_av_fetch_raises_on_error_message_payload():
    print("=== AlphaVantageNewsSource: 'Error Message' payload raises RuntimeError ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        mock_requests.get.return_value = _payload_response({"Error Message": "Invalid API call."})
        try:
            source.fetch(query="", since_utc=T0 - dt.timedelta(hours=72))
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert "Error Message" in str(exc) and "Invalid API call" in str(exc)
    print("PASS\n")


def test_av_fetch_unexpected_payload_and_http_error_never_leak_key():
    print("=== AlphaVantageNewsSource: unknown payload and HTTP errors raise with the key redacted ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        mock_requests.get.return_value = _payload_response({"something": "else"})
        try:
            source.fetch(query="", since_utc=T0 - dt.timedelta(hours=72))
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert "unexpected payload" in str(exc)

    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        bad = MagicMock()
        bad.raise_for_status.side_effect = Exception(
            "401 Client Error for url: https://www.alphavantage.co/query?function=NEWS_SENTIMENT&apikey=" + FAKE_KEY
        )
        mock_requests.get.return_value = bad
        try:
            source.fetch(query="", since_utc=T0 - dt.timedelta(hours=72))
            assert False, "expected RuntimeError"
        except RuntimeError as exc:
            assert FAKE_KEY not in str(exc), "an HTTP error's URL carries the key; it must be redacted"
            assert "401" in str(exc)
    print("PASS\n")


def test_fetch_from_all_sources_logs_av_quota_and_keeps_rss():
    print("=== fetch_from_all_sources: AV quota payload is a WARNING line, RSS articles still returned ===")
    AlphaVantageNewsSource.reset_shared_state()
    av = AlphaVantageNewsSource(api_key=FAKE_KEY)
    rss = MagicMock()
    rss.name = "rss_stub"
    rss.fetch.return_value = [
        news_feed.NewsArticle(title=f"rss {i}", summary="", source="stub", source_type="rss_stub",
                              published_utc=T0 - dt.timedelta(hours=i + 1), url=f"https://example.com/{i}")
        for i in range(2)
    ]
    out = io.StringIO()
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0), \
         contextlib.redirect_stdout(out):
        mock_requests.get.return_value = _payload_response({"Information": "rate limit reached"})
        articles = news_feed.fetch_from_all_sources([rss, av], query="", since_utc=T0 - dt.timedelta(hours=72))
    assert len(articles) == 2
    assert "source 'alpha_vantage_news' failed" in out.getvalue(), out.getvalue()
    assert FAKE_KEY not in out.getvalue()
    print("PASS\n")


def test_av_limit_requests_up_to_1000():
    print("=== AlphaVantageNewsSource: one request asks for up to 1000 items, not the caller's 50 ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        mock_requests.get.return_value = _fake_response([])
        source.fetch(query="", since_utc=T0 - dt.timedelta(hours=72), limit=50)
        assert mock_requests.get.call_args.kwargs["params"]["limit"] == 1000
    print("PASS\n")


def test_av_cache_one_request_per_ttl_across_events():
    print("=== AlphaVantageNewsSource: second event within the TTL (later since) is served from cache ===")
    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        with patch.object(news_feed, "_utc_now", return_value=T0):
            first = AlphaVantageNewsSource(api_key=FAKE_KEY).fetch("", T0 - dt.timedelta(hours=72))
        # A fresh instance (the accumulator rebuilds its sources every run) still hits the shared cache.
        with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(minutes=30)):
            second = AlphaVantageNewsSource(api_key=FAKE_KEY).fetch("", T0 - dt.timedelta(hours=10))
        assert mock_requests.get.call_count == 1, f"expected 1 request, got {mock_requests.get.call_count}"
        assert [a.title for a in second] == [a.title for a in first] == ["Producer prices rise"]
    print("PASS\n")


def test_av_cache_expires_after_ttl():
    print("=== AlphaVantageNewsSource: a cache older than the TTL refetches ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        with patch.object(news_feed, "_utc_now", return_value=T0):
            source.fetch("", T0 - dt.timedelta(hours=72))
        with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(seconds=AlphaVantageNewsSource.CACHE_TTL_SECONDS + 1)):
            source.fetch("", T0 - dt.timedelta(hours=72))
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_cache_refetches_when_since_earlier_than_cached():
    print("=== AlphaVantageNewsSource: an earlier since_utc than the cached one triggers a new request ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        mock_requests.get.return_value = _one_article_response()
        source.fetch("", T0 - dt.timedelta(hours=10))
        source.fetch("", T0 - dt.timedelta(hours=72))
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_cache_is_keyed_by_topics():
    print("=== AlphaVantageNewsSource: a different topics query is not served another topic's cache ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests, \
         patch.object(news_feed, "_utc_now", return_value=T0):
        mock_requests.get.return_value = _one_article_response()
        source.fetch("", T0 - dt.timedelta(hours=10))
        source.fetch("earnings", T0 - dt.timedelta(hours=10))
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_failure_is_remembered_not_retried_per_event():
    print("=== AlphaVantageNewsSource: a failed request is not repeated for the next event in the same run ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _payload_response({"Information": "rate limit reached"})
        with patch.object(news_feed, "_utc_now", return_value=T0):
            for _ in range(3):
                try:
                    source.fetch("", T0 - dt.timedelta(hours=72))
                    assert False, "expected RuntimeError"
                except RuntimeError as exc:
                    assert "Information" in str(exc)
        assert mock_requests.get.call_count == 1, f"expected 1 request, got {mock_requests.get.call_count}"
        # After the TTL it tries again (quota may be back).
        mock_requests.get.return_value = _one_article_response()
        with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(seconds=AlphaVantageNewsSource.CACHE_TTL_SECONDS + 1)):
            assert len(source.fetch("", T0 - dt.timedelta(hours=72))) == 1
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_daily_cap_blocks_request():
    print("=== AlphaVantageNewsSource: past DAILY_CALL_CAP requests on one UTC date, no request is made ===")
    AlphaVantageNewsSource.reset_shared_state()
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    source.fresh_within_s = AlphaVantageNewsSource.FINAL_WINDOW_FRESH_SECONDS  # final-window caller may use the whole cap
    cap = AlphaVantageNewsSource.DAILY_CALL_CAP
    assert cap == 20
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        # The cache is dropped between calls so each one needs a real request.
        day_start = dt.datetime(2026, 12, 15, 0, 0, tzinfo=dt.timezone.utc)
        for i in range(cap):
            now = day_start + dt.timedelta(minutes=i)  # all on 2026-12-15 UTC
            AlphaVantageNewsSource.reset_cache_only()
            with patch.object(news_feed, "_utc_now", return_value=now):
                source.fetch("", now - dt.timedelta(hours=72))
        assert mock_requests.get.call_count == cap
        AlphaVantageNewsSource.reset_cache_only()
        with patch.object(news_feed, "_utc_now", return_value=day_start + dt.timedelta(hours=23)):
            try:
                source.fetch("", day_start)
                assert False, "expected RuntimeError once the cap is reached"
            except RuntimeError as exc:
                assert "daily cap reached" in str(exc)
        assert mock_requests.get.call_count == cap, "the capped call must not reach requests.get"
        # A new UTC date resets the counter.
        with patch.object(news_feed, "_utc_now", return_value=day_start + dt.timedelta(days=1, minutes=1)):
            source.fetch("", day_start)
        assert mock_requests.get.call_count == cap + 1
    print("PASS\n")


def test_av_daily_cap_keeps_final_window_reserve():
    print("=== AlphaVantageNewsSource: ordinary calls stop FINAL_WINDOW_RESERVE short of the cap; final-window calls may use the rest ===")
    AlphaVantageNewsSource.reset_shared_state()
    cap = AlphaVantageNewsSource.DAILY_CALL_CAP
    reserve = AlphaVantageNewsSource.FINAL_WINDOW_RESERVE
    assert reserve == 5
    ordinary = AlphaVantageNewsSource(api_key=FAKE_KEY)
    final = AlphaVantageNewsSource(api_key=FAKE_KEY)
    final.fresh_within_s = AlphaVantageNewsSource.FINAL_WINDOW_FRESH_SECONDS
    day_start = dt.datetime(2026, 12, 15, 0, 0, tzinfo=dt.timezone.utc)
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        for i in range(cap - reserve):
            AlphaVantageNewsSource.reset_cache_only()
            with patch.object(news_feed, "_utc_now", return_value=day_start + dt.timedelta(minutes=i)):
                ordinary.fetch("", day_start)
        assert mock_requests.get.call_count == cap - reserve
        AlphaVantageNewsSource.reset_cache_only()
        with patch.object(news_feed, "_utc_now", return_value=day_start + dt.timedelta(hours=12)):
            try:
                ordinary.fetch("", day_start)
                assert False, "an ordinary call must not spend the final-window reserve"
            except RuntimeError as exc:
                assert "reserved for final-hour" in str(exc), str(exc)
        assert mock_requests.get.call_count == cap - reserve
        for i in range(reserve):
            AlphaVantageNewsSource.reset_cache_only()
            with patch.object(news_feed, "_utc_now", return_value=day_start + dt.timedelta(hours=12, minutes=i + 1)):
                final.fetch("", day_start)
        assert mock_requests.get.call_count == cap
        AlphaVantageNewsSource.reset_cache_only()
        with patch.object(news_feed, "_utc_now", return_value=day_start + dt.timedelta(hours=13)):
            try:
                final.fetch("", day_start)
                assert False, "the hard cap still applies to final-window calls"
            except RuntimeError as exc:
                assert "daily cap reached" in str(exc)
    print("PASS\n")


def test_av_fresh_within_forces_refetch_in_final_window():
    print("=== AlphaVantageNewsSource: fresh_within_s=900 refetches a 20-minute-old cache despite the 3600 s TTL ===")
    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        with patch.object(news_feed, "_utc_now", return_value=T0):
            AlphaVantageNewsSource(api_key=FAKE_KEY).fetch("", T0 - dt.timedelta(hours=72))
        # Without fresh_within_s a 20-minute-old cache is served.
        with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(minutes=20)):
            AlphaVantageNewsSource(api_key=FAKE_KEY).fetch("", T0 - dt.timedelta(hours=72))
        assert mock_requests.get.call_count == 1
        # With it, the same age forces a live call.
        fresh = AlphaVantageNewsSource(api_key=FAKE_KEY)
        fresh.fresh_within_s = 900
        with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(minutes=20)):
            fresh.fetch("", T0 - dt.timedelta(hours=72))
        assert mock_requests.get.call_count == 2
        # ...and a 5-minute-old cache is still served inside the final window.
        with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(minutes=25)):
            fresh.fetch("", T0 - dt.timedelta(hours=72))
        assert mock_requests.get.call_count == 2
    print("PASS\n")


# --- 2026-12-15 (next-fixes): a good cached response outlives a refused or failed refetch, up to the TTL ---

SINCE = T0 - dt.timedelta(hours=72)
QUOTA = {"Information": f"rate limit reached for key {FAKE_KEY}"}


def _av(final_window=False):
    source = AlphaVantageNewsSource(api_key=FAKE_KEY)
    if final_window:
        source.fresh_within_s = AlphaVantageNewsSource.FINAL_WINDOW_FRESH_SECONDS
    return source


def _fetch_at(source, minutes, since=SINCE, seconds=0):
    """(articles or None, error text or None, printed text) of one fetch `minutes` after T0."""
    out = io.StringIO()
    with patch.object(news_feed, "_utc_now", return_value=T0 + dt.timedelta(minutes=minutes, seconds=seconds)), \
         contextlib.redirect_stdout(out):
        try:
            return source.fetch("", since), None, out.getvalue()
        except RuntimeError as exc:
            return None, str(exc), out.getvalue()


def _spend_calls(count):
    AlphaVantageNewsSource._calls_date = T0.date()
    AlphaVantageNewsSource._calls_today = count


def test_av_cap_spent_serves_good_cache_until_ttl():
    print("=== AlphaVantageNewsSource: cap spent, 16-minute-old good cache in the final hour -> served, no request; past the TTL it raises ===")
    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        first, _, _ = _fetch_at(_av(), 0)
        _spend_calls(AlphaVantageNewsSource.DAILY_CALL_CAP)
        served, error, printed = _fetch_at(_av(final_window=True), 16)
        assert error is None, error
        assert [(a.title, a.published_utc) for a in served] == [(a.title, a.published_utc) for a in first]
        assert served[0].published_utc == dt.datetime(2026, 12, 15, 8, 0, tzinfo=dt.timezone.utc)
        assert "daily cap reached" in printed
        assert _fetch_at(_av(final_window=True), 59, seconds=59)[1] is None
        served, error, _ = _fetch_at(_av(final_window=True), 60)
        assert served is None and "daily cap reached" in error
        assert mock_requests.get.call_count == 1
    print("PASS\n")


def test_av_cap_spent_uncovered_since_still_raises():
    print("=== AlphaVantageNewsSource: cap or reserve refusal with a cache that does not reach back far enough raises ===")
    earlier = SINCE - dt.timedelta(hours=1)
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        for final_window, spent, text in ((True, 20, "daily cap reached"), (False, 15, "reserved for final-hour")):
            AlphaVantageNewsSource.reset_shared_state()
            _fetch_at(_av(), 0)
            _spend_calls(spent)
            served, error, _ = _fetch_at(_av(final_window), 16, since=earlier)
            assert served is None and text in error, error
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_failed_refetch_keeps_and_serves_good_cache():
    print("=== AlphaVantageNewsSource: a failed refetch serves the good articles, logs once without the key, is not repeated per event ===")
    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        _fetch_at(_av(), 0)
        mock_requests.get.return_value = _payload_response(QUOTA)
        served, error, printed = _fetch_at(_av(final_window=True), 16)
        assert error is None, error
        assert [a.title for a in served] == ["Producer prices rise"]
        assert "Information" in printed and len(printed.strip().splitlines()) == 1, printed
        assert FAKE_KEY not in printed
        # Same run, next events: one with a later window, one slightly earlier but still covered. No second request.
        for since in (SINCE + dt.timedelta(hours=5), SINCE):
            served, error, printed = _fetch_at(_av(final_window=True), 16, since=since, seconds=5)
            assert error is None and len(served) == 1 and printed == ""
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_failed_refetch_does_not_repeat_for_an_earlier_covered_window():
    print("=== AlphaVantageNewsSource: the remembered failure also covers an event whose earlier window the good cache covers ===")
    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        _fetch_at(_av(), 0)
        mock_requests.get.return_value = _payload_response(QUOTA)
        _fetch_at(_av(final_window=True), 16, since=SINCE + dt.timedelta(hours=5))
        assert len(_fetch_at(_av(final_window=True), 16, since=SINCE)[0]) == 1
        assert mock_requests.get.call_count == 2
    print("PASS\n")


def test_av_failed_refetch_retries_after_the_wait():
    print("=== AlphaVantageNewsSource: the next final-hour attempt comes after fresh_within_s; a success replaces both entries ===")
    AlphaVantageNewsSource.reset_shared_state()
    with patch.object(news_feed, "requests") as mock_requests:
        mock_requests.get.return_value = _one_article_response()
        _fetch_at(_av(), 0)
        mock_requests.get.return_value = _payload_response(QUOTA)
        _fetch_at(_av(final_window=True), 16)
        _fetch_at(_av(final_window=True), 31)                      # 900 s after the failure: still waiting
        assert mock_requests.get.call_count == 2
        mock_requests.get.return_value = _fake_response(
            [{"title": "Fresh story", "time_published": "20261215T093000", "sentiment": 0.2}])
        served, _, _ = _fetch_at(_av(final_window=True), 31, seconds=1)
        assert mock_requests.get.call_count == 3
        assert [a.title for a in served] == ["Fresh story"]
        assert [a.title for a in _fetch_at(_av(final_window=True), 40)[0]] == ["Fresh story"]
        assert mock_requests.get.call_count == 3
    print("PASS\n")


def test_av_failed_refetch_past_ttl_or_uncovered_raises_and_is_remembered():
    print("=== AlphaVantageNewsSource: no usable good entry -> a failed refetch raises and is remembered, as before ===")
    for minutes, since in ((61, SINCE), (16, SINCE - dt.timedelta(hours=1))):
        AlphaVantageNewsSource.reset_shared_state()
        with patch.object(news_feed, "requests") as mock_requests:
            mock_requests.get.return_value = _one_article_response()
            _fetch_at(_av(), 0)
            mock_requests.get.return_value = _payload_response(QUOTA)
            for _ in range(2):
                served, error, _ = _fetch_at(_av(), minutes, since=since)
                assert served is None and "Information" in error and FAKE_KEY not in error
            assert mock_requests.get.call_count == 2
            if minutes == 16:  # the good entry is still there for an event it covers
                assert len(_fetch_at(_av(), minutes)[0]) == 1
                assert mock_requests.get.call_count == 2
    print("PASS\n")


if __name__ == "__main__":
    test_no_key_raises_value_error()
    test_empty_query_maps_to_default_topics_not_sent_literally_empty()
    test_explicit_query_passed_through_unchanged()
    test_native_sentiment_and_published_date_parsed_correctly()
    test_combined_builder_leaves_alpha_vantage_out_by_default_even_with_a_key()
    test_combined_builder_includes_alpha_vantage_when_enabled_with_key()
    test_combined_builder_excludes_alpha_vantage_when_key_absent()
    test_av_fetch_raises_on_information_payload()
    test_av_fetch_raises_on_error_message_payload()
    test_av_fetch_unexpected_payload_and_http_error_never_leak_key()
    test_fetch_from_all_sources_logs_av_quota_and_keeps_rss()
    test_av_limit_requests_up_to_1000()
    test_av_cache_one_request_per_ttl_across_events()
    test_av_cache_expires_after_ttl()
    test_av_cache_refetches_when_since_earlier_than_cached()
    test_av_cache_is_keyed_by_topics()
    test_av_failure_is_remembered_not_retried_per_event()
    test_av_daily_cap_blocks_request()
    test_av_daily_cap_keeps_final_window_reserve()
    test_av_fresh_within_forces_refetch_in_final_window()
    test_av_cap_spent_serves_good_cache_until_ttl()
    test_av_cap_spent_uncovered_since_still_raises()
    test_av_failed_refetch_keeps_and_serves_good_cache()
    test_av_failed_refetch_does_not_repeat_for_an_earlier_covered_window()
    test_av_failed_refetch_retries_after_the_wait()
    test_av_failed_refetch_past_ttl_or_uncovered_raises_and_is_remembered()
    print("All news_sources tests passed.")
