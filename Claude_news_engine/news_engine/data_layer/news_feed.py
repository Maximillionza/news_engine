"""
News article fetchers — pluggable by source so new providers can be added
without touching the scoring engine downstream.

Each source implementation returns a list of NewsArticle objects normalized
to the same shape: title, summary, source, published_utc, url, and a raw
sentiment score if the provider gives one natively (else None, and the
scoring engine will compute its own later).
"""
from __future__ import annotations

import datetime as dt
import difflib
from dataclasses import dataclass, field
from typing import Optional, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from config.settings import (
    ALPHA_VANTAGE_API_KEY,
    APITUBE_API_KEY,
    LOCAL_TZ,
    SOURCE_TRUST_WEIGHTS,
    UTC_TZ,
)


@dataclass
class NewsArticle:
    title: str
    summary: str
    source: str                 # publisher name, e.g. "Reuters"
    source_type: str            # which fetcher produced it, e.g. "alpha_vantage_news"
    published_utc: dt.datetime
    url: str
    native_sentiment: Optional[float] = None   # -1.0 (very bearish) to +1.0 (very bullish), if provider supplies it
    tickers: list[str] = field(default_factory=list)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def published_local(self) -> dt.datetime:
        return self.published_utc.astimezone(LOCAL_TZ)

    def age_minutes(self, now_utc: Optional[dt.datetime] = None) -> float:
        now_utc = now_utc or dt.datetime.now(UTC_TZ)
        return (now_utc - self.published_utc).total_seconds() / 60.0

    def __repr__(self) -> str:
        return f"<NewsArticle {self.title[:60]!r} src={self.source} age={self.age_minutes():.0f}m>"


def _utc_now() -> dt.datetime:
    """Wall clock for AlphaVantageNewsSource's cache and daily cap (patched in tests)."""
    return dt.datetime.now(UTC_TZ)


class NewsSource(Protocol):
    """Interface every news source fetcher must implement."""
    name: str

    def fetch(self, query: str, since_utc: dt.datetime, limit: int = 50) -> list[NewsArticle]:
        ...


class AlphaVantageNewsSource:
    """
    Alpha Vantage NEWS_SENTIMENT endpoint.
    Docs: https://www.alphavantage.co/documentation/#news-sentiment
    Free tier: 25 requests/day as of last check — verify current limits.

    2026-12-15: this IS now polled on a schedule. The article accumulator
    (scoring/backtest_accumulator.py) rebuilds its sources every run and
    used to make one request per active event per run, ~100 a day against
    the 25/day quota, so the final pre-release runs got nothing. Three
    guards, all held at CLASS level so they outlive that per-run rebuild
    (process-wide; a restart resets them):
      - Cache: one response per topics value is reused for CACHE_TTL_SECONDS
        when it was fetched for the same or an earlier since_utc (an earlier
        window is a superset; event_context re-windows each article per
        event). A failed request is remembered the same way, so the next
        event in the same run does not spend another call on it.
      - fresh_within_s (instance attribute, default None): when set, a cache
        older than that is refetched even inside the TTL. The accumulator
        sets FINAL_WINDOW_FRESH_SECONDS while an event is in its final hour.
      - Daily cap: at most DAILY_CALL_CAP real requests per UTC date; past
        it, fetch() raises without calling Alpha Vantage. The last
        FINAL_WINDOW_RESERVE of those are held for final-hour callers
        (fresh_within_s set), so the day's hourly refetches cannot use up
        the calls the pre-release runs need.
      - A good response outlives a refusal (next-fixes, 2026-12-15): when
        the cap refuses a call, or a live refetch fails, the last good
        response is served if it covers since_utc and is younger than
        CACHE_TTL_SECONDS, never older; otherwise fetch() raises. Article
        timestamps are left as published. Each case prints a line. A failed
        refetch is remembered beside the good response, so the next attempt
        waits the normal time (the TTL, or fresh_within_s when set).
    Alpha Vantage answers quota exhaustion, throttling and bad keys with
    HTTP 200 and no "feed" field; fetch() raises on that instead of
    returning [] (fetch_from_all_sources logs it per source). No error
    message ever includes the request params, URL or key.
    """
    name = "alpha_vantage_news"
    BASE_URL = "https://www.alphavantage.co/query"

    # Every other NewsSource in this codebase (RSSNewsSource in
    # rss_sources.py) treats query="" as "no filter, return everything in
    # the window" — but Alpha Vantage's `topics` param means something
    # different (its own fixed taxonomy), and an empty string there isn't
    # "no filter," it's just an empty topics value with undefined
    # behavior.
    #
    # Two things verified live, both worth knowing before touching this:
    #   1. Multiple comma-separated topics behave as an AND (intersection),
    #      not OR — "economy_monetary,economy_macro" returned ZERO articles
    #      repeatedly, while "economy_macro" alone reliably returned dozens.
    #      Don't combine topics expecting broader coverage; it does the
    #      opposite. A single topic is the only setting confirmed to return
    #      non-trivial volume.
    #   2. "economy_macro" alone is still broad, generic financial news
    #      (earnings reports, ETF prices, stock-specific commentary) — NOT
    #      reliably Fed/CPI/NFP-specific content, despite the topic's name.
    #      Same "broad free feed = noisy relative to what we actually want"
    #      lesson already learned with the RSS sources — Alpha Vantage's
    #      free tier doesn't solve that, it has the same problem.
    DEFAULT_TOPICS = "economy_macro"

    CACHE_TTL_SECONDS = 3600         # seconds a response (or failure) is reused across events and runs
    DAILY_CALL_CAP = 20              # real requests per UTC date; under the 25/day free quota
    FINAL_WINDOW_RESERVE = 5         # of DAILY_CALL_CAP, calls only final-hour (fresh_within_s) fetches may spend
    FINAL_WINDOW_FRESH_SECONDS = 900  # fresh_within_s the accumulator sets in an event's final hour
    REQUEST_LIMIT = 1000             # items per request (API max); one call covers more of the 72h window than 50
    # Alpha Vantage's non-data payload keys, in the order reported.
    _PAYLOAD_NOTICE_KEYS = ("Information", "Note", "Error Message")

    # Process-wide state (see class docstring). topics -> {"good": entry,
    # "failure": entry}, either may be absent. An entry has fetched_at,
    # since_utc and "articles" (good) or "error" (failure, always newer than
    # the good one: a success drops it).
    _cache: dict = {}
    _calls_date: Optional[dt.date] = None
    _calls_today: int = 0

    def __init__(self, api_key: str = ALPHA_VANTAGE_API_KEY):
        if not api_key:
            raise ValueError("ALPHA_VANTAGE_API_KEY not set")
        self.api_key = api_key
        self.fresh_within_s: Optional[int] = None

    @classmethod
    def reset_cache_only(cls) -> None:
        cls._cache = {}

    @classmethod
    def reset_shared_state(cls) -> None:
        """Drops the shared cache and the daily call counter (tests, mainly)."""
        cls._cache = {}
        cls._calls_date = None
        cls._calls_today = 0

    def _redact(self, text: str) -> str:
        return text.replace(self.api_key, "***") if self.api_key else text

    def _within_ttl(self, entry: Optional[dict], now: dt.datetime) -> bool:
        return entry is not None and (now - entry["fetched_at"]).total_seconds() < self.CACHE_TTL_SECONDS

    def _needs_no_retry(self, entry: Optional[dict], now: dt.datetime) -> bool:
        """True while `entry` (a success or a failure) is too recent for another live attempt."""
        if not self._within_ttl(entry, now):
            return False
        return self.fresh_within_s is None or (now - entry["fetched_at"]).total_seconds() <= self.fresh_within_s

    def _count_call(self, now: dt.datetime) -> None:
        cls = type(self)
        today = now.date()
        if cls._calls_date != today:
            cls._calls_date = today
            cls._calls_today = 0
        if cls._calls_today >= self.DAILY_CALL_CAP:
            raise RuntimeError(
                f"alpha_vantage_news: daily cap reached ({self.DAILY_CALL_CAP} calls on {today.isoformat()} UTC)"
            )
        ordinary_cap = self.DAILY_CALL_CAP - self.FINAL_WINDOW_RESERVE
        if self.fresh_within_s is None and cls._calls_today >= ordinary_cap:
            raise RuntimeError(
                f"alpha_vantage_news: last {self.FINAL_WINDOW_RESERVE} daily calls reserved for final-hour "
                f"fetches ({ordinary_cap} ordinary calls used on {today.isoformat()} UTC)"
            )
        cls._calls_today += 1

    def fetch(self, query: str, since_utc: dt.datetime, limit: int = 50) -> list[NewsArticle]:
        """`limit` is ignored: every request asks for REQUEST_LIMIT items (2026-12-15)."""
        topics = query if query else self.DEFAULT_TOPICS
        now = _utc_now()
        cached = type(self)._cache.setdefault(topics, {})
        good, failure = cached.get("good"), cached.get("failure")
        # The good entry, if it may be served at all: reaches back far enough and inside the TTL.
        usable = good if self._within_ttl(good, now) and good["since_utc"] <= since_utc else None

        if usable is not None and (self._needs_no_retry(usable, now) or self._needs_no_retry(failure, now)):
            return list(usable["articles"])
        if usable is None and self._needs_no_retry(failure, now) and failure["since_utc"] <= since_utc:
            raise RuntimeError(f"{failure['error']} (cached from {failure['fetched_at']:%H:%M} UTC)")

        try:
            self._count_call(now)  # raises past the cap, before any request
        except RuntimeError as exc:
            if usable is None:
                raise
            return self._serve_stale(usable, str(exc))
        try:
            articles = self._request(topics, since_utc)
        except Exception as exc:
            message = self._redact(str(exc))
            if not message.startswith("alpha_vantage_news:"):
                message = f"alpha_vantage_news: request failed ({type(exc).__name__}: {message[:160]})"
            cached["failure"] = {"fetched_at": now, "since_utc": since_utc, "error": message}
            if usable is None:
                raise RuntimeError(message) from None  # no chained traceback: it may carry the URL
            return self._serve_stale(usable, message)
        type(self)._cache[topics] = {"good": {"fetched_at": now, "since_utc": since_utc, "articles": articles}}
        return list(articles)

    @staticmethod
    def _serve_stale(entry: dict, reason: str) -> list[NewsArticle]:
        """The good entry's articles, with one visible line saying why they are not newer. `reason` is redacted."""
        print(f"[news_feed] WARNING: {reason}; serving {len(entry['articles'])} article(s) "
              f"fetched {entry['fetched_at']:%H:%M} UTC")
        return list(entry["articles"])

    def _request(self, topics: str, since_utc: dt.datetime) -> list[NewsArticle]:
        params = {
            "function": "NEWS_SENTIMENT",
            "topics": topics,
            "time_from": since_utc.strftime("%Y%m%dT%H%M"),
            "limit": self.REQUEST_LIMIT,
            "apikey": self.api_key,
        }
        resp = requests.get(self.BASE_URL, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        # 2026-12-15: quota, throttling and bad keys come back as HTTP 200
        # with no "feed" — say which, never echoing params/URL/key.
        if not isinstance(data, dict) or "feed" not in data:
            notice_key = next((k for k in self._PAYLOAD_NOTICE_KEYS if isinstance(data, dict) and k in data), None)
            if notice_key is None:
                raise RuntimeError("alpha_vantage_news: no feed (unexpected payload)")
            notice = self._redact(str(data[notice_key]))
            raise RuntimeError(f"alpha_vantage_news: no feed ({notice_key}: {notice[:160]})")

        articles = []
        for item in data.get("feed", []):
            try:
                published = dt.datetime.strptime(item["time_published"], "%Y%m%dT%H%M%S").replace(tzinfo=UTC_TZ)
            except (KeyError, ValueError):
                continue

            articles.append(
                NewsArticle(
                    title=item.get("title", ""),
                    summary=item.get("summary", ""),
                    source=item.get("source", "unknown"),
                    source_type=self.name,
                    published_utc=published,
                    url=item.get("url", ""),
                    native_sentiment=item.get("overall_sentiment_score"),
                    tickers=[t.get("ticker") for t in item.get("ticker_sentiment", [])],
                    raw=item,
                )
            )
        return articles


class ApiTubeNewsSource:
    """
    APITube financial news endpoint — good for central bank / macro-event
    specific filtering. Check current API docs for exact param names before
    running, this client targets the general article-search endpoint.
    """
    name = "apitube_news"
    BASE_URL = "https://api.apitube.io/v1/news/everything"

    def __init__(self, api_key: str = APITUBE_API_KEY):
        if not api_key:
            raise ValueError("APITUBE_API_KEY not set")
        self.api_key = api_key

    def fetch(self, query: str, since_utc: dt.datetime, limit: int = 50) -> list[NewsArticle]:
        params = {
            "api_key": self.api_key,
            "q": query,
            "published_at.start": since_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "per_page": min(limit, 100),
            "sort.by": "published_at",
            "sort.order": "desc",
        }
        resp = requests.get(self.BASE_URL, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        articles = []
        for item in data.get("results", []):
            try:
                published = dt.datetime.fromisoformat(item["published_at"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue

            articles.append(
                NewsArticle(
                    title=item.get("title", ""),
                    summary=item.get("description", ""),
                    source=item.get("source", {}).get("domain", "unknown"),
                    source_type=self.name,
                    published_utc=published,
                    url=item.get("href", ""),
                    native_sentiment=item.get("sentiment", {}).get("overall") if item.get("sentiment") else None,
                    raw=item,
                )
            )
        return articles


def fetch_from_all_sources(
    sources: list[NewsSource],
    query: str,
    since_utc: dt.datetime,
    limit_per_source: int = 50,
) -> list[NewsArticle]:
    """
    Fan out to every configured source and merge results, sorted newest
    first. A failure in one source (bad key, rate limit, etc.) is logged
    and skipped rather than crashing the whole fetch — partial data beats
    no data for this use case.
    """
    all_articles: list[NewsArticle] = []
    for source in sources:
        try:
            all_articles.extend(source.fetch(query, since_utc, limit_per_source))
        except Exception as exc:
            print(f"[news_feed] WARNING: source '{getattr(source, 'name', source)}' failed: {exc}")

    all_articles.sort(key=lambda a: a.published_utc, reverse=True)
    return all_articles


def _trust_weight_for(article: NewsArticle) -> float:
    return SOURCE_TRUST_WEIGHTS.get(article.source_type, 0.5)  # unknown sources get a conservative default


def normalize_url(url: str) -> str:
    """
    B6 (2026-10-22): comparison key for same-URL dedup. Strips whitespace,
    lower-cases scheme and host, drops the fragment, a trailing "/" on the
    path and utm_* tracking params. Anything else in the query is kept (two
    different ?id= values are different articles). A blank URL stays "".
    """
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), ""))


def dedupe_same_url(articles: list[NewsArticle]) -> tuple[list[NewsArticle], list[NewsArticle]]:
    """
    B6 (2026-10-22, AS-01): returns (kept, dropped). Feeds re-stamp a live
    blog or updated story under the SAME URL with a new headline and time;
    each re-stamp used to vote again as an independent article. Per
    normalized non-empty URL the EARLIEST published copy is kept (ties:
    higher source trust), so a live-blog URL keeps its first relevant
    headline. Blank URLs are never merged. Both lists keep input order.
    Title dedup (deduplicate_articles) is unchanged and runs after this.
    """
    winner_by_url: dict[str, NewsArticle] = {}
    for a in articles:
        key = normalize_url(a.url)
        if not key:
            continue
        current = winner_by_url.get(key)
        if current is None or (a.published_utc, -_trust_weight_for(a)) < (current.published_utc, -_trust_weight_for(current)):
            winner_by_url[key] = a
    kept: list[NewsArticle] = []
    dropped: list[NewsArticle] = []
    for a in articles:
        key = normalize_url(a.url)
        if not key or winner_by_url[key] is a:
            kept.append(a)
        else:
            dropped.append(a)
    return kept, dropped


def deduplicate_articles(articles: list[NewsArticle], title_similarity_threshold: float = 0.85) -> list[NewsArticle]:
    """
    Collapses syndicated near-duplicates — the same underlying story
    reprinted near-verbatim across outlets around a major release — down to
    one representative article. Without this, a single wire story picked
    up by three outlets looks like three independent sources agreeing,
    which inflates both the weighted aggregate sentiment and (since the
    coverage-aware confidence fix in probability_engine.py) confidence
    itself — real corroboration and syndicated republishing must not score
    the same.

    Two passes:
      1. Exact title match (case-insensitive).
      2. Near-duplicate title match via stdlib difflib — catches outlets
         that reword the headline slightly while covering the same story.
         Threshold is deliberately conservative (0.85) — the point is
         catching syndication, not merging genuinely distinct stories
         about the same event (that's corroboration, and should still
         count as separate votes).

    Within each duplicate cluster, keeps the highest-trust copy (ties
    broken by most recent) rather than whichever happened to come first in
    fetch order — no reason to keep a low-trust syndication of a story a
    high-trust wire also carried.
    """
    # Pass 1: exact-title clusters, keep the highest-trust copy per cluster.
    exact_clusters: dict[str, list[NewsArticle]] = {}
    order: list[str] = []
    for a in articles:
        key = a.title.strip().lower()
        if not key:
            continue
        if key not in exact_clusters:
            exact_clusters[key] = []
            order.append(key)
        exact_clusters[key].append(a)

    def _best(cluster: list[NewsArticle]) -> NewsArticle:
        return max(cluster, key=lambda a: (_trust_weight_for(a), a.published_utc))

    stage1 = [_best(exact_clusters[key]) for key in order]

    # Pass 2: near-duplicate titles across what's left after exact dedup.
    deduped: list[NewsArticle] = []
    for a in stage1:
        match_idx = None
        for i, kept in enumerate(deduped):
            ratio = difflib.SequenceMatcher(
                None, a.title.strip().lower(), kept.title.strip().lower()
            ).ratio()
            if ratio >= title_similarity_threshold:
                match_idx = i
                break
        if match_idx is None:
            deduped.append(a)
        elif _trust_weight_for(a) > _trust_weight_for(deduped[match_idx]):
            deduped[match_idx] = a

    return deduped
