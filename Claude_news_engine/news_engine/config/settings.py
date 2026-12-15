"""
Central config for the fundamental news engine.
API keys are read from environment variables — never hardcode them here.
"""
import os
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# .env.example / README both document "copy to .env and fill in your
# keys," but nothing actually loaded that file — os.environ.get() alone
# only sees real process env vars, never a bare .env on disk. Found while
# wiring in Alpha Vantage: a key written to .env was silently never
# picked up. load_dotenv() here (no-ops harmlessly if .env doesn't exist)
# makes the documented workflow actually work.
load_dotenv()

# --- Timezones ---
# Masood is based in South Africa (SAST, UTC+2, no DST)
LOCAL_TZ = ZoneInfo("Africa/Johannesburg")
NY_TZ = ZoneInfo("America/New_York")     # most US macro releases are quoted in this tz
UTC_TZ = ZoneInfo("UTC")

# --- API keys (set these as environment variables before running) ---
ALPHA_VANTAGE_API_KEY = os.environ.get("ALPHA_VANTAGE_API_KEY", "")
APITUBE_API_KEY = os.environ.get("APITUBE_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
FRED_API_KEY = os.environ.get("FRED_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# --- Shock alerting (alerting/) LLM classification + notification policy ---
# Classification tries the providers in CLASSIFIER_PROVIDER_ORDER: a local
# Ollama model first, then Claude Haiku as the fallback. Both are bounded by
# short timeouts and a per-provider cooldown after a failure, so a dead
# provider (e.g. exhausted Anthropic credits, a hung request) never stalls
# the 2-minute poll cycle -- see alerting/llm_classify.py.
# Owner decision 2026-10-21 (B2 K8): Ollama first, Claude as fallback --
# Anthropic credits are exhausted, so Claude-first cost a failed call (and a
# cooldown wait) before every real classification. Unknown names are skipped.
CLASSIFIER_PROVIDER_ORDER: tuple[str, ...] = ("ollama", "claude")
CLAUDE_CLASSIFY_MODEL = "claude-haiku-4-5"
CLAUDE_TIMEOUT_SECONDS = 8.0
CLAUDE_COOLDOWN_MINUTES = 15       # skip Claude this long after any call failure
OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_CLASSIFY_MODEL = "llama3.2:3b"
OLLAMA_TIMEOUT_SECONDS = 45.0      # measured on this CPU-only box: warm ~4-5 s, cold load 17-40 s (slower while the disk is busy)
OLLAMA_NUM_CTX = 4096              # the prompt is ~1,200 tokens since B2 added country/US link (test_prompt_fits_the_ollama_context pins it). Ollama otherwise loads this model with a 131072-token context = an ~18 GB footprint (measured via `ollama ps`) -- unusable on a 16 GB machine, and it made cold loads far slower
OLLAMA_KEEP_ALIVE = -1           # -1 = never unload. Shock candidates can be hours apart, so any finite value means a cold load (and a timeout risk) on most calls; the 3B model costs ~3 GB of RAM
OLLAMA_COOLDOWN_MINUTES = 5
EARTHQUAKE_MIN_MAGNITUDE = 6.5  # earthquake headlines stating a magnitude below this are not alerted (alert audit 2026-10-15: six M5-6 alerts, no measurable move in XAUUSD/US30); a headline with no stated magnitude is never filtered
INCIDENT_URL_WINDOW_HOURS = 72.0  # B7 K9 (2026-10-22): URL memory -- a URL attached to an alert this recently marks a follow-up candidate and keeps its first age; also the seen_urls retention
INCIDENT_ENTITY_WINDOW_HOURS = 24.0  # B7 K10 (2026-10-22): same family + shared named place/actor links only this recently (owner range 24-48 h, tighter end)
TOPIC_DEDUP_WINDOW_HOURS = 72.0  # trade_policy / named-storm repeats merge into the earlier alert for this long; other categories keep the 24 h similarity-only window
OLLAMA_EXECUTABLE = r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"  # started with `serve` when a call is refused (the tray app is not a service; its auto-updater stops it, 2026-10-11)
OLLAMA_STARTUP_WAIT_SECONDS = 20.0  # how long one classification waits for a freshly started server to answer
# Total LLM wall-clock allowed per poll cycle. Once spent, remaining
# ambiguous candidates skip classification and go out as UNCLASSIFIED
# pushes immediately, so a news burst can't delay notifications past ~2 min.
LLM_CYCLE_BUDGET_SECONDS = 90.0
# Lowest severity pushed to Telegram. "Low" = every shock alert. A
# classification that fails on every provider is always pushed (as
# UNCLASSIFIED) regardless of this threshold, since its severity is unknown.
TELEGRAM_MIN_SEVERITY = "Low"

# Freshness bands (B2 K7), owner decision 2026-10-21: minutes between a story's
# first publication and our detection. <=5 Fresh, <=15 Delayed, <=60 Stale,
# above that Very stale. Shown on every alert; nothing is suppressed for age.
SHOCK_FRESH_MAX_MINUTES = 5
SHOCK_DELAYED_MAX_MINUTES = 15
SHOCK_STALE_MAX_MINUTES = 60

# B2 global_supply guard (smoke test 2026-10-21): the 3B local model tagged two
# Russia drone stories (a data centre, a drone base) us_link="global_supply",
# so the no-US-link cap never fired. The classifier's "global_supply" is now
# accepted only when the category is "energy" or the headline/summary contains
# one of these terms (whole word, case-insensitive, a plural "s"/"es" also
# matches); otherwise it becomes "none" (alerting/us_link.check_global_supply).
SHOCK_GLOBAL_SUPPLY_TERMS = (
    "oil", "crude", "brent", "wti", "gas", "lng", "opec", "pipeline", "refinery",
    "tanker", "shipping", "shipping lane", "strait", "hormuz", "bab el-mandeb",
    "red sea", "suez", "port", "chokepoint", "export ban", "embargo", "supply",
    # B2 review: plurals the s/es rule misses, plus fuel words seen in strike headlines
    "refineries", "supplies", "gasoline", "oilfield", "diesel", "fuel",
)

# --- FRED (St. Louis Fed) month-lookahead calendar source — READ-ONLY,
# comparison/logging use only, NOT wired into scoring or the live
# dashboard/accumulator pipelines (see docs/calendar-lookahead-source-research-2026-08-15.md
# and scripts/archive/compare_fred_lookahead.py). Forex Factory's feed only ever
# shows "thisweek" (data_layer/calendar_feed.py's docstring) — FRED's
# /fred/releases/dates endpoint is a genuinely free, official-source
# alternative for forward-looking RELEASE DATES (not forecast/consensus
# values — FRED doesn't have those, same gap every free source this
# project has checked has).
#
# Every rid below was live-verified 2026-08-15 by loading the actual FRED
# release page and confirming its title — not assumed from documentation.
# One release commonly covers several of this project's event titles
# (e.g. rid=10 "Consumer Price Index" covers CPI m/m, CPI y/y, Core CPI
# m/m, and Core CPI y/y all at once — FRED schedules the whole release,
# not each sub-series separately).
FRED_RELEASE_ID_BY_EVENT_TITLE = {
    "CPI m/m": 10, "CPI y/y": 10, "Core CPI m/m": 10, "Core CPI y/y": 10,          # Consumer Price Index
    "PPI m/m": 46, "Core PPI m/m": 46,                                             # Producer Price Index
    "Non-Farm Employment Change": 50, "Unemployment Rate": 50,                     # Employment Situation
    "Average Hourly Earnings m/m": 50,
    "ADP Non-Farm Employment Change": 194,                                         # ADP National Employment Report
    "Retail Sales m/m": 9,                                                         # Advance Monthly Sales for Retail and Food Services
    "Prelim GDP q/q": 53,                                                         # Gross Domestic Product
    "Core PCE Price Index m/m": 54,                                                # Personal Income and Outlays
    "Prelim UoM Consumer Sentiment": 91,                                           # Surveys of Consumers (Univ. of Michigan)
    "Unemployment Claims": 180,                                                    # Unemployment Insurance Weekly Claims Report
    "Import Prices m/m": 188,                                                      # U.S. Import and Export Price Indexes
    # "Federal Funds Rate" deliberately NOT mapped here — the Federal
    # Reserve's own FOMC calendar page (federalreserve.gov/monetarypolicy/
    # fomccalendars.htm, live-verified reachable, meeting dates published
    # a year+ ahead) is the more authoritative primary source for that
    # one event specifically; not worth a second, weaker path through FRED.
    #
    # Confirmed with NO FRED coverage (live-verified 2026-08-15, not left
    # unchecked): "ISM Manufacturing PMI" / "ISM Services PMI" — FRED is
    # actively REMOVING Institute for Supply Management data entirely
    # (confirmed via fred.stlouisfed.org/series/NAPM redirecting to a
    # "Data To Be Removed from FRED" notice). "Challenger Job Cuts" —
    # zero search results on FRED; it's private-source data (Challenger,
    # Gray & Christmas) FRED has never carried.
}

# FRED series ID + `units` param for data_layer/fred_actuals.py's live
# actual-value fallback (missing/late Forex Factory `actual` — see
# docs/superpowers/specs/2026-08-26-fred-actuals-fallback-design.md).
# Every (series_id, units) pair below was live-verified 2026-08-26 against
# the real FRED API, same discipline FRED_RELEASE_ID_BY_EVENT_TITLE above
# already requires — not assumed from series naming conventions.
#
# `units="pch"` (percent change from the prior period) for m/m-framed
# titles, `units="pc1"` (percent change from a year ago) for y/y-framed
# titles — FRED computes the percent change server-side, so no manual
# level-to-percent math is needed here.
#
# Deliberately NOT included (need a different, not-yet-designed `units`/
# formatting convention — raw level, absolute change, or annualized rate,
# not a plain percent change): "Non-Farm Employment Change" (FF reports an
# absolute count, e.g. "150K"), "Unemployment Rate" (FF reports the raw
# level, e.g. "4.4%", not a change), "Unemployment Claims" (raw weekly
# count), "Prelim GDP q/q" (FF's figure is an ANNUALIZED rate — FRED's
# GDPC1 with units="pch" gives the raw quarterly change, ~1/4 the
# annualized figure, which would silently write a wrong value),
# "Prelim UoM Consumer Sentiment" (raw index level), "ADP Nonfarm
# Employment Change" (no FRED series has been confirmed to actually match
# ADP's own monthly report).
FRED_SERIES_ID_BY_EVENT_TITLE = {
    "CPI m/m": ("CPIAUCSL", "pch"),
    "CPI y/y": ("CPIAUCSL", "pc1"),
    "Core CPI m/m": ("CPILFESL", "pch"),
    "Core CPI y/y": ("CPILFESL", "pc1"),
    "PPI m/m": ("PPIFIS", "pch"),
    "Core PPI m/m": ("PPIFES", "pch"),
    "Core PCE Price Index m/m": ("PCEPILFE", "pch"),
    "Retail Sales m/m": ("RSAFS", "pch"),
    "Average Hourly Earnings m/m": ("CES0500000003", "pch"),
    "Import Prices m/m": ("IR", "pch"),
}

# --- Contextual sentiment scoring (upgrade over the naive lexicon) ---
# R2 (docs/fundamental-analysis-swot-2026-08-14.md): ENABLE_FINBERT_SENTIMENT
# now defaults ON. The lexicon's one documented failure (BACKTEST_REPORT.md
# case #2 — "rate hike risk IF data surprises" scored as a flat +1.0
# declarative hawkish read) is a structural blind spot, not a fluke, and
# leaving the fix opt-in meant production ran with that blind spot active
# by default. FinBERT is local/free (no network per call, no API cost) and
# already gracefully falls back to the lexicon if torch/transformers
# aren't installed (scoring/finbert_sentiment.py's is_available() check) —
# defaulting it on costs nothing on a machine without the extra deps, and
# fixes a proven failure mode on one that has them. Still overridable via
# ENABLE_FINBERT_SENTIMENT=0 in the environment.
#
# ENABLE_LLM_SENTIMENT stays OPT-IN — unlike FinBERT it's a real per-call
# cost against a paid API, and this environment has no ANTHROPIC_API_KEY
# configured; defaulting a paid, keyless tier on would just silently no-op
# at best and isn't a decision to make without the user's consent either way.
ENABLE_FINBERT_SENTIMENT = os.environ.get("ENABLE_FINBERT_SENTIMENT", "1") != "0"
ENABLE_LLM_SENTIMENT = os.environ.get("ENABLE_LLM_SENTIMENT", "") == "1"

# Tiered fallback, cheapest/most-deterministic first:
#   1. native_sentiment on the article, if a vendor already supplied one
#      (Alpha Vantage / APITube) — unchanged, always wins if present.
#   2. FinBERT (local model, scoring/finbert_sentiment.py) — free, no
#      network per call, but only loads if `transformers`+`torch` are
#      installed (see requirements-contextual.txt). Silently skipped if
#      not installed — the lexicon fallback still works with zero extra
#      dependencies, preserving the "no API keys required to start" setup.
#   3. Claude API (scoring/llm_sentiment.py) — only called when FinBERT's
#      own top-class confidence is below CONTEXTUAL_CONFIDENCE_THRESHOLD
#      (genuinely ambiguous cases: hedged/conditional language is exactly
#      what should trigger this), or when FinBERT isn't installed at all
#      but ANTHROPIC_API_KEY is set. Costs money per call — kept as a
#      fallback for ambiguous cases specifically so it isn't called on
#      every article.
#   4. scoring/sentiment.py's keyword lexicon — final fallback, always
#      available, zero dependencies, zero cost. This is what runs today
#      if neither of the above is configured.
FINBERT_MODEL_NAME = "ProsusAI/finbert"

# FinBERT's positive/negative/neutral axis is a proxy for hawkish/dovish
# USD-directional sentiment, not a perfect match — it was trained on
# general financial-news sentiment, not specifically Fed-speak. Treating
# "positive economic data framing" as hawkish/USD-bullish and "negative"
# as dovish/USD-bearish is a real simplification, same honesty as US30's
# risk_sentiment mapping in probability_engine.py. Worth revisiting if
# backtest accuracy under FinBERT comes out weak relative to the lexicon.
CONTEXTUAL_CONFIDENCE_THRESHOLD = 0.6  # below this, FinBERT's own top-class probability is treated as "not sure enough" -> try the LLM fallback

LLM_SENTIMENT_MODEL = "claude-haiku-4-5-20251001"  # cheapest current model — this is a short classification call, not a reasoning task

# --- Instruments tracked ---
# A deliberately curated, cost-bounded instrument list — NOT the live
# dashboard's tracked-symbol list (webapp/store.py's tracked_symbols
# table, read dynamically by scripts/run_accumulator.py as of 2026-09-13).
# Used only where a fixed, hand-reviewed instrument set is the right
# choice on purpose: scripts/run_manual_sentiment_check.py and
# scripts/seed_historical_data.py (both cap real API-call budgets by
# instrument count) and webapp/history.py's aggregate stat rollups.
#
# usd_relationship was REMOVED from these entries 2026-09-13 — it used to
# be this dict's own hand-maintained copy of exactly what
# webapp.symbols.classify_symbol() already derives from a ticker's shape,
# and every real reader of it (scoring/probability_engine.py,
# webapp/history.py) now calls classify_symbol() directly instead. Keeping
# a second, unmaintained copy here risked silently drifting from the real
# one; XAUUSD/US30's values already always agreed with classify_symbol()'s
# own (inverse/risk_sentiment), so nothing about live scoring changes.
INSTRUMENTS = {
    "XAUUSD": {"label": "Gold"},
    "US30":   {"label": "Dow Jones / US30"},
}

# Dampening applied to "risk_sentiment" instruments (currently just US30) —
# a hawkish/dovish USD read is treated as a weaker, indirect driver for an
# equity index than it is for gold's cleaner inverse relationship. Shared
# by scoring/probability_engine.py's article-based path and
# webapp/scoring_service.py's essence-only path — was previously
# hardcoded as a duplicated 0.7 literal in both, a real DRY violation
# flagged in review and left unfixed until now. Still an unvalidated
# simplification, same honesty as INSTRUMENTS' usd_relationship choices —
# worth revisiting if US30 backtest accuracy comes out weak.
RISK_SENTIMENT_DAMPENING = 0.7

# --- Rolling window config ---
PRE_EVENT_WINDOW_HOURS = 72   # start forming probability 3 days before a scheduled event
POST_EVENT_REFRESH_MINUTES = 15  # how often to refresh sentiment after release, to catch indecision

# How long AFTER an event's release it stays eligible for article-based
# scoring (data_layer.calendar_feed.events_in_pre_window()'s upper bound)
# — real bug this fixes, live-found 2026-08-26: that function previously
# cut an event off the INSTANT now_utc passed event_time_utc, zero grace
# period, so the accumulator could never capture real post-release
# reaction coverage — only the pre-release run-up. Core PCE Price Index
# m/m released 12:30 UTC that day; the last article-based read on record
# was from 09:53 UTC, 2h41m EARLIER, and nothing updated afterward.
# scoring/backtest_accumulator.py's compute_accumulator_interval_seconds()
# already had its OWN post-release grace constant (used only to keep the
# polling INTERVAL tight after a release) — the two mechanisms disagreed
# with each other (one assumed continued scoring during this window, the
# other silently prevented it). Moved here, shared by both, so they can't
# drift apart again. Untuned starting value, same honesty as every other
# threshold in this codebase.
# 2026-12-15: the grace no longer leads to post-release SCORING —
# score_and_record_event() returns before any fetch or write once now >=
# event_time_utc (post-release rows were hindsight, and nothing consumed
# them). The window and the tight polling stay; they are harmless.
POST_RELEASE_GRACE_MINUTES = 30

# --- Scoring engine config ---
# Exponential time-decay half-life for article weighting — an article this
# many minutes old carries half the weight of a fresh one. Starting value,
# needs tuning once backtesting shows how fast pre-event sentiment actually
# moves markets vs. how fast it goes stale.
TIME_DECAY_HALF_LIFE_MINUTES = 360  # 6 hours

# Window used to split "recent" vs "older" articles for contradiction
# detection — if sentiment in the last RECENT_WINDOW_HOURS disagrees with
# sentiment from before that, the engine flags indecision/fluctuation.
RECENT_WINDOW_HOURS = 6

# Minimum |instrument_score| for a window's sentiment to count as a real
# directional lean rather than noise, used by the contradiction check.
CONTRADICTION_MIN_MAGNITUDE = 0.15

# The plain instrument_score threshold for BULLISH/BEARISH/NEUTRAL — an
# instrument_score whose magnitude is at or below this counts as NEUTRAL.
# Was an unnamed literal (0.02) inline in probability_engine.py's
# score_bundle() until the hysteresis fix below needed to reference it by
# name too.
DIRECTION_NEUTRAL_BAND = 0.02

# Extra margin (added to DIRECTION_NEUTRAL_BAND) instrument_score must
# clear before score_bundle() accepts a direction FLIP away from a known
# current_direction — real bug this fixes, live-investigated 2026-08-26:
# one event/instrument pair recorded 21 direction flips within 72h,
# oscillating in a ~47-54% probability band, because the plain
# DIRECTION_NEUTRAL_BAND threshold has no memory of the currently-
# recorded direction. Pure time-decay recomputation (no new article
# needed) was enough to cross that narrow line back and forth repeatedly,
# and each crossing got written and displayed as if new evidence had
# flipped the call — see probability_engine.py's _direction_for_score().
# Untuned starting value, same honesty as every other threshold in this
# codebase — 0.03 means DIRECTION_NEUTRAL_BAND + this = instrument_score
# must reach 0.05 in magnitude to flip OUT of a currently-recorded
# direction (bullish/bearish/neutral), vs. only 0.02 to enter that
# direction fresh (current_direction=None, e.g. this event's first-ever
# score) or to stay in a direction the plain read already agrees with.
DIRECTION_FLIP_HYSTERESIS_MARGIN = 0.03

# --- Source trust weighting (0-1), used in scoring engine later ---
# Placeholder starting weights — to be refined after backtest validation.
#
# IMPORTANT: these weights apply only to PRE-EVENT SCORING sources — i.e.
# sources that publish previews/expectations/positioning before a release.
# Official outcome feeds (Fed, BLS) are never scored for sentiment; they're
# ground truth used only by the backtest module to check what actually
# happened. Don't add them here — see data_layer/rss_sources.py for the
# tier split.
SOURCE_TRUST_WEIGHTS = {
    "alpha_vantage_news": 0.7,
    "apitube_news": 0.7,
    "rss_reuters_business": 0.85,   # wire service, fast + historically reliable
    "rss_cnbc_top_news": 0.6,
    "rss_cnbc_economy": 0.65,
    "rss_investing_com_forex": 0.55,  # broader syndication, mixed editorial quality
}

# --- Recurring event registry ---
# Every recurring USD release worth tracking (docs/fundamental-analysis-
# monthly-event-map-2026-09-02.md's ~55-event map), regardless of impact
# tier or whether it's scoreable today — a title with no
# EVENT_SURPRISE_DIRECTION entry yet is still registered here, its
# EVENT_INFLUENCE_LINKS links just stay dormant (can't resolve a
# surprise) until that config gap is closed separately. Title strings
# are best-effort standard Forex Factory naming, NOT independently
# verified against a live feed capture in this sandbox (same caveat
# EVENT_SURPRISE_DIRECTION's own recent additions carry) — re-verify
# each new title against the live feed (or the already-confirmed
# EVENT_SURPRISE_DIRECTION/ACCUMULATOR_MEDIUM_ALLOWLIST dicts, for
# titles already confirmed there) once this runs where FF is reachable.
#
# avg_interval_months is a real average cadence, not a coarse monthly/
# quarterly/annual label — FOMC is real-world ~8 meetings/year (~1.6
# months apart), not literally quarterly, so a coarse label would
# misapproximate it. CFTC COT positioning (weekly, but not a scheduled
# FF "release") is deliberately NOT registered here — it has its own
# separate data_layer.cot_positioning mechanism, unrelated to this
# calendar-title registry.
EVENT_REGISTRY: dict[str, dict] = {
    # --- Labor market ---
    "Non-Farm Employment Change": {"impact": "High", "avg_interval_months": 1.0},
    "Unemployment Rate": {"impact": "High", "avg_interval_months": 1.0},
    "Average Hourly Earnings m/m": {"impact": "High", "avg_interval_months": 1.0},
    "Average Hourly Earnings y/y": {"impact": "Medium", "avg_interval_months": 1.0},
    "Participation Rate": {"impact": "Low", "avg_interval_months": 1.0},
    "ADP Non-Farm Employment Change": {"impact": "Medium", "avg_interval_months": 1.0},
    "JOLTS Job Openings": {"impact": "Medium", "avg_interval_months": 1.0},
    "JOLTS Quits Rate": {"impact": "Low", "avg_interval_months": 1.0},
    "Challenger Job Cuts y/y": {"impact": "Low", "avg_interval_months": 1.0},
    "Unemployment Claims": {"impact": "Medium", "avg_interval_months": 0.23},
    "Continuing Claims": {"impact": "Low", "avg_interval_months": 0.23},
    "Labor Productivity q/q": {"impact": "Medium", "avg_interval_months": 3.0},  # FF's real title for the first (preliminary) reading -- "Nonfarm Productivity q/q" never matched any live row, confirmed 2026-09-02
    "Revised Unit Labor Costs q/q": {"impact": "Medium", "avg_interval_months": 3.0},  # FF's real title -- "Unit Labor Costs q/q" never matched any live row, confirmed 2026-09-02
    # --- Inflation ---
    "CPI m/m": {"impact": "High", "avg_interval_months": 1.0},
    "CPI y/y": {"impact": "High", "avg_interval_months": 1.0},
    "Core CPI m/m": {"impact": "High", "avg_interval_months": 1.0},
    "Core CPI y/y": {"impact": "High", "avg_interval_months": 1.0},
    "PPI m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Core PPI m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Import Prices m/m": {"impact": "Low", "avg_interval_months": 1.0},
    "Export Prices m/m": {"impact": "Low", "avg_interval_months": 1.0},
    "Core PCE Price Index m/m": {"impact": "High", "avg_interval_months": 1.0},
    "Core PCE Price Index y/y": {"impact": "High", "avg_interval_months": 1.0},
    "Prelim UoM Inflation Expectations": {"impact": "Low", "avg_interval_months": 1.0},
    # --- Growth & output ---
    "Prelim GDP q/q": {"impact": "High", "avg_interval_months": 3.0},
    "Final GDP q/q": {"impact": "Medium", "avg_interval_months": 3.0},
    "GDP Price Index q/q": {"impact": "Low", "avg_interval_months": 3.0},
    "ISM Manufacturing PMI": {"impact": "High", "avg_interval_months": 1.0},
    "ISM Manufacturing Prices": {"impact": "Medium", "avg_interval_months": 1.0},
    "ISM Manufacturing Employment": {"impact": "Low", "avg_interval_months": 1.0},
    "ISM Services PMI": {"impact": "High", "avg_interval_months": 1.0},
    "ISM Services Prices": {"impact": "Low", "avg_interval_months": 1.0},
    "S&P Global Manufacturing PMI Flash": {"impact": "Low", "avg_interval_months": 1.0},
    "S&P Global Manufacturing PMI": {"impact": "Low", "avg_interval_months": 1.0},
    "S&P Global Services PMI Flash": {"impact": "Low", "avg_interval_months": 1.0},
    "S&P Global Services PMI": {"impact": "Low", "avg_interval_months": 1.0},
    "Industrial Production m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Capacity Utilization Rate": {"impact": "Low", "avg_interval_months": 1.0},
    "Durable Goods Orders m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Core Durable Goods Orders m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Factory Orders m/m": {"impact": "Low", "avg_interval_months": 1.0},
    # --- Consumer & housing ---
    "Retail Sales m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Core Retail Sales m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "Personal Income m/m": {"impact": "Low", "avg_interval_months": 1.0},
    "Personal Spending m/m": {"impact": "Medium", "avg_interval_months": 1.0},
    "CB Consumer Confidence": {"impact": "Medium", "avg_interval_months": 1.0},
    "Prelim UoM Consumer Sentiment": {"impact": "Medium", "avg_interval_months": 1.0},
    "Final UoM Consumer Sentiment": {"impact": "Low", "avg_interval_months": 1.0},
    "Housing Starts": {"impact": "Low", "avg_interval_months": 1.0},
    "Building Permits": {"impact": "Low", "avg_interval_months": 1.0},
    "Existing Home Sales": {"impact": "Low", "avg_interval_months": 1.0},
    "New Home Sales": {"impact": "Low", "avg_interval_months": 1.0},
    "Pending Home Sales m/m": {"impact": "Low", "avg_interval_months": 1.0},
    "S&P/CS Composite-20 HPI y/y": {"impact": "Low", "avg_interval_months": 1.0},
    # --- Trade, inventories & policy ---
    "Trade Balance": {"impact": "Low", "avg_interval_months": 1.0},
    "Prelim Wholesale Inventories m/m": {"impact": "Low", "avg_interval_months": 1.0},  # FF's real title -- "Wholesale Inventories m/m" never matched any live row, confirmed 2026-09-02
    "Business Inventories m/m": {"impact": "Low", "avg_interval_months": 1.0},
    "FOMC Statement": {"impact": "High", "avg_interval_months": 1.6},  # real-world ~8 meetings/year, NOT literally quarterly
    "FOMC Press Conference": {"impact": "High", "avg_interval_months": 1.6},
    "FOMC Meeting Minutes": {"impact": "Medium", "avg_interval_months": 1.6},  # same meeting cadence, published ~3 weeks later each time
    "Federal Funds Rate": {"impact": "High", "avg_interval_months": 1.6},
}

# --- Influence graph ---
# Hand-curated, seeded from docs/fundamental-analysis-monthly-event-
# map-2026-09-02.md's §6 precursor chains — same authoring discipline as
# EVENT_SURPRISE_DIRECTION, not inferred or ML-scored. Tier-agnostic in
# structure: Low->Medium, Low->High, Medium->High, and High->High links
# all use the same {target: [(precursor, weight), ...]} shape — impact
# tier (EVENT_REGISTRY) is metadata used only to decide dashboard-score-
# or-not, never a structural constraint on which links are allowed.
#
# Absorbs and replaces the old hardcoded precursor-lookup dict.
#
# Links removed 2026-11-04 (owner decision) because the Causation Matrix
# workbook (docs/News_Engine_Causation_Matrix_v2.xlsx) contradicts or does
# not verify them. A removed link is not a zero weight: the pair stops being
# a precursor at all, because get_precursor_events_for() no longer fetches it.
#   - ADP -> NFP, Unemployment Rate, Average Hourly Earnings: tab
#     POC_NFP_Leading_Indicators REJECTS ADP as an NFP preview (47.7%
#     direction hit rate).
#   - JOLTS, Challenger -> NFP: same tab, Tier 2, Guessing, not sourced.
#     Initial claims, its one verified input, is the only NFP link left.
#   - ISM Manufacturing Prices, ISM Services Prices -> CPI m/m: tab
#     POC_CPI_Leading_Indicators, RESOLVED NEGATIVE (Cleveland Fed: the ISM
#     prices index predicts producer prices, not consumer prices).
#   - PPI, Core PPI -> CPI m/m, CPI y/y, Core CPI m/m, Core CPI y/y: tabs
#     POC_CPI_Leading_Indicators (Tier 2, Guessing) and
#     POC_PPI_Leading_Indicators (pass-through strength and lag secondary-
#     sourced only). There is no timing lead either: CPI came first in 11 of
#     12 cycles in 2026 (that tab claimed the opposite until 2026-12-15).
#   - CPI m/m, Core CPI m/m -> Core PCE Price Index m/m: tab POC_Core_PCE
#     downgraded same-month CPI to Tier 2 after its July 2026 test failed.
#   - CB Consumer Confidence, Prelim UoM Consumer Sentiment -> Retail Sales
#     m/m: tab POC_Retail_Sales REJECTS consumer confidence indexes (Croushore).
# Import Prices -> CPI m/m stays: unsourced, but not contradicted.
#
# Since B6 (2026-10-22) the float weight IS the precursor's trust weight
# (scoring.probability_engine._precursor_link_weight); PRECURSOR_TRUST_WEIGHT
# is only the fallback for unlinked pairs. Every value here is an untuned
# starting estimate, same honesty as every other confidence constant in
# this codebase.
EVENT_INFLUENCE_LINKS: dict[str, list[tuple[str, float]]] = {
    "Non-Farm Employment Change": [
        ("Unemployment Claims", 0.40),  # the workbook's one verified NFP input
    ],
    "Unemployment Rate": [
        ("Unemployment Claims", 0.40),
    ],
    "CPI m/m": [
        ("Import Prices m/m", 0.40),
    ],
    "FOMC Statement": [
        ("Non-Farm Employment Change", 0.50),   # High->High: labor strength shapes the Fed's read
        ("CPI m/m", 0.60),                       # High->High: inflation is the Committee's primary input
        ("Core PCE Price Index m/m", 0.65),      # High->High: the Fed's own preferred gauge
    ],
    "Federal Funds Rate": [
        ("Non-Farm Employment Change", 0.50),
        ("CPI m/m", 0.60),
        ("Core PCE Price Index m/m", 0.65),
    ],
    "Prelim GDP q/q": [
        ("Retail Sales m/m", 0.35),        # feeds the Personal Consumption Expenditures component
        ("Durable Goods Orders m/m", 0.30),  # feeds the Business Investment component
        ("Trade Balance", 0.20),            # feeds the Net Exports component
        ("ISM Manufacturing PMI", 0.30),
        ("ISM Services PMI", 0.30),
    ],
    "ISM Manufacturing PMI": [
        ("S&P Global Manufacturing PMI Flash", 0.45),
    ],
    "ISM Services PMI": [
        ("S&P Global Services PMI Flash", 0.45),
    ],
    "Industrial Production m/m": [
        ("ISM Manufacturing PMI", 0.40),
    ],
    "Durable Goods Orders m/m": [
        ("ISM Manufacturing PMI", 0.30),
    ],
    "Housing Starts": [
        ("Building Permits", 0.55),  # leading -> coincident, same publish cycle
    ],
    "Existing Home Sales": [
        ("Building Permits", 0.30),
        ("Housing Starts", 0.30),
    ],
    "New Home Sales": [
        ("Building Permits", 0.30),
        ("Housing Starts", 0.30),
    ],
}

# For each event TITLE (major or precursor), whether an actual print ABOVE
# forecast is USD-bullish ("higher_bullish") or USD-bearish
# ("higher_bearish"). Needed because the "beat = bullish" direction isn't
# uniform across indicator types (a higher unemployment rate is bearish,
# a higher CPI print is bullish).
EVENT_SURPRISE_DIRECTION = {
    "Non-Farm Employment Change": "higher_bullish",
    "ADP Non-Farm Employment Change": "higher_bullish",
    "Average Hourly Earnings m/m": "higher_bullish",
    "Unemployment Rate": "higher_bearish",
    "Unemployment Claims": "higher_bearish",
    "Challenger Job Cuts y/y": "higher_bearish",
    "CPI m/m": "higher_bullish",
    "CPI y/y": "higher_bullish",
    "Core CPI m/m": "higher_bullish",
    "Core CPI y/y": "higher_bullish",
    "PPI m/m": "higher_bullish",
    "Core PPI m/m": "higher_bullish",
    "Import Prices m/m": "higher_bullish",
    "ISM Manufacturing PMI": "higher_bullish",
    "Retail Sales m/m": "higher_bullish",
    # Added for dashboard coverage (final-review fix, Step 6). Titles are
    # best-effort standard Forex Factory naming — not independently
    # verified against a live feed capture in this environment, since the
    # feed isn't reachable from this sandbox (see data_layer/calendar_feed.py's
    # module docstring). Re-verify title strings exact-match once this runs
    # against the live feed.
    "Core PCE Price Index m/m": "higher_bullish",
    "Prelim GDP q/q": "higher_bullish",
    "ISM Services PMI": "higher_bullish",
    "Prelim UoM Consumer Sentiment": "higher_bullish",
    # "Federal Funds Rate" and "FOMC Statement" deliberately NOT added:
    # both are policy-decision/text events with no forecast-vs-actual
    # numeric pair for usd_surprise_score() to compare (FF publishes them
    # without a meaningful "forecast" field to beat/miss) — forcing a
    # mapping here would produce scores that are always None anyway, or
    # worse, a fabricated one from unrelated fields.
}

# Medium-impact USD titles genuinely worth accumulator (article-based)
# coverage despite Forex Factory's generic "Medium" tag — curated, not a
# blanket Medium+ threshold, to protect the accumulator's tuned signal
# budget from dilution. Grounded against the LIVE calendar's real impact
# tags (2026-08-14), not assumed: Unemployment Claims and Retail Sales
# m/m/Prelim UoM Consumer Sentiment were confirmed Medium (not High) on
# the actual feed. All three already have an EVENT_SURPRISE_DIRECTION
# entry. Excluded: Core Retail Sales m/m (redundant with Retail Sales
# m/m, no EVENT_SURPRISE_DIRECTION entry yet), Prelim UoM Inflation
# Expectations (no forecast field to compare against), any
# non-scheduled-print title (e.g. speeches).
ACCUMULATOR_MEDIUM_ALLOWLIST = frozenset({
    "Unemployment Claims",
    "Retail Sales m/m",
    "Prelim UoM Consumer Sentiment",
})

# Phrase-based lexicon for scoring/print_direction.py's print-surprise call
# — "will THIS release come in higher or lower than forecast," derived from
# article language, distinct from scoring/sentiment.py's general USD-
# directional lexicon. Initial 4 highest-traffic events (from
# EVENT_SURPRISE_DIRECTION) plus PPI m/m/Core PPI m/m (added ahead of the
# 2026-08-13 PPI release); an event title with no entry here always
# returns None from score_print_direction() — never a guessed call.
# Adding coverage for another event later is a config-only change here,
# no code changes required.
PRINT_SURPRISE_LEXICON = {
    "CPI m/m": {
        "higher": ["sticky inflation", "hotter than expected", "upside surprise", "inflation accelerat"],
        "lower": ["cooling inflation", "softer than expected", "downside surprise", "disinflation"],
    },
    "Core CPI m/m": {
        "higher": ["sticky core inflation", "hotter than expected", "upside surprise"],
        "lower": ["cooling", "softer than expected", "downside surprise"],
    },
    "Non-Farm Employment Change": {
        "higher": ["blowout jobs", "stronger than expected", "beat estimates", "hot jobs report"],
        "lower": ["weaker than expected", "missed estimates", "soft jobs report", "payrolls disappoint"],
    },
    "Unemployment Rate": {
        "higher": ["rate ticks up", "unemployment rises", "labor market cooling"],
        "lower": ["rate ticks down", "unemployment falls", "labor market tightening"],
    },
    "PPI m/m": {
        "higher": ["producer prices surge", "hotter than expected", "upside surprise", "wholesale prices rise"],
        "lower": ["producer prices cool", "softer than expected", "downside surprise", "wholesale prices fall"],
    },
    "Core PPI m/m": {
        "higher": ["producer prices surge", "hotter than expected", "upside surprise", "wholesale prices rise"],
        "lower": ["producer prices cool", "softer than expected", "downside surprise", "wholesale prices fall"],
    },
    # Added so CPI y/y, Core CPI y/y, and Unemployment Claims get a
    # print-direction call at all — without a lexicon entry here,
    # score_print_direction() never fires for a title, which means no
    # print_predictions row ever gets written for it and it can never
    # appear as a numeric row in the History tab, regardless of whether
    # event_history has a real resolved actual (surfaced 2026-08-14: real
    # CPI y/y/Core CPI y/y/Unemployment Claims actuals existed but were
    # invisible in the History tab for exactly this reason).
    "CPI y/y": {
        "higher": ["annual inflation accelerat", "yearly inflation hotter", "y/y inflation surprise to the upside", "inflation rate climbs"],
        "lower": ["annual inflation cools", "yearly inflation eases", "y/y inflation surprise to the downside", "disinflation continues"],
    },
    "Core CPI y/y": {
        "higher": ["annual core inflation accelerat", "yearly core inflation hotter", "sticky annual core inflation"],
        "lower": ["annual core inflation cools", "yearly core inflation eases", "core disinflation continues"],
    },
    "Unemployment Claims": {
        "higher": ["claims rise unexpectedly", "jobless claims jump", "layoffs increase", "claims surprise to the upside"],
        "lower": ["claims fall", "jobless claims decline", "layoffs ease", "claims surprise to the downside"],
    },
    # Added same day as the three above, same root cause: covered by
    # ACCUMULATOR_MEDIUM_ALLOWLIST and EVENT_SURPRISE_DIRECTION but had no
    # lexicon entry, so it could never produce a print_predictions row.
    "Prelim UoM Consumer Sentiment": {
        "higher": ["consumer sentiment improves", "confidence rises", "sentiment beats estimates", "upside surprise"],
        "lower": ["consumer sentiment falls", "confidence declines", "sentiment misses estimates", "downside surprise"],
    },
    # Same root cause again, surfaced 2026-08-26: Core PCE Price Index m/m
    # had a real, confirmed actual (0.2%, matched forecast) via
    # fill_missing_actuals.py, but was STILL invisible in the History tab —
    # no PRINT_SURPRISE_LEXICON entry meant score_print_direction() had
    # never once fired for it, so zero print_predictions rows existed to
    # join against, regardless of event_history having a real actual.
    "Core PCE Price Index m/m": {
        "higher": ["sticky core inflation", "hotter than expected", "upside surprise", "core inflation accelerat"],
        "lower": ["cooling core inflation", "softer than expected", "downside surprise", "core disinflation"],
    },
}

# Event-title-keyed relevance filter for data_layer/event_context.py's
# build_event_news_bundle(). The article pipeline has NO topic filtering at
# the fetch layer (every source is called with query="" — "return
# everything in the window", see news_feed.py/rss_sources.py) — a
# deliberate choice for events where the general macro news cycle IS the
# relevant news cycle, but it means events with a narrower true topic (a
# specific central bank decision, not "any USD macro news today") can pick
# up off-topic articles from the same broad feed. Confirmed live
# 2026-08-19: unrelated Apple/Nvidia headlines showed up in FOMC Meeting
# Minutes' top-3 contributing articles for XAUUSD.
#
# An article is kept if its title+summary contains ANY keyword below
# (case-insensitive whole-word match, FIX 2026-11-03), for its event's title. Same
# fail-open contract as PRINT_SURPRISE_LEXICON: an event title with NO
# entry here gets NO filtering at all — guessing a keyword list for an
# event nobody's curated risks silently dropping genuinely relevant
# coverage, worse than the noise it would remove. Config-only to extend to
# another event title, no code changes required.
#
# CPI's four Forex Factory title variants (headline/core x m/m/y/y) added
# 2026-09-11 (docs/fundamental-analysis-review-2026-09-11.md P0 #3): the
# same class of bug already fixed for FOMC — CPI had zero topic filtering,
# so the live Aug-12 2026 run's top-weighted "contributions" turned out to
# be pure noise unrelated to CPI (UAE-Germany investment deal, a Nubank
# product launch, an OpenAI product launch — none scored any real USD
# sentiment, confirming dilution, not a lexicon/FinBERT framing gap, per
# the diagnosis this fix is based on). Same list across all four titles —
# they're framing variants of the same underlying BLS release, same
# reasoning as the FOMC family below sharing one list across its variants.
_CPI_RELEVANCE_KEYWORDS = [
    "cpi", "consumer price index", "consumer prices", "inflation", "inflationary", "core inflation",
    "headline inflation", "price index", "cost of living", "disinflation",
    "bureau of labor statistics", "core cpi", "consumer inflation",
]

# 2026-09-17: "powell" alone is now stale (Kevin Warsh confirmed as Fed
# Chair 2026-05-13, per Layer1_Event_to_USD's 2026-05-13-FED-CHAIR-VOTE
# row) — both names kept so historical Powell-era coverage and current
# Warsh-era coverage both match, same "never drop real coverage" reasoning
# as everything else in this dict.
# B6 (2026-10-22), FIX (2026-11-03): the Fed co-term, other-asset and US-subject rules live in data_layer/subject_rules.py.
# Matching is whole-word since FIX, so a longer word needs its own entry ("fed chairman", "central bankers", "inflationary", "recessionary").
_FOMC_RELEVANCE_KEYWORDS = [
    "fomc", "federal reserve", "federal funds rate", "fed rate", "fed chair", "fed chairman",
    "fed meeting", "fed minutes", "interest rate decision", "monetary policy",
    "rate hike", "rate cut", "powell", "warsh", "dot plot", "central bank", "central bankers",
    "fed press conference", "economic projections",
]

# 2026-09-17 audit finding: EVENT_RELEVANCE_KEYWORDS_BY_TITLE only covered
# the FOMC family and CPI — every other real tracked event title (13+)
# fell through _filter_relevant()'s fail-open path (data_layer/event_context.py)
# with NO topic filtering at all, since fetching itself is event-agnostic
# (query="" everywhere — see that module's docstring). Live-confirmed via
# real top_contributions_json rows in scoring/backtest_log.db: a Chipotle
# restaurant-opening article contributed 2.3% weight and +0.84 USD
# sentiment to a real Non-Farm Employment Change score; a Huntington Bank
# CEO-succession article contributed to Retail Sales m/m; a TSMC revenue
# article contributed to PPI m/m — none topically related to the event
# they were scored against. This batch closes that gap for every real
# tracked title. Grouped the same way CPI/FOMC's own variants already are
# — shared list across framing variants of the same underlying release,
# not because filtering leniency differs across variants.
_JOBS_RELEVANCE_KEYWORDS = [
    "non-farm payroll", "nonfarm payroll", "payrolls", "jobs report",
    "unemployment rate", "unemployment claims", "jobless claims",
    "labor market", "hiring", "layoffs", "job cuts", "average hourly earnings",
    "wage growth", "bureau of labor statistics", "employment situation",
]
_PPI_RELEVANCE_KEYWORDS = [
    "ppi", "producer price index", "producer prices", "wholesale inflation",
    "wholesale prices", "import prices", "input costs", "bureau of labor statistics",
]
_ISM_RELEVANCE_KEYWORDS = [
    "ism", "institute for supply management", "manufacturing pmi", "services pmi",
    "purchasing managers", "factory activity", "manufacturing activity",
    "prices paid",
]
_RETAIL_SALES_RELEVANCE_KEYWORDS = [
    "retail sales", "consumer spending", "consumer demand", "store sales",
]
_GDP_RELEVANCE_KEYWORDS = [
    "gdp", "gross domestic product", "economic growth", "gdp nowcast",
    "economic output", "recession", "recessionary", "gdp report",
]

# Only the groups confirmed to actually need it (the ones this project
# tracks Tier1/accumulator predictions for) are populated — an event title
# added later with no entry here still fails open per
# data_layer/event_context.py's own documented contract, same "absent, not
# fabricated" reasoning as the rest of this pipeline.
EVENT_RELEVANCE_KEYWORDS_BY_TITLE = {
    "FOMC Meeting Minutes": _FOMC_RELEVANCE_KEYWORDS,
    "FOMC Statement": _FOMC_RELEVANCE_KEYWORDS,
    "Federal Funds Rate": _FOMC_RELEVANCE_KEYWORDS,
    "FOMC Press Conference": _FOMC_RELEVANCE_KEYWORDS,
    "FOMC Economic Projections": _FOMC_RELEVANCE_KEYWORDS,
    "Fed Chairman Warsh Speaks": _FOMC_RELEVANCE_KEYWORDS,
    "CPI m/m": _CPI_RELEVANCE_KEYWORDS,
    "CPI y/y": _CPI_RELEVANCE_KEYWORDS,
    "Core CPI m/m": _CPI_RELEVANCE_KEYWORDS,
    "Core CPI y/y": _CPI_RELEVANCE_KEYWORDS,
    "Non-Farm Employment Change": _JOBS_RELEVANCE_KEYWORDS,
    "ADP Non-Farm Employment Change": _JOBS_RELEVANCE_KEYWORDS,
    "Average Hourly Earnings m/m": _JOBS_RELEVANCE_KEYWORDS,
    "Unemployment Rate": _JOBS_RELEVANCE_KEYWORDS,
    "Unemployment Claims": _JOBS_RELEVANCE_KEYWORDS,
    "Challenger Job Cuts y/y": _JOBS_RELEVANCE_KEYWORDS,
    "Prelim Benchmark Payrolls Revision": _JOBS_RELEVANCE_KEYWORDS,
    "PPI m/m": _PPI_RELEVANCE_KEYWORDS,
    "Core PPI m/m": _PPI_RELEVANCE_KEYWORDS,
    "Import Prices m/m": _PPI_RELEVANCE_KEYWORDS,
    "ISM Manufacturing PMI": _ISM_RELEVANCE_KEYWORDS,
    "ISM Services PMI": _ISM_RELEVANCE_KEYWORDS,
    "Retail Sales m/m": _RETAIL_SALES_RELEVANCE_KEYWORDS,
    "Core Retail Sales m/m": _RETAIL_SALES_RELEVANCE_KEYWORDS,
    "Prelim GDP q/q": _GDP_RELEVANCE_KEYWORDS,
    "Advance GDP q/q": _GDP_RELEVANCE_KEYWORDS,
    "GDP q/q": _GDP_RELEVANCE_KEYWORDS,
    "Core PCE Price Index m/m": [
        "pce", "personal consumption expenditures", "core pce", "fed's preferred inflation gauge",
        "fed's preferred inflation measure", "inflation gauge",
    ],
    "Prelim UoM Consumer Sentiment": [
        "consumer sentiment", "university of michigan", "umich", "consumer confidence",
        "consumer expectations",
    ],
}

# B6 (2026-10-22, audit AUD-P0-1 / AS-04, owner decision 8): the subject
# rules in data_layer/subject_rules.py apply per relevance FAMILY, not per
# title. The family map is built by identity from the shared keyword lists
# above, so a title added to EVENT_RELEVANCE_KEYWORDS_BY_TITLE with an
# existing list joins that family automatically. Titles with their own
# inline list (Core PCE, UoM) are absent here and read as "other".
_RELEVANCE_FAMILY_LISTS: tuple[tuple[str, list[str]], ...] = (
    ("fomc", _FOMC_RELEVANCE_KEYWORDS),
    ("cpi", _CPI_RELEVANCE_KEYWORDS),
    ("jobs", _JOBS_RELEVANCE_KEYWORDS),
    ("ppi", _PPI_RELEVANCE_KEYWORDS),
    ("ism", _ISM_RELEVANCE_KEYWORDS),
    ("retail_sales", _RETAIL_SALES_RELEVANCE_KEYWORDS),
    ("gdp", _GDP_RELEVANCE_KEYWORDS),
)
RELEVANCE_FAMILY_BY_TITLE: dict[str, str] = {
    title: family
    for title, keywords in EVENT_RELEVANCE_KEYWORDS_BY_TITLE.items()
    for family, family_keywords in _RELEVANCE_FAMILY_LISTS
    if keywords is family_keywords
}
FOMC_FAMILY_TITLES: frozenset[str] = frozenset(
    title for title, family in RELEVANCE_FAMILY_BY_TITLE.items() if family == "fomc"
)
CPI_FAMILY_TITLES: frozenset[str] = frozenset(
    title for title, family in RELEVANCE_FAMILY_BY_TITLE.items() if family == "cpi"
)

# Fed officials whose surname alone counts as a Fed co-term (subject_rules.names_fed).
# Roster as of 2026-10-22. Cook, Williams and Collins are left out on purpose
# (Tim Cook, Serena Williams, ...); "Fed's Cook" / "New York Fed's Williams"
# still match through "fed".
FED_OFFICIAL_SURNAMES: tuple[str, ...] = (
    "warsh", "powell", "waller", "bowman", "jefferson", "barr", "miran",
    "goolsbee", "kashkari", "musalem", "hammack", "bostic", "barkin", "daly",
    "schmid", "logan", "paulson", "kugler",
)

# Fallback trust weight for a precursor with no authored EVENT_INFLUENCE_LINKS
# weight toward its target (B6, 2026-10-22: linked pairs use their own weight).
# Kept high for a precursor's structured surprise contribution,
# since it's a real released number rather than lexicon-guessed text, but
# not 1.0: the higher_bullish/higher_bearish direction mapping above is
# itself a simplification (e.g. a beat that's already fully priced in
# shouldn't move markets the same as a genuine surprise, which this can't
# tell apart).
PRECURSOR_TRUST_WEIGHT = 0.9

# Trust weight for THIS occurrence's print-direction call
# (scoring/print_direction.py's score_print_direction()) when blended into
# score_bundle() — below PRECURSOR_TRUST_WEIGHT (a real released number for
# a DIFFERENT event, near-certain) since this is inference about a number
# that hasn't printed yet, even though it's already an aggregate read
# across the whole article bundle.
PRINT_CALL_TRUST_WEIGHT = 0.5

# Trust weight for the event's historical beat/miss streak
# (webapp/trend.py's compute_trend_signal()) when blended into
# score_bundle() — weaker than PRINT_CALL_TRUST_WEIGHT, since a streak is
# a pattern over PAST events, not evidence about this one.
TREND_STREAK_TRUST_WEIGHT = 0.3

# Minimum confirmed (non-pending) historical occurrences required before
# the trend streak contributes to scoring AT ALL — enforced by
# scoring/backtest_accumulator.py before it ever calls
# webapp.trend.compute_trend_signal(). Below this, zero contribution, not
# a low-weight one. Deliberately stricter than webapp/trend.py's own
# MIN_CONFIRMED_ROWS_FOR_A_TREND=2 (which only gates the DISPLAY string) —
# trusting a 2-3 event pattern to nudge a live prediction is a bigger
# claim than merely showing it on a dashboard.
MIN_OCCURRENCES_FOR_TREND_PRIOR = 3

# Precursors use their OWN, much slower time-decay half-life than article
# sentiment. A structured forecast-vs-actual print doesn't go "stale"
# minute to minute the way news chatter does — ADP's number is exactly as
# informative right before NFP as it was the moment it printed. Reusing
# TIME_DECAY_HALF_LIFE_MINUTES (6h, tuned for ephemeral text) would crush
# a 2-day-old precursor to near-zero weight for no real reason. Set equal
# to PRE_EVENT_WINDOW_HOURS in minutes so a precursor barely decays across
# the whole window it's eligible to be found in.
PRECURSOR_TIME_DECAY_HALF_LIFE_MINUTES = PRE_EVENT_WINDOW_HOURS * 60

# --- Kalshi prediction-market integration ---
# Kalshi (kalshi.com) is a CFTC-regulated prediction-market exchange with
# free, unauthenticated public market-data access. Confirmed live this
# session: real, active series exist for 15 of this system's 19 tracked
# high-impact USD events, but 7 of the 15 (6 here plus FOMC below) use a
# DATE-based Kalshi ticker (a week-ending date, a specific release date,
# or a specific FOMC meeting date) rather than a month, which
# data_layer/kalshi_feed.py's _resolve_event_ticker() — month-suffix
# matching only — cannot correctly resolve; it would either never match
# (fail closed, silently dead) or, worse, match wrong. Those 7 are
# deliberately dropped from live coverage below, leaving 9 genuinely
# resolvable month-only-ticker events. Config-only-to-extend, same
# pattern as PRINT_SURPRISE_LEXICON — an event title with no entry here
# never triggers a Kalshi lookup at all.
KALSHI_SERIES_BY_EVENT_TITLE = {
    "Non-Farm Employment Change": "KXPAYROLLS",
    "ADP Non-Farm Employment Change": "KXADP",
    "Unemployment Rate": "KXU3",
    "CPI m/m": "KXCPI",
    "CPI y/y": "KXCPIYOY",
    "Core CPI m/m": "KXCPICORE",
    "Core CPI y/y": "KXCPICOREYOY",
    "ISM Manufacturing PMI": "KXISMPMI",
    "Core PCE Price Index m/m": "KXPCECORE",
}
# Confirmed with NO usable Kalshi coverage AT ALL (verified live, not
# left unchecked): Average Hourly Earnings m/m (Kalshi's closest match
# prices a different, inflation-adjusted metric), Core PPI m/m and
# Import Prices m/m (no matching series exists), ISM Services PMI
# (series exists but has zero markets currently listed — dormant).
# These four simply have no entry here and never will unless Kalshi
# lists new markets.

# R4 (docs/fundamental-analysis-swot-2026-08-14.md): the 6 series below
# ticket a specific RELEASE DATE (`-{yy}{MON}{DD}`, e.g.
# "KXUSRETAIL-26AUG14"), not a month — live-verified 2026-08-14 against
# Kalshi's real /events response for each series. Resolved via
# data_layer.kalshi_feed.get_market_read_by_date() /
# _resolve_event_ticker_by_date(), a separate path from the month-suffix
# matching KALSHI_SERIES_BY_EVENT_TITLE above uses. All six already have
# an EVENT_SURPRISE_DIRECTION entry — no new direction-mapping needed.
KALSHI_DATE_TICKETED_SERIES_BY_EVENT_TITLE = {
    "Unemployment Claims": "KXJOBLESSCLAIMS",
    "Prelim GDP q/q": "KXGDP",
    "Prelim UoM Consumer Sentiment": "KXUSMICHCSP",
    "Challenger Job Cuts y/y": "KXCHCUTS",
    "PPI m/m": "KXUSPPI",
    "Retail Sales m/m": "KXUSRETAIL",
}

# FOMC/Federal Funds Rate is a discrete cut/hold/hike DECISION, not a
# continuous forecast-vs-actual number — it can't reuse
# EVENT_SURPRISE_DIRECTION's convention, so it gets its own small,
# parallel mapping. Mutually exclusive with KALSHI_SERIES_BY_EVENT_TITLE
# and KALSHI_DATE_TICKETED_SERIES_BY_EVENT_TITLE per title — an event
# title matches at most one of the three dicts.
RATE_DECISION_DIRECTION = {
    "hike": "bullish",
    "hold": "neutral",
    "cut": "bearish",
}
# R4: RE-ENABLED, correcting a real classification bug. This was
# previously emptied on the belief that KXFED is ticketed to a specific
# FOMC MEETING DATE (e.g. "-26mar19") — live-verified 2026-08-14 against
# Kalshi's real /events?series_ticker=KXFED response and that's WRONG:
# real tickers are month-only (e.g. "KXFED-26SEP", "KXFED-26JUL",
# "KXFED-26JUN"), the exact same shape _resolve_event_ticker() (the
# MONTH-ticketed path) already handles — no new date-ticket resolution
# was actually needed for FOMC. scoring/backtest_accumulator.py's
# _read_kalshi_signal() resolves this via the month-ticketed path, using
# event.previous as a target_strike fallback when event.forecast doesn't
# parse (Forex Factory's Federal Funds Rate row doesn't reliably carry a
# numeric forecast for a hold-expected meeting).
KALSHI_RATE_DECISION_SERIES = {"Federal Funds Rate": "KXFED"}

# A Kalshi market whose open_interest is below this floor is treated as
# NO signal at all — same "contribute nothing, not a diluted nudge"
# pattern already used for in_line print calls and thin trend history.
# Protects the highest-trust-weight contribution in the system from
# being driven by an illiquid, easily-skewed price (observed live: some
# Kalshi strikes currently show zero 24h volume).
MIN_KALSHI_OPEN_INTEREST = 10.0

# Trust weight for a Kalshi market read when blended into score_bundle()
# — above PRECURSOR_TRUST_WEIGHT (0.9), since this prices real money
# directly on the EXACT event being scored, not a related-but-different
# one via a structured surprise.
KALSHI_TRUST_WEIGHT = 0.95

# How many "percent-surprise units" it takes to saturate the surprise
# score toward +-1.0 — same tanh-saturation idea as _score_to_probability's
# k. Untuned placeholder, same honesty caveat as every other fixed
# constant in this file: needs real backtest data to calibrate.
SURPRISE_SENSITIVITY = 3.0

# B8 (2026-10-27) standardized surprise (scoring/surprise_scale.py): a USD
# surprise is measured in units of that indicator's own typical miss — the
# sample standard deviation of its last SURPRISE_SIGMA_MAX_HISTORY PRIOR
# surprises (actual - forecast, USD rows strictly before the release) — so
# NFP, CPI and claims land on one comparable scale. Below
# MIN_PRIOR_SURPRISES_FOR_SIGMA priors, usd_surprise_score() keeps the
# percent method above. The z is mapped with tanh(z * STANDARDIZED_SURPRISE_
# SENSITIVITY) (1 sigma -> 0.46, 2 sigma -> 0.76, 3 sigma -> 0.91): untuned,
# same caveat as SURPRISE_SENSITIVITY. Stats and classify_surprise() (one
# rounding step = in line, data_layer/surprise_side.py) do not
# use any of this.
MIN_PRIOR_SURPRISES_FOR_SIGMA = 6
SURPRISE_SIGMA_MAX_HISTORY = 24
STANDARDIZED_SURPRISE_SENSITIVITY = 0.5

# --- Sample-size-aware probability ceiling (R3, docs/fundamental-analysis-swot-2026-08-14.md) ---
# BACKTEST_REPORT.md's own conclusion flagged this: several "correct"
# calls only reached 1%/88%/98% probability from 2-3 signal-bearing
# articles — the sigmoid's k=2.5 saturates toward near-certainty from a
# thin sample regardless of whether that sample is representative.
# scoring/probability_engine.py's agreement x coverage math (see
# _agreement_and_coverage()) already discounts CONFIDENCE for a thin or
# disagreeing sample, but nothing discounted the raw PROBABILITY itself —
# a thin-but-UNANIMOUS sample still produced a 99% probability with 100%
# confidence. This caps how far probability can move from 50% until
# enough signal-bearing weight (articles + structured contributions
# combined) has accumulated, independent of the confidence discount.
# Untuned starting values, same honesty as every other constant in this
# file — needs revisiting once real backtest data exists (see R8).
THIN_SAMPLE_SIGNAL_THRESHOLD = 3     # fewer than this many signal-bearing contributions is "thin"
THIN_SAMPLE_PROBABILITY_CAP = 0.80   # fallback cap for any thin count not explicitly graduated below

# Graduated thin-sample cap (docs/fundamental-analysis-review-2026-09-11.md
# P0 #1): the flat THIN_SAMPLE_PROBABILITY_CAP above gave n=1 and n=2 the
# SAME 0.80 ceiling — root cause of the FOMC Meeting Minutes miss
# (2026-08-19, article_count=1, hit 80% probability AND 100% confidence,
# both at their ceilings, and was wrong). n=1 is a materially thinner read
# than n=2; the cap should reflect that, not treat them identically.
# Untuned starting values, same honesty as THIN_SAMPLE_PROBABILITY_CAP —
# needs revisiting once real backtest data exists at each count.
THIN_SAMPLE_PROBABILITY_CAP_BY_SIGNAL_COUNT = {
    1: 0.60,
    2: 0.70,
}

# Confidence sample-size floor (same review, P0 #2): agreement x coverage
# alone can't distinguish "1 of 1 signal-bearing contribution agrees" from
# "10 of 10 agree" — both trivially hit 1.0. This multiplies confidence by
# a saturating function of raw signal count so a single-article call can
# no longer reach ceiling confidence purely because that one article
# agreed with itself. Applied alongside the existing confidence
# multipliers (MACRO_BACKDROP_DISAGREEMENT_CONFIDENCE_MULTIPLIER etc.),
# never touches probability or direction — same discipline every other
# confidence-only modifier in this file already follows.
MIN_CONFIDENT_SAMPLE_SIZE = 4   # signal count at which this floor stops discounting confidence at all

# --- Macro-backdrop cross-check (R5, docs/fundamental-analysis-swot-2026-08-14.md) ---
# The engine's single biggest identified design gap: every prior signal
# derived from either headline text or a tracked event's own
# forecast-vs-actual surprise — nothing independently checked where the
# dollar/rates market was already positioned. data_layer/macro_backdrop.py
# (DTWEXBGS trade-weighted dollar index + DFII10 10yr real yield, both
# live-verified 2026-08-16) supplies that independent read.
#
# Deliberately a CONFIDENCE modifier only, never a direction override —
# same discipline THIN_SAMPLE_PROBABILITY_CAP already established: no
# real backtested trust weight exists for this signal yet (unlike
# Kalshi/precursor weights, which at least have this project's own
# backtest history behind them), so it's not blended into
# aggregate_usd_sentiment as a weighted vote — it can only pull
# confidence DOWN on a clear disagreement, exactly like a weak
# agreement/coverage read already does, never invent a wrong-direction
# call. Untuned starting value, needs revisiting once real backtest data
# exists.
MACRO_BACKDROP_DISAGREEMENT_CONFIDENCE_MULTIPLIER = 0.7

# --- Fundamental signals batch (docs/superpowers/specs/2026-09-02-fundamental-signals-batch-design.md) ---
# Three more confidence-only modifiers, same discipline as
# MACRO_BACKDROP_DISAGREEMENT_CONFIDENCE_MULTIPLIER above: none of these
# are blended into aggregate_usd_sentiment as a weighted vote (no
# backtested trust weight exists for any of them yet) — each can only
# discount CONFIDENCE, never invent or override a direction. All three
# are untuned starting values, needs revisiting once real backtest data
# exists.

# COT positioning crowding (scoring/probability_engine.py's
# _check_cot_crowding()): dampens confidence when speculative USD Index
# futures positioning is BOTH extreme AND aligned with this read's own
# direction — a crowded trade in the same direction as the call is a
# caution signal, the opposite polarity from the disagreement-based
# checks below.
COT_CROWDING_CONFIDENCE_MULTIPLIER = 0.85

# Equity risk-sentiment leg (scoring/probability_engine.py's
# _check_equity_risk_sentiment()): dampens confidence when an equity
# index's trend clearly disagrees with a risk_sentiment-mapped
# instrument's own score (today: US30 only) — same disagreement-based
# discount pattern as the macro backdrop check above.
EQUITY_RISK_DISAGREEMENT_CONFIDENCE_MULTIPLIER = 0.7

# Oil single-day shock flag (scoring/probability_engine.py's
# _check_oil_shock()): dampens confidence whenever a sharp single-session
# oil move fires, regardless of direction or agreement with anything else
# — a "treat this call with extra caution, something sharp just happened
# outside the tracked calendar" flag, not an agree/disagree comparison.
OIL_SHOCK_CONFIDENCE_MULTIPLIER = 0.8

# Confidence dampener when 2+ of a target event's linked, CONFIRMED
# precursors (config.settings.EVENT_INFLUENCE_LINKS) disagree in USD
# direction — a genuine conflict within the target's own precursor
# chain, distinct from _detect_contradiction() (article-only,
# recent-vs-older narrative shift) and _check_macro_backdrop() (compares
# against an EXTERNAL dollar/rates read, not other precursors). Same
# untuned-starting-value honesty as every other confidence multiplier
# here, calibrated later against real backtest data.
PRECURSOR_CHAIN_CONFLICT_CONFIDENCE_MULTIPLIER = 0.75

# --- Correlation/redundancy discount (2026-08-16 follow-up to the R5 review) ---
# _weighted_aggregate()/_agreement_and_coverage() previously treated every
# article contribution as independent evidence — the same standard
# critique the dynamic-factor-model / Bayesian-model-averaging /
# Superforecasting literature all make of naive weighted averaging: a
# wire story and its syndicated rewrite on a second outlet aren't two
# confirmations, they're one fact counted twice. This is a discount on
# the EXISTING weighted-aggregate math, not a new model — right-sized for
# this engine's small per-event contribution count (typically well under
# 10), not a full PCA/factor-model (that's the right tool for hundreds of
# correlated series, not this).
#
# Both conditions are required together — time proximity alone (two
# genuinely different stories breaking the same hour) isn't enough, and
# matched-term overlap alone (two different stories that both happen to
# say "inflation") isn't enough either. Untuned starting values, same
# honesty as every other threshold constant in this file.
REDUNDANCY_TIME_PROXIMITY_MINUTES = 90     # articles further apart than this are never compared for redundancy
REDUNDANCY_TERM_OVERLAP_THRESHOLD = 0.6    # Jaccard overlap of significant title+summary words needed to count as the same underlying story
REDUNDANCY_DISCOUNT_MULTIPLIER = 0.3       # a redundant contribution is still WEAK corroborating evidence, not zero — discounted, not dropped

# --- Same-incident exclusion (B7 (2026-10-22), audit AS-01, roadmap A9) ---
# The redundancy discount above only sees syndicated copies within 90
# minutes. Follow-up coverage of ONE incident ("Iran seizes tanker in
# Hormuz", then a day later "Tanker seized by Iran near Hormuz as oil
# jumps") is re-coverage, not a new development, yet it kept voting at
# full weight across the 72 h bundle window. Owner ruling: count it ONCE.
# A later article is excluded (not discounted) when it names the same
# non-empty set of data_layer/entities.py gazetteer entities as an earlier
# kept article, does not lean the opposite USD way, and shares enough
# significant words. Articles naming no gazetteer entity (plain macro
# coverage) are never touched. Untuned starting values.
SAME_INCIDENT_MIN_WORD_OVERLAP = 0.25    # B7 A9: Jaccard of significant title+summary words also required (two "China" stories are not one incident)
SAME_INCIDENT_SENTIMENT_EPSILON = 0.05   # |usd_sentiment| below this has no direction; opposite directions above it are a new development

# --- Predictions display retention (2026-08-16) ---
# webapp/app.py's /api/predictions previously built its event list ONLY
# from whatever Forex Factory's currently-fetched calendar_snapshot
# contains — once an event's date scrolls out of FF's "thisweek" window,
# the dashboard's PRIMARY predictions view stopped showing it entirely,
# even though every real prediction_runs/event_history/accumulator row
# for it was (and still is) safely persisted. Investigated live
# 2026-08-16: CPI m/m and PPI m/m both had real, resolved calls on
# record — the data was never lost, only no longer displayed, because
# nothing merged "recently resolved" events back into the primary view
# (unlike webapp/history.py's History tab, which already reads
# event_history independent of the current snapshot). This constant
# closes that display gap — see get_predictions()'s recently-resolved
# merge in webapp/app.py.
PREDICTIONS_RECENT_RESOLVED_RETENTION_DAYS = 7

# RESOLVED_PRIORITY_WINDOW_HOURS (2026-08-17 follow-up) removed 2026-08-26 —
# get_predictions()'s sort key in webapp/app.py no longer gives a resolved
# event ANY priority window over pending ones; pending events always sort
# first now, full stop. Removed after a live incident: a resolved event's
# essence score can get recomputed from event_history at any time
# (independent of the scheduler's own cadence — e.g.
# scripts/fill_missing_actuals.py patching in a real actual hours after
# release), which made "resolved, within N hours" an unreliable signal for
# "this is current" — it was burying a genuinely upcoming pending event
# under an already-resolved one purely because the resolved one happened
# to get recomputed more recently.

# --- Free-tier API sources worth adding later (not yet implemented) ---
# GDELT      — free, huge global news volume, good for a "how much is this
#               story spreading" signal rather than individual article quality
# Finnhub    — free tier has basic news + sentiment, useful as a secondary
#               cross-check against Alpha Vantage
# Marketaux  — free tier, wide source breadth
# NewsAPI.org — free dev tier is development-only (no production use) and
#               delayed, so it's only useful for testing pipeline logic,
#               not for real backtest timestamp accuracy

# --- Alpha Vantage news source switch ---
# Owner decision 2026-12-15: off. NEWS_SENTIMENT is a Premium endpoint (a live
# test with a free key was refused), and no Alpha Vantage article was ever
# scored. Set True only with a paid plan; the key alone no longer enables it.
# (The manual scripts/seed_historical_data.py builds the source directly and ignores this.)
ALPHA_VANTAGE_ENABLED = False
