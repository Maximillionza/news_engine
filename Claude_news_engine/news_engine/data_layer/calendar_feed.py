"""
Forex Factory economic calendar fetcher.

Forex Factory doesn't publish an official developer API. The calendar widget
embedded on partner sites is backed by a public JSON feed hosted by
FairEconomy (the data provider behind FF's widget). This is the same feed
used by countless retail trading tools — no login/auth required, no ToS
violation, it's a public read-only data endpoint.

Feed: https://nfs.faireconomy.media/ff_calendar_thisweek.json — the only
period that actually exists. "lastweek"/"nextweek" variants were assumed
to exist here (comment predating this investigation) but were confirmed,
live and via research, to be nonexistent — a plain nginx 404, not an
auth/permission response, and no documentation anywhere (retail trading
tool forums, MQL5/MT4 EA discussions that all consume this same feed)
references them either. There is no way to fetch historical or future-week
calendar data from this feed at all — "thisweek" is genuinely all there is.
The only workaround for historical events (e.g. backtesting) is manual
reconstruction from real researched data — see
tests/run_historical_backtest.py for the established pattern.

Rate limit, per Forex Factory's own published guidance: max 2 downloads
per 5 minutes across ALL formats (json/xml/ics/csv) combined, and their
explicit recommendation is to fetch once a week and cache it, not poll on
an interval. This project got rate-limited (429) twice in the same
session before this was known — see webapp/scheduler.py's adaptive poll
interval and the cooldown below, both added specifically to respect this.
Every good download is also saved to one file, so the process the cooldown
refuses can work from the other one's download (load_shared_calendar()).
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import requests

from data_layer.surprise_side import side
from config.settings import (
    EVENT_SURPRISE_DIRECTION,
    LOCAL_TZ,
    POST_RELEASE_GRACE_MINUTES,
    PRE_EVENT_WINDOW_HOURS,
    STANDARDIZED_SURPRISE_SENSITIVITY,
    SURPRISE_SENSITIVITY,
    UTC_TZ,
)

FF_BASE_URL = "https://nfs.faireconomy.media/ff_calendar_{period}.json"

# Real, self-enforced cooldown between live fetch_calendar() calls, shared
# across EVERY caller and EVERY process (webapp/scheduler.py AND
# scoring/backtest_accumulator.py both call this function independently).
# Backed by a file, not an in-memory timestamp, specifically
# because a process restart (which happens routinely during development)
# would otherwise reset an in-memory guard to zero and defeat the whole
# point — this project has been rate-limited (429) three separate times
# this session, the last time from repeated restarts within a single day
# each triggering two near-simultaneous fetches. FF's hard limit is 2
# downloads per 5 minutes across all formats combined, with an explicit
# recommendation to fetch once a week; 600s (10 minutes) is a conservative
# floor well under the hard limit while still keeping the dashboard
# reasonably fresh multiple times an hour.
MIN_FETCH_INTERVAL_SECONDS = 600
_LAST_FETCH_TIMESTAMP_FILE = Path(__file__).parent / ".last_ff_fetch_at"

# 2026-12-15: the last good download (raw payload + fetch time), shared by every
# process. The cooldown alone left a refused process with nothing to work with:
# after a restart on a release day it could stay blind until after the release.
_SHARED_CALENDAR_FILE = Path(__file__).parent / ".last_ff_calendar.json"
# The oldest calendar any process may work from when it cannot download one. A
# last-minute FF reschedule can be missed for that long at worst.
CALENDAR_CACHE_MAX_AGE_SECONDS = 30 * 60
# A refusal this soon after the other process's attempt may simply be ahead of
# its download (both processes start together at logon; the request timeout is 15 s).
DOWNLOAD_IN_FLIGHT_SECONDS = 30


class FetchCooldownError(Exception):
    """
    Raised instead of making a live request when the last fetch (from ANY
    caller/process) was too recent. Both loops (webapp/scheduler.py,
    scoring/backtest_accumulator.py) then work from load_shared_calendar(),
    the other process's download, and only skip a cycle when that is missing
    or too old. The log message here says WHY, distinguishing a self-imposed
    cooldown from an actual outage.
    """


def _seconds_since_last_fetch() -> Optional[float]:
    """None if no prior fetch has been recorded (fresh install / file never written)."""
    if not _LAST_FETCH_TIMESTAMP_FILE.exists():
        return None
    try:
        last = dt.datetime.fromisoformat(_LAST_FETCH_TIMESTAMP_FILE.read_text().strip())
    except (ValueError, OSError):
        return None  # corrupt/unreadable timestamp file — fail open to "no recent fetch known", not a crash
    return (dt.datetime.now(dt.timezone.utc) - last).total_seconds()


def _record_fetch_attempt(now: dt.datetime) -> None:
    """
    Records the attempt BEFORE the network call (not just on success) —
    a failed/errored request still counted against FF's rate limit on
    their end, so a caller that retries immediately after a failure must
    still respect the cooldown, not treat a failure as a free retry.
    """
    _LAST_FETCH_TIMESTAMP_FILE.write_text(now.isoformat())


def get_last_successful_fetch_age_seconds() -> Optional[float]:
    """
    R6 (docs/fundamental-analysis-swot-2026-08-14.md — single-source
    calendar-feed risk): public wrapper over _seconds_since_last_fetch()
    for callers outside this module (currently webapp/app.py's
    /api/calendar route) that want to surface how stale the current
    calendar data is, without reaching into a private function. Same
    "None means no fetch attempt recorded yet, not zero staleness"
    contract — see docs/calendar-feed-staleness-policy.md for what a
    caller should do with a large value.

    Note: this reads the cooldown timestamp, which is stamped on every
    fetch ATTEMPT (see _record_fetch_attempt() above), not only successful
    ones — a good enough proxy for "how recently did anything talk to FF"
    for display purposes; it is not claiming the last attempt necessarily
    returned fresh data.
    """
    return _seconds_since_last_fetch()


def seconds_until_cooldown_retry(attempt_age_seconds: Optional[float], pad_seconds: int) -> int:
    """
    Sleep after a cooldown refusal with no usable calendar copy: `pad_seconds`
    past the end of the cooldown, or a short wait while the attempt that refused
    us may still be downloading (the next look then finds its copy). The short
    wait never leads to an extra download: the cooldown still refuses it.
    """
    age = attempt_age_seconds or 0.0
    if 0 <= age < DOWNLOAD_IN_FLIGHT_SECONDS:
        return DOWNLOAD_IN_FLIGHT_SECONDS
    return max(0, int(MIN_FETCH_INTERVAL_SECONDS - age)) + pad_seconds


def _retry_sharing_errors(action: Callable[[], object], attempts: int = 10) -> object:
    """Windows refuses a file another process has open at that instant; try for about half a second."""
    for _ in range(attempts - 1):
        try:
            return action()
        except PermissionError:
            time.sleep(0.05)
    return action()


def _save_shared_calendar(fetched_at: dt.datetime, raw_events: list[dict]) -> None:
    """Replaces the shared copy atomically. Fails open: one warning, the fetch itself has succeeded."""
    tmp = _SHARED_CALENDAR_FILE.with_name(f"{_SHARED_CALENDAR_FILE.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({"fetched_at": fetched_at.isoformat(), "events": raw_events}), encoding="utf-8")
        _retry_sharing_errors(lambda: os.replace(tmp, _SHARED_CALENDAR_FILE))
    except Exception as exc:  # noqa: BLE001 — never lose a good download over its copy
        print(f"[calendar_feed] WARNING: could not save the shared calendar copy: {exc}")
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def load_shared_calendar(
    max_age_seconds: float, now: Optional[dt.datetime] = None,
) -> Optional[tuple[dt.datetime, list[EconomicEvent]]]:
    """
    (fetched at UTC, all events) of the last good download by ANY process, parsed
    exactly like a live one. None when the copy is missing, corrupt, dated in the
    future or older than `max_age_seconds`. Never touches the network.
    """
    try:
        payload = json.loads(_retry_sharing_errors(lambda: _SHARED_CALENDAR_FILE.read_text(encoding="utf-8")))
        fetched_at = dt.datetime.fromisoformat(payload["fetched_at"])
        # The clock is read after the file, so a copy saved a moment ago is never "in the future".
        age_seconds = ((now or dt.datetime.now(dt.timezone.utc)) - fetched_at).total_seconds()
        if not 0 <= age_seconds <= max_age_seconds:
            return None
        events = _parse_raw_events(payload["events"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return (fetched_at, events) if events else None


# Impact levels FF uses in the feed
IMPACT_LEVELS = {"Low", "Medium", "High", "Holiday"}

# Shared with webapp/app.py's recently-resolved backfill filter — the
# single source of truth for "how do Low/Medium/High rank against each
# other," so a future impact tier (if FF ever adds one) only needs
# updating here, not re-derived at each call site.
#
# "Holiday" is deliberately NOT a key here — it ranks 0 via .get(...,0),
# same as any unrecognized tier, so it falls below every Low+ floor used
# across the codebase (calendar snapshot, event_history writes, dashboard
# cards). This is undocumented-but-intentional history: before this
# branch's USD-scoped event_history loop, a USD "Holiday" row still got
# an event_history row via the old unfiltered all_events loop; it no
# longer does. Believed fine/desirable (a holiday marker isn't a real
# release), just noting the behavior change here rather than silently.
IMPACT_RANK = {"Low": 1, "Medium": 2, "High": 3}


@dataclass
class EconomicEvent:
    title: str
    country: str          # e.g. "USD"
    impact: str            # Low / Medium / High
    event_time_utc: dt.datetime
    forecast: Optional[str] = None
    previous: Optional[str] = None
    actual: Optional[str] = None
    raw: dict = field(default_factory=dict, repr=False)
    # B8 (2026-10-27): the sigma of this title's PRIOR USD surprises, attached
    # by scoring/surprise_scale.with_surprise_sigma(); None = not enough
    # history (or not attached), usd_surprise_score() then uses the percent
    # method. Never serialized (_event_to_dict is unchanged).
    surprise_sigma: Optional[float] = None

    @property
    def event_time_local(self) -> dt.datetime:
        """Event time converted to SAST (Masood's local time)."""
        return self.event_time_utc.astimezone(LOCAL_TZ)

    @property
    def watch_from_local(self) -> dt.datetime:
        """When the pre-event probability window should start, in SAST."""
        return self.event_time_local - dt.timedelta(hours=PRE_EVENT_WINDOW_HOURS)

    def is_high_impact_usd(self) -> bool:
        return self.country == "USD" and self.impact == "High"

    def usd_surprise_score(self) -> Optional[float]:
        """
        Structured leading-indicator signal: how far this event's actual
        print came in vs. forecast, mapped to the same -1.0..+1.0
        USD-directional axis the lexicon sentiment scorer uses (see
        scoring/sentiment.py's module docstring for that convention).

        Returns None — never a fabricated 0.0 — if forecast/actual are
        missing/unparseable, or if this event's title isn't in
        EVENT_SURPRISE_DIRECTION. "No data" and "no surprise" are
        different things; only the latter should ever score as neutral.

        B6 (2026-10-22): None for any non-USD row too -- a foreign print
        under a US title is not a USD surprise.

        B8 (2026-10-27): standardized surprise. When surprise_sigma is a
        positive number (scoring/surprise_scale.py: the sigma of this title's
        prior USD surprises, >= MIN_PRIOR_SURPRISES_FOR_SIGMA of them), the
        miss is measured in sigmas, z = (actual - forecast) / sigma, and
        mapped with tanh(z * STANDARDIZED_SURPRISE_SENSITIVITY). Otherwise
        (short history, sigma not attached) the percent method below is
        unchanged. sigma > 0, so the sign of a surprise never flips; the
        country/title/parse gates above apply to both branches.
        """
        if self.country != "USD":
            return None
        direction = EVENT_SURPRISE_DIRECTION.get(self.title)
        if direction is None:
            return None

        forecast = _parse_numeric(self.forecast)
        actual = _parse_numeric(self.actual)
        if forecast is None or actual is None:
            return None

        sigma = self.surprise_sigma
        if isinstance(sigma, (int, float)) and math.isfinite(sigma) and sigma > 0:
            raw = math.tanh(((actual - forecast) / sigma) * STANDARDIZED_SURPRISE_SENSITIVITY)
            return raw if direction == "higher_bullish" else -raw

        if abs(forecast) > 1e-9:
            pct_diff = (actual - forecast) / abs(forecast)
        else:
            # Forecast of ~0 makes a percent-diff undefined/explosive
            # (e.g. forecast 0.0%, actual 0.1% would be an "infinite"
            # surprise) — fall back to the raw absolute diff instead.
            pct_diff = actual - forecast

        raw = math.tanh(pct_diff * SURPRISE_SENSITIVITY)
        return raw if direction == "higher_bullish" else -raw

    def __repr__(self) -> str:
        return (
            f"<EconomicEvent {self.title!r} [{self.country}/{self.impact}] "
            f"local={self.event_time_local.strftime('%Y-%m-%d %H:%M %Z')}>"
        )


def classify_surprise(event: "EconomicEvent") -> Optional[str]:
    """
    Literal actual-vs-forecast comparison for this event — "did the print
    come in above, below, or in line with what was forecast." Distinct
    from usd_surprise_score()'s USD-bullish/bearish-mapped magnitude:
    that answers "was this good or bad for the dollar," this answers "was
    the number itself higher or lower than expected," which for a
    'higher_bearish' indicator (e.g. Unemployment Rate) point in OPPOSITE
    directions from the bullish/bearish read.

    Reuses EVENT_SURPRISE_DIRECTION only as an is-this-title-tracked gate
    (same set of titles usd_surprise_score() recognizes) — not for its
    higher_bullish/higher_bearish values, which don't apply here.

    'in_line' means the actual equals the forecast at the forecast's own
    published precision (one rounding step, tick_of()); one tick off is
    'higher'/'lower'. Same rule as Stats (data_layer/surprise_side.side),
    owner ruling R2 2026-11-03; the old 5%-of-forecast band is retired.

    Returns 'higher', 'lower', 'in_line', or None — never a fabricated
    guess — when the title isn't tracked or forecast/actual don't parse.
    """
    if event.title not in EVENT_SURPRISE_DIRECTION:
        return None

    forecast = _parse_numeric(event.forecast)
    actual = _parse_numeric(event.actual)
    if forecast is None or actual is None:
        return None

    tick = tick_of(event.forecast)
    if tick is None:
        return None

    # Compare in whole ticks so float noise at B-scale values cannot flip a
    # one-tick difference into "in line" (side()'s _EPS is absolute).
    return {0: "in_line", 1: "higher", -1: "lower"}[side(actual / tick, forecast / tick, 1.0)]


def _parse_numeric(value: Optional[str]) -> Optional[float]:
    """
    Parses FF's forecast/actual strings ('0.2%', '-23K', '158.4', '3.4%')
    into a float. Handles %, K/M/B suffixes and thousands commas. Returns
    None for missing/unparseable values — never guesses.
    """
    if not value:
        return None
    s = value.strip().replace(",", "")
    if not s:
        return None

    multiplier = 1.0
    if s.endswith("%"):
        s = s[:-1]
    elif s and s[-1] in "Kk":
        multiplier = 1_000.0
        s = s[:-1]
    elif s and s[-1] in "Mm":
        multiplier = 1_000_000.0
        s = s[:-1]
    elif s and s[-1] in "Bb":
        multiplier = 1_000_000_000.0
        s = s[:-1]

    try:
        return float(s) * multiplier
    except ValueError:
        return None


def tick_of(value: Optional[str]) -> Optional[float]:
    """
    One rounding step of a published number, in _parse_numeric units: the
    smallest increment its last printed digit represents ("0.3%" -> 0.1,
    "225K" -> 1000.0, "7.23M" -> 10000.0, "-78.3B" -> 1e8, "52" -> 1.0).
    None for a missing/unparseable value. B8 (2026-10-27): used as the
    sigma floor (scoring/surprise_scale.py) and as the half-tick tolerance
    when comparing a FRED value with a stored one (data_layer/fred_history.py).
    """
    if _parse_numeric(value) is None:
        return None
    s = value.strip().replace(",", "")
    multiplier = 1.0
    if s.endswith("%"):
        s = s[:-1]
    elif s and s[-1] in "Kk":
        multiplier = 1_000.0
        s = s[:-1]
    elif s and s[-1] in "Mm":
        multiplier = 1_000_000.0
        s = s[:-1]
    elif s and s[-1] in "Bb":
        multiplier = 1_000_000_000.0
        s = s[:-1]
    decimals = len(s.split(".", 1)[1]) if "." in s else 0
    return multiplier * 10.0 ** -decimals


def _parse_event_datetime(raw_date: str) -> dt.datetime:
    """
    FF feed timestamps come as ISO 8601 strings, already UTC-offset aware
    (e.g. '2026-08-07T12:30:00-04:00' during EDT). We normalize to UTC.
    """
    parsed = dt.datetime.fromisoformat(raw_date)
    if parsed.tzinfo is None:
        # Fallback: assume US Eastern if no offset present (shouldn't happen with this feed)
        from config.settings import NY_TZ
        parsed = parsed.replace(tzinfo=NY_TZ)
    return parsed.astimezone(UTC_TZ)


def fetch_calendar(period: str = "thisweek", timeout: int = 15) -> list[EconomicEvent]:
    """
    Fetch the raw FF calendar feed. "thisweek" is the only period that
    exists — confirmed live and via research (see this module's
    docstring); "lastweek"/"nextweek" are rejected here explicitly rather
    than left to fail as a generic 404 from the network call, so the
    error tells you WHY instead of just that the request failed.
    """
    if period != "thisweek":
        raise ValueError(
            f"period {period!r} is not available — this feed only ever serves 'thisweek', "
            "confirmed live (plain 404, not an auth error) and via research; "
            "there is no historical/future-week endpoint to fetch from. "
            "See this module's docstring for the reconstruction workaround."
        )

    elapsed = _seconds_since_last_fetch()
    if elapsed is not None and elapsed < MIN_FETCH_INTERVAL_SECONDS:
        raise FetchCooldownError(
            f"skipping live fetch — last fetch (any caller/process) was {elapsed:.0f}s ago, "
            f"under the {MIN_FETCH_INTERVAL_SECONDS}s self-imposed cooldown. This is not a "
            "network failure — it's this project respecting FF's own stated rate limit "
            "(2 downloads/5min) across every process that calls fetch_calendar()."
        )

    now = dt.datetime.now(dt.timezone.utc)
    _record_fetch_attempt(now)  # before the network call — a failed request still counts against FF's limit

    resp = requests.get(FF_BASE_URL.format(period=period), timeout=timeout, headers={"User-Agent": "news-fundamental-engine/0.1"})
    resp.raise_for_status()
    raw_events = resp.json()
    events = _parse_raw_events(raw_events)
    if not isinstance(raw_events, list) or not events:  # a 200 with no calendar is a failed download, not a quiet week
        raise ValueError("calendar feed answered with no readable events")
    _save_shared_calendar(now, raw_events)
    return events


def _parse_raw_events(raw_events: list[dict]) -> list[EconomicEvent]:
    """The feed's raw rows as events; the one parser for a live download and for the shared copy."""
    events: list[EconomicEvent] = []
    for item in raw_events:
        try:
            event_time = _parse_event_datetime(item["date"])
        except (KeyError, ValueError):
            continue  # skip malformed entries rather than crash the whole fetch

        events.append(
            EconomicEvent(
                title=item.get("title", "").strip(),
                country=item.get("country", "").strip(),
                impact=item.get("impact", "").strip(),
                event_time_utc=event_time,
                forecast=item.get("forecast") or None,
                previous=item.get("previous") or None,
                actual=item.get("actual") or None,
                raw=item,
            )
        )
    return events


def filter_relevant_events(
    events: list[EconomicEvent],
    countries: tuple[str, ...] = ("USD",),
    min_impact: str = "High",
    extra_titles: frozenset[str] = frozenset(),
) -> list[EconomicEvent]:
    """
    Narrow the full calendar down to the events that actually matter for
    gold / US30 directional analysis — high-impact USD releases by default
    (NFP, CPI, FOMC, PCE, ISM, retail sales, etc.), plus any event whose
    exact title is in extra_titles regardless of its impact tier (a
    curated allowlist, e.g. config.settings.ACCUMULATOR_MEDIUM_ALLOWLIST —
    never a blanket lower threshold, which would dilute callers that rely
    on this function's default High-only behavior).
    """
    min_rank = IMPACT_RANK.get(min_impact, 3)

    return [
        e for e in events
        if e.country in countries and (IMPACT_RANK.get(e.impact, 0) >= min_rank or e.title in extra_titles)
    ]


def events_in_pre_window(events: list[EconomicEvent], now_utc: Optional[dt.datetime] = None) -> list[EconomicEvent]:
    """
    Of the given events, return those whose pre-event probability window
    (event_time - PRE_EVENT_WINDOW_HOURS) has already started and whose
    POST_RELEASE_GRACE_MINUTES post-release grace period hasn't fully
    elapsed yet — i.e. events we should currently be tracking.

    The grace period (not just event_time_utc as the hard cutoff) exists
    because a release's ACTUAL forecast-vs-actual figure and any real
    reaction coverage aren't available AT the event timestamp — only
    afterward. Without it, this function excluded an event the instant
    now_utc passed its timestamp, so the article-based accumulator could
    never capture real post-release coverage, only the pre-release run-up
    — a real gap, live-found 2026-08-26 (see POST_RELEASE_GRACE_MINUTES's
    comment in config/settings.py for the concrete case).
    """
    now_utc = now_utc or dt.datetime.now(UTC_TZ)
    active = []
    for e in events:
        window_start = e.event_time_utc - dt.timedelta(hours=PRE_EVENT_WINDOW_HOURS)
        window_end = e.event_time_utc + dt.timedelta(minutes=POST_RELEASE_GRACE_MINUTES)
        if window_start <= now_utc <= window_end:
            active.append(e)
    return active


if __name__ == "__main__":
    # Quick manual smoke test — requires network access to nfs.faireconomy.media
    all_events = fetch_calendar("thisweek")
    high_impact_usd = filter_relevant_events(all_events)
    print(f"Fetched {len(all_events)} total events, {len(high_impact_usd)} high-impact USD events this week.\n")
    for ev in high_impact_usd:
        print(ev)
        print(f"   watch from (SAST): {ev.watch_from_local.strftime('%Y-%m-%d %H:%M %Z')}")
