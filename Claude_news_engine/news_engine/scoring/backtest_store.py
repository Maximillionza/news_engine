"""
Persistence for the article-based backtest accumulator — a running log
of real predictions (made blind, before the event) and their real
confirmed outcomes (added later, via research). Separate from
webapp/store.py's essence-only prediction_runs table on purpose: this is
for the article-based pipeline (scoring/probability_engine.py), a
distinct concern from the dashboard's article-free scoring.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from data_layer.tier1_events import (
    TIER1_ODDS_FULL, TIER1_ODDS_INSTRUMENT, TIER1_ODDS_LADDER, TIER1_ODDS_ONE_SIDED, TIER1_ODDS_SOURCE,
)
from scoring.probability_engine import Direction

DB_PATH = Path(__file__).parent / "backtest_log.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    instrument TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    scored_at_utc TEXT NOT NULL,
    probability REAL NOT NULL,
    direction TEXT NOT NULL,
    confidence REAL NOT NULL,
    article_count INTEGER NOT NULL,
    contradiction_flag INTEGER NOT NULL,
    source TEXT NOT NULL DEFAULT 'live',
    top_contributions_json TEXT,
    confidence_multipliers_json TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    instrument TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    actual_direction TEXT NOT NULL,
    actual_move_note TEXT NOT NULL,
    confirmed_at_utc TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live',
    UNIQUE(event_title, instrument, event_time_utc)
);
CREATE TABLE IF NOT EXISTS dismissals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    instrument TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    reason TEXT NOT NULL,
    dismissed_at_utc TEXT NOT NULL,
    UNIQUE(event_title, instrument, event_time_utc)
);
CREATE TABLE IF NOT EXISTS check_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    checked_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS print_predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    predicted_vs_forecast TEXT NOT NULL,
    confidence REAL NOT NULL,
    article_count INTEGER NOT NULL,
    scored_at_utc TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live'
);
CREATE TABLE IF NOT EXISTS kalshi_reads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    strike REAL NOT NULL,
    implied_direction TEXT NOT NULL,
    implied_probability REAL NOT NULL,
    open_interest REAL NOT NULL,
    read_at_utc TEXT NOT NULL,
    p_higher REAL,
    p_in_line REAL,
    p_lower REAL
);
CREATE TABLE IF NOT EXISTS tier1_predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    instrument TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    value TEXT NOT NULL,
    confidence TEXT NOT NULL,
    source TEXT NOT NULL,
    predicted_direction TEXT NOT NULL,
    logged_at_utc TEXT NOT NULL,
    -- Display-only market odds (2026-12-15); set only on rows whose source is TIER1_ODDS_SOURCE, NULL on every call.
    p_higher REAL,                      -- P(print above the forecast); NULL when the market does not price it
    p_in_line REAL,                     -- P(print equal to the forecast at its published precision)
    p_lower REAL,                       -- P(print below the forecast)
    p_source TEXT,                      -- 'kalshi_ladder'
    p_status TEXT                       -- 'full' | 'one_sided'
);
-- Append-only log of re-checks on a judgment Tier 1 call that went stale or is inside 24h of release.
-- Never changes the call of record (owner ruling 2026-10-21): the first pre-release call stands.
CREATE TABLE IF NOT EXISTS tier1_late_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    instrument TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    call_of_record_id INTEGER NOT NULL,
    call_direction TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('same', 'changed')),
    new_value TEXT NOT NULL,
    new_confidence TEXT NOT NULL,
    new_direction TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('stale_call', 'release_within_24h')),
    checked_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tier1_comparisons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    instrument TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    sentiment_direction TEXT NOT NULL,
    sentiment_correct INTEGER,          -- NULL = sentiment made no call (neutral), same convention as BacktestCase
    tier1_direction TEXT NOT NULL,
    tier1_confidence TEXT NOT NULL,
    tier1_correct INTEGER,              -- NULL = Tier 1 made no call (neutral, e.g. a Guessing "no confident call")
    actual_direction TEXT NOT NULL,
    actual_move_note TEXT NOT NULL,
    compared_at_utc TEXT NOT NULL,
    UNIQUE(event_title, instrument, event_time_utc)
);
CREATE TABLE IF NOT EXISTS tier1_nowcast_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_title TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    nowcast_value REAL NOT NULL,
    as_of_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('live', 'reconstructed')),
    rule_version TEXT,
    inputs_json TEXT,
    recorded_at_utc TEXT NOT NULL,
    UNIQUE(event_title, event_time_utc, as_of_utc, kind)
);
-- Market reaction (Stats sub-tab): append-only 5-minute price reaction per release + instrument.
-- reaction is 'buy'/'sell'/'none' text (NULL when no call / no_data); a no_data row keeps NULL prices.
-- Versioned by baseline_quantile (owner ruling 2026-10-16: 0.75): typical_abs_move is that quantile of
-- ordinary |5-min moves| and reaction means |move| > typical_abs_move * reaction_multiple. The version columns
-- have NO default: every writer must name the version, and (quantile, multiple) is part of the key, so rows
-- judged under another quantile or multiple never block or mix with each other.
CREATE TABLE IF NOT EXISTS release_reactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_time_utc TEXT NOT NULL,
    instrument TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'no_data')),
    p0 REAL,
    p5 REAL,
    move REAL,
    move_pct REAL,                      -- percent, (p5 - p0) / p0 * 100
    typical_abs_move REAL,
    reaction TEXT CHECK (reaction IS NULL OR reaction IN ('buy', 'sell', 'none')),
    baseline_quantile REAL NOT NULL,
    reaction_multiple REAL NOT NULL,
    bar_source TEXT NOT NULL,
    computed_at_utc TEXT NOT NULL,
    UNIQUE(event_time_utc, instrument, baseline_quantile, reaction_multiple)
);
-- Typical absolute 5-minute move per UTC hour; a new period_end_utc appends a new row (history kept).
-- baseline_abs_move is the `quantile` of ordinary |5-min moves| for that instrument and UTC hour.
CREATE TABLE IF NOT EXISTS reaction_baselines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instrument TEXT NOT NULL,
    utc_hour INTEGER NOT NULL CHECK (utc_hour BETWEEN 0 AND 23),
    baseline_abs_move REAL NOT NULL,
    n_windows INTEGER NOT NULL,
    period_start_utc TEXT NOT NULL,
    period_end_utc TEXT NOT NULL,
    computed_at_utc TEXT NOT NULL,
    quantile REAL NOT NULL,
    UNIQUE(instrument, utc_hour, quantile, period_end_utc)
);
CREATE TABLE IF NOT EXISTS exogenous_shocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series TEXT NOT NULL,
    shock_date TEXT NOT NULL,
    move_pct REAL NOT NULL,
    stdev_move REAL NOT NULL,
    taxonomy_category TEXT,
    headline_cause TEXT,
    source TEXT,
    logged_at_utc TEXT NOT NULL,
    UNIQUE(series, shock_date)
);
CREATE TABLE IF NOT EXISTS prediction_article_contributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prediction_id INTEGER NOT NULL,
    event_title TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    instrument TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    source TEXT NOT NULL,
    source_type TEXT NOT NULL,
    published_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('included', 'excluded')),
    reason TEXT,
    usd_sentiment REAL,
    trust_weight REAL,
    time_weight REAL,
    combined_weight REAL,
    weight_pct REAL,
    matched_terms_json TEXT,
    recorded_at_utc TEXT NOT NULL,
    UNIQUE(prediction_id, status, title, url)
);
CREATE INDEX IF NOT EXISTS idx_pac_occurrence ON prediction_article_contributions (event_title, event_time_utc, instrument);
"""


@dataclass
class Prediction:
    id: int
    event_title: str
    instrument: str
    event_time_utc: str
    scored_at_utc: str
    probability: float
    direction: str
    confidence: float
    article_count: int
    contradiction_flag: bool
    source: str
    top_contributions_json: Optional[str] = None
    confidence_multipliers_json: Optional[str] = None

    @property
    def top_contributions(self) -> list[dict]:
        """
        Parsed top_contributions_json — the "why did this call change"
        context (2026-08-17): each entry is one article's
        {title, url, source, published_utc, usd_sentiment, weight_pct},
        ranked by weight_pct descending, capped at
        TOP_CONTRIBUTIONS_LIMIT. [] — never fabricated — for any row
        written before this feature existed (top_contributions_json is
        NULL) or with an empty/malformed value.
        """
        if not self.top_contributions_json:
            return []
        try:
            return json.loads(self.top_contributions_json)
        except (ValueError, TypeError):
            return []

    @property
    def confidence_multipliers(self) -> dict:
        """
        Parsed confidence_multipliers_json (2026-09-11, P2 — fundamental-
        analysis-review-2026-09-11.md #9): which of
        scoring.probability_engine.py's confidence-only modifiers fired on
        this exact call — macro_backdrop_agrees, cot_crowding_flag,
        equity_risk_agrees, oil_shock_flag, chain_conflict_flag, mirroring
        ProbabilityResult's own field names exactly. Without this, the
        next miss in one of these newer signal paths would be as
        undiagnosable as the August 2026 PPI miss was for
        top_contributions before THAT column existed. {} — never
        fabricated — for any row written before this feature existed
        (confidence_multipliers_json is NULL) or with an empty/malformed
        value.
        """
        if not self.confidence_multipliers_json:
            return {}
        try:
            return json.loads(self.confidence_multipliers_json)
        except (ValueError, TypeError):
            return {}


def _prediction_from_row(d: dict) -> Prediction:
    """
    Builds a Prediction from a sqlite3.Row-turned-dict — centralized
    (2026-09-11) so every read site gets both JSON columns consistently.
    Before this, two of the four construction sites never passed
    top_contributions_json at all (a real, pre-existing gap this
    centralization fixes as a side effect, not a new feature) — .get()
    on both JSON columns so a pre-migration row (column simply absent
    from an older schema in a stale in-memory dict) degrades to None
    rather than a KeyError.
    """
    return Prediction(
        id=d["id"], event_title=d["event_title"], instrument=d["instrument"],
        event_time_utc=d["event_time_utc"], scored_at_utc=d["scored_at_utc"],
        probability=d["probability"], direction=d["direction"], confidence=d["confidence"],
        article_count=d["article_count"], contradiction_flag=bool(d["contradiction_flag"]),
        source=d["source"], top_contributions_json=d.get("top_contributions_json"),
        confidence_multipliers_json=d.get("confidence_multipliers_json"),
    )


@dataclass
class Outcome:
    id: int
    event_title: str
    instrument: str
    event_time_utc: str
    actual_direction: str
    actual_move_note: str
    confirmed_at_utc: str
    source: str


@dataclass
class PrintPrediction:
    id: int
    event_title: str
    event_time_utc: str
    predicted_vs_forecast: str
    confidence: float
    article_count: int
    scored_at_utc: str
    source: str


@dataclass
class KalshiReadRecord:
    id: int
    event_title: str
    event_time_utc: str
    strike: float
    implied_direction: str
    implied_probability: float
    open_interest: float
    read_at_utc: str
    # The three-way split (2026-12-06). NULL on a row written by the old single-strike read, whose
    # strike is the nearest strike and implied_probability that strike's yes price.
    p_higher: Optional[float] = None
    p_in_line: Optional[float] = None
    p_lower: Optional[float] = None


@dataclass
class Tier1PredictionRow:
    id: int
    event_title: str
    instrument: str
    event_time_utc: str
    value: str
    confidence: str          # 'Certain' | 'Likely' | 'Guessing'
    source: str
    predicted_direction: str  # 'bullish' | 'bearish' | 'neutral' -- Direction enum's own string values
    logged_at_utc: str


@dataclass
class Tier1OddsRow:
    """A display-only odds row of tier1_predictions (source TIER1_ODDS_SOURCE): never a call."""
    id: int
    event_title: str
    event_time_utc: str
    value: str
    p_higher: Optional[float]
    p_in_line: Optional[float]
    p_lower: Optional[float]
    p_source: str
    p_status: str             # 'full' | 'one_sided'
    logged_at_utc: str


@dataclass
class Tier1LateCheckRow:
    id: int
    event_title: str
    instrument: str
    event_time_utc: str
    call_of_record_id: int
    call_direction: str       # direction of the call of record when the check was made
    outcome: str              # 'same' | 'changed' (new_direction vs call_direction)
    new_value: str
    new_confidence: str
    new_direction: str
    source: str
    reason: str               # 'stale_call' | 'release_within_24h'
    checked_at_utc: str


def _migrate_add_source_columns(conn: sqlite3.Connection) -> None:
    """
    Same reasoning as webapp/store.py's _migrate_add_source_column() —
    CREATE TABLE IF NOT EXISTS doesn't retroactively add a column.
    Covers predictions, print_predictions, and outcomes (NOT
    dismissals/check_log/kalshi_reads — no seeded rows are ever written
    to those).
    """
    for table in ("predictions", "print_predictions", "outcomes"):
        existing_columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if "source" not in existing_columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN source TEXT NOT NULL DEFAULT 'live'")
    conn.commit()


def _migrate_add_top_contributions_column(conn: sqlite3.Connection) -> None:
    """Same reasoning as _migrate_add_source_columns() — a pre-existing DB file from before this feature (2026-08-17) needs the column added, not just declared in _SCHEMA."""
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(predictions)").fetchall()}
    if "top_contributions_json" not in existing_columns:
        conn.execute("ALTER TABLE predictions ADD COLUMN top_contributions_json TEXT")
        conn.commit()


def _migrate_add_confidence_multipliers_column(conn: sqlite3.Connection) -> None:
    """Same reasoning as _migrate_add_top_contributions_column() — a pre-existing DB file from before this feature (2026-09-11, P2) needs the column added, not just declared in _SCHEMA."""
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(predictions)").fetchall()}
    if "confidence_multipliers_json" not in existing_columns:
        conn.execute("ALTER TABLE predictions ADD COLUMN confidence_multipliers_json TEXT")
        conn.commit()


def _migrate_add_kalshi_split_columns(conn: sqlite3.Connection) -> None:
    """2026-12-06 three-way Kalshi read: nullable p_higher / p_in_line / p_lower on kalshi_reads (NULL = old read)."""
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(kalshi_reads)").fetchall()}
    for column in ("p_higher", "p_in_line", "p_lower"):
        if column not in existing_columns:
            conn.execute(f"ALTER TABLE kalshi_reads ADD COLUMN {column} REAL")
    conn.commit()


def _migrate_add_tier1_odds_columns(conn: sqlite3.Connection) -> None:
    """2026-12-15 Tier 1 odds: nullable p_* columns on tier1_predictions; rows written before stay NULL."""
    existing_columns = {row["name"] for row in conn.execute("PRAGMA table_info(tier1_predictions)").fetchall()}
    for column, kind in (("p_higher", "REAL"), ("p_in_line", "REAL"), ("p_lower", "REAL"),
                         ("p_source", "TEXT"), ("p_status", "TEXT")):
        if column not in existing_columns:
            conn.execute(f"ALTER TABLE tier1_predictions ADD COLUMN {column} {kind}")
    conn.commit()


_schema_ready_paths: set[str] = set()


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    # db_path resolved inside the body (not as a default arg value) so
    # tests can patch module-level DB_PATH and have it take effect.
    path = db_path if db_path is not None else DB_PATH
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # Dashboard-review-2026-09-11.md: executescript + migration checks used
    # to re-run on EVERY call — pure overhead once a path's schema is
    # already current. Same fix and same ":memory:" exception as
    # webapp/store.py's get_connection() — see its comment for why
    # ":memory:" must never be cached (every connection to it is a
    # genuinely separate, empty database).
    if path == ":memory:":
        conn.executescript(_SCHEMA)
        _migrate_add_source_columns(conn)
        _migrate_add_top_contributions_column(conn)
        _migrate_add_confidence_multipliers_column(conn)
        _migrate_add_kalshi_split_columns(conn)
        _migrate_add_tier1_odds_columns(conn)
        return conn
    path_key = str(Path(path).resolve())
    if path_key not in _schema_ready_paths:
        conn.executescript(_SCHEMA)
        _migrate_add_source_columns(conn)
        _migrate_add_top_contributions_column(conn)
        _migrate_add_confidence_multipliers_column(conn)
        _migrate_add_kalshi_split_columns(conn)
        _migrate_add_tier1_odds_columns(conn)
        _schema_ready_paths.add(path_key)
    return conn


def record_prediction(
    conn: sqlite3.Connection,
    event_title: str,
    instrument: str,
    event_time_utc: dt.datetime,
    probability: float,
    direction: str,
    confidence: float,
    article_count: int,
    contradiction_flag: bool,
    scored_at_utc: Optional[dt.datetime] = None,
    source: str = "live",
    top_contributions: Optional[list[dict]] = None,
    confidence_multipliers: Optional[dict] = None,
) -> int:
    """
    top_contributions (2026-08-17): the "why did this call change"
    context — up to TOP_CONTRIBUTIONS_LIMIT article contributions ranked
    by weight share, built by
    scoring.backtest_accumulator._build_top_contributions() from the same
    ProbabilityResult.contributions this row's probability/direction came
    from. Stored as JSON since it's a small, bounded, write-once-read-
    together-with-the-row structure — same "JSON blob column" precedent
    webapp/store.py's calendar_snapshot already uses, not a new relational
    child table for what's always exactly one row's own detail. None/[]
    (never fabricated) when the caller has nothing to attach — e.g. no
    articles carried any real signal this round.

    confidence_multipliers (2026-09-11, P2 — fundamental-analysis-
    review-2026-09-11.md #9): which confidence-only modifiers fired on
    this exact ProbabilityResult — macro_backdrop_agrees, cot_crowding_flag,
    equity_risk_agrees, oil_shock_flag, chain_conflict_flag — same field
    names as ProbabilityResult itself, passed through verbatim by the
    caller (scoring.backtest_accumulator.py). Same "JSON blob, None when
    empty" contract as top_contributions above.
    """
    scored_at = scored_at_utc or dt.datetime.now(dt.timezone.utc)
    top_contributions_json = json.dumps(top_contributions) if top_contributions else None
    confidence_multipliers_json = json.dumps(confidence_multipliers) if confidence_multipliers else None
    cursor = conn.execute(
        "INSERT INTO predictions (event_title, instrument, event_time_utc, scored_at_utc, "
        "probability, direction, confidence, article_count, contradiction_flag, source, "
        "top_contributions_json, confidence_multipliers_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_title, instrument, event_time_utc.isoformat(), scored_at.isoformat(),
         probability, direction, confidence, article_count, int(contradiction_flag), source,
         top_contributions_json, confidence_multipliers_json),
    )
    conn.commit()
    return cursor.lastrowid


@dataclass
class PredictionArticleContribution:
    id: int
    prediction_id: int
    event_title: str
    event_time_utc: str
    instrument: str
    title: str
    url: str                       # '' when the feed gave none
    source: str                    # publisher (NewsArticle.source)
    source_type: str               # SOURCE_TRUST_WEIGHTS key -- the feed, not the publisher (AS-02 caveat)
    published_utc: str
    status: str                    # 'included' | 'excluded'
    reason: Optional[str]          # excluded: EXCLUSION_REASONS (FIX 2026-11-03 adds 'other_asset_lead', 'no_us_subject') or 'same_incident' (B7 2026-10-22: re-coverage of one incident, usd_sentiment kept); included: None or 'redundancy_discount'
    usd_sentiment: Optional[float]
    trust_weight: Optional[float]
    time_weight: Optional[float]
    combined_weight: Optional[float]
    weight_pct: Optional[float]    # share of total article weight; None when excluded
    matched_terms: list[str]
    recorded_at_utc: str


_CONTRIBUTION_STATUSES = ("included", "excluded")


def _row_to_contribution(row: sqlite3.Row) -> PredictionArticleContribution:
    raw_terms = row["matched_terms_json"]
    return PredictionArticleContribution(
        id=row["id"], prediction_id=row["prediction_id"], event_title=row["event_title"],
        event_time_utc=row["event_time_utc"], instrument=row["instrument"], title=row["title"],
        url=row["url"], source=row["source"], source_type=row["source_type"],
        published_utc=row["published_utc"], status=row["status"], reason=row["reason"],
        usd_sentiment=row["usd_sentiment"], trust_weight=row["trust_weight"],
        time_weight=row["time_weight"], combined_weight=row["combined_weight"],
        weight_pct=row["weight_pct"], matched_terms=json.loads(raw_terms) if raw_terms else [],
        recorded_at_utc=row["recorded_at_utc"],
    )


def record_prediction_article_contributions(
    conn: sqlite3.Connection,
    prediction_id: int,
    event_title: str,
    event_time_utc: dt.datetime,
    instrument: str,
    rows: list[dict],
) -> int:
    """
    B6 (2026-10-22): the full per-prediction article evidence -- EVERY
    article behind a recorded prediction (included with its weight) plus
    the keyword-matched articles a guard excluded (with the reason), not
    just the top 3 of predictions.top_contributions_json. Append-only and
    idempotent (owner ruling 9): INSERT OR IGNORE against
    UNIQUE(prediction_id, status, title, url), never an UPDATE or DELETE,
    so re-recording the same prediction inserts nothing. Returns rows
    actually inserted.

    source_type is the fetcher key, not the publisher (AS-02 caveat): the
    publisher is `source`. Each row dict needs: title, url, source,
    source_type, published_utc, status, reason, usd_sentiment, trust_weight,
    time_weight, combined_weight, weight_pct, matched_terms (see
    scoring.backtest_accumulator._build_article_contribution_rows()).

    status is validated here because INSERT OR IGNORE would otherwise
    swallow the table's CHECK violation silently; a bad status raises
    sqlite3.IntegrityError, same as a plain INSERT would.
    """
    event_iso = _utc_iso(event_time_utc, "event_time_utc")
    recorded_at = dt.datetime.now(dt.timezone.utc).isoformat()
    inserted = 0
    for row in rows:
        if row["status"] not in _CONTRIBUTION_STATUSES:
            raise sqlite3.IntegrityError(f"prediction_article_contributions.status must be one of {_CONTRIBUTION_STATUSES}, got {row['status']!r}")
        terms = row.get("matched_terms")
        cursor = conn.execute(
            "INSERT OR IGNORE INTO prediction_article_contributions (prediction_id, event_title, event_time_utc, "
            "instrument, title, url, source, source_type, published_utc, status, reason, usd_sentiment, "
            "trust_weight, time_weight, combined_weight, weight_pct, matched_terms_json, recorded_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (prediction_id, event_title, event_iso, instrument, row["title"], row["url"] or "", row["source"],
             row["source_type"], row["published_utc"], row["status"], row.get("reason"),
             row.get("usd_sentiment"), row.get("trust_weight"), row.get("time_weight"),
             row.get("combined_weight"), row.get("weight_pct"),
             json.dumps(terms) if terms else None, recorded_at),
        )
        inserted += cursor.rowcount
    conn.commit()
    return inserted


def get_prediction_article_contributions(conn: sqlite3.Connection, prediction_id: int) -> list[PredictionArticleContribution]:
    """Included rows first (heaviest first), then excluded rows; id breaks ties."""
    rows = conn.execute(
        "SELECT * FROM prediction_article_contributions WHERE prediction_id = ? "
        "ORDER BY CASE status WHEN 'included' THEN 0 ELSE 1 END, combined_weight DESC NULLS LAST, id",
        (prediction_id,),
    ).fetchall()
    return [_row_to_contribution(r) for r in rows]


def get_final_pre_event_article_contributions(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
) -> list[PredictionArticleContribution]:
    """
    The evidence behind the LAST prediction of this occurrence scored
    strictly before the release -- evidence is written for every recorded
    prediction, so "final pre-event" is chosen here at read time (a
    post-release prediction is never returned). 2026-12-15: compared as
    instants via julianday() with a strict <, matching
    get_pre_release_prediction_for_occurrence() (was a <= string compare,
    which let a naive stamp at the release through). [] when none.
    """
    row = conn.execute(
        "SELECT id FROM predictions WHERE event_title = ? AND instrument = ? AND event_time_utc = ? "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT 1",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return []
    return get_prediction_article_contributions(conn, row["id"])


def count_predictions(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
) -> int:
    """
    How many prediction snapshots already exist for this (event,
    instrument, event_time_utc) OCCURRENCE — not the event title alone.
    Forex Factory event titles are stable and recur monthly/quarterly
    (e.g. "Non-Farm Employment Change" happens every month) with the SAME
    title but a DIFFERENT event_time_utc each time, so scoping must
    include event_time_utc or the budget cap would silently stop
    accumulating for that title forever after its first occurrence. This
    is pure data access — the accumulator's own snapshot budget cap
    enforcement lives in scoring/backtest_accumulator.py, not here.
    """
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM predictions "
        "WHERE event_title = ? AND instrument = ? AND event_time_utc = ?",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchone()
    return row["n"]


# Hindsight guard (2026-12-15): the id of the last prediction row of `p`'s own
# occurrence that counts as a prediction — scored strictly before the release
# (compared as instants via julianday(), naive and "+00:00" stamps differ
# textually), or for source='seeded' at/before it, since
# scripts/seed_historical_data.py stamps seeded rows exactly at event_time
# (owner ruling: the report and outcome queue keep treating them as before).
# Correlated on the outer alias `p`; embedded by get_all_confirmed_cases()
# and get_predictions_awaiting_outcome().
_LAST_PRE_RELEASE_PREDICTION_ID_SQL = """
    SELECT p2.id FROM predictions p2
    WHERE p2.event_title = p.event_title AND p2.instrument = p.instrument
      AND p2.event_time_utc = p.event_time_utc
      AND (julianday(p2.scored_at_utc) < julianday(p2.event_time_utc)
           OR (p2.source = 'seeded' AND julianday(p2.scored_at_utc) <= julianday(p2.event_time_utc)))
    ORDER BY julianday(p2.scored_at_utc) DESC, p2.id DESC
    LIMIT 1
"""


def get_predictions_awaiting_outcome(
    conn: sqlite3.Connection, now: Optional[dt.datetime] = None
) -> list[Prediction]:
    """
    Distinct (event_title, instrument, event_time_utc) triples whose
    event has already passed and have no matching row in outcomes yet —
    the final PRE-RELEASE prediction snapshot per pair is what gets
    surfaced (not every snapshot, just the call held going into the event).

    Hindsight guard (2026-12-15): picked by _LAST_PRE_RELEASE_PREDICTION_ID_SQL,
    not MAX(scored_at_utc), so the confirm CLI never shows a post-release
    call. An occurrence with only post-release rows drops out of the queue:
    nothing reads an outcome without a pre-release prediction (webapp/history.py).
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = conn.execute(
        f"""
        SELECT p.* FROM predictions p
        WHERE p.event_time_utc <= ?
          AND p.id = ({_LAST_PRE_RELEASE_PREDICTION_ID_SQL})
          AND NOT EXISTS (
              SELECT 1 FROM outcomes o
              WHERE o.event_title = p.event_title AND o.instrument = p.instrument
                AND o.event_time_utc = p.event_time_utc
          )
          AND NOT EXISTS (
              SELECT 1 FROM dismissals x
              WHERE x.event_title = p.event_title AND x.instrument = p.instrument
                AND x.event_time_utc = p.event_time_utc
          )
        ORDER BY p.event_time_utc ASC
        """,
        (now.isoformat(),),
    ).fetchall()
    return [Prediction(**dict(row)) for row in rows]


def get_latest_prediction(
    conn: sqlite3.Connection, event_title: str, instrument: str,
) -> Optional[Prediction]:
    """
    Most recent prediction snapshot for this (event_title, instrument)
    pair, regardless of confirmed/dismissed/pending status — unlike
    get_predictions_awaiting_outcome() (past + unconfirmed only) and
    get_all_confirmed_cases() (confirmed only), this is a general lookup.
    Used by webapp/app.py to display "backed by N articles" alongside the
    dashboard's own essence-only score — a read of already-independently-
    fetched accumulator data, not a fetch/score of anything itself.
    Returns None if no snapshot exists for this pair yet. `id` breaks
    scored_at_utc ties, same reasoning as get_latest_two() in
    webapp/store.py.
    """
    latest_two = get_latest_two_predictions(conn, event_title, instrument)
    return latest_two[0] if latest_two else None


def get_latest_two_predictions(
    conn: sqlite3.Connection, event_title: str, instrument: str,
) -> list[Prediction]:
    """
    Most recent RECORDED prediction snapshots for this (event_title,
    instrument) pair, most recent first — 0, 1, or 2 rows. Backs the
    dashboard's article-based diff strip (webapp/app.py), mirroring
    webapp/store.py's get_latest_two() for the essence-only score: since
    scoring/backtest_accumulator.py only records a snapshot on a material
    change (direction flip or a same-direction move past its threshold —
    see backtest_accumulator.MATERIAL_CHANGE_THRESHOLD_PROBABILITY), any
    two consecutive rows here represent a genuine shift worth showing, not
    noise. `id` breaks scored_at_utc ties, same reasoning as
    get_latest_two() in webapp/store.py.
    """
    rows = conn.execute(
        "SELECT * FROM predictions WHERE event_title = ? AND instrument = ? "
        "ORDER BY scored_at_utc DESC, id DESC LIMIT 2",
        (event_title, instrument),
    ).fetchall()
    predictions = [_prediction_from_row(dict(row)) for row in rows]
    return predictions


def get_pre_release_latest_two_predictions_bulk(
    conn: sqlite3.Connection, event_titles: list[str], instruments: list[str],
) -> dict[tuple[str, str, str], list[Prediction]]:
    """
    Dashboard cards' article call (2026-12-15, replaces
    get_latest_two_predictions_bulk): one query for the whole `event_titles`
    x `instruments` cross product, returning per OCCURRENCE the last two rows
    scored strictly before that occurrence's release, most recent first.
    Keyed by (event_title, instrument, normalized event_time_utc iso); an
    occurrence with no pre-release row is absent, so the card shows no call
    rather than last month's row (Core PPI m/m 2026-12-15 showed the
    2026-11-13 row) or a post-release one. Same strict julianday() rule as
    get_pre_release_prediction_for_occurrence().
    """
    if not event_titles or not instruments:
        return {}
    title_placeholders = ",".join("?" for _ in event_titles)
    instrument_placeholders = ",".join("?" for _ in instruments)
    rows = conn.execute(
        f"SELECT * FROM predictions WHERE event_title IN ({title_placeholders}) "
        f"AND instrument IN ({instrument_placeholders}) "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY event_title, instrument, event_time_utc, julianday(scored_at_utc) DESC, id DESC",
        (*event_titles, *instruments),
    ).fetchall()
    grouped: dict[tuple[str, str, str], list[Prediction]] = {}
    for row in rows:
        prediction = _prediction_from_row(dict(row))
        key = (
            prediction.event_title, prediction.instrument,
            dt.datetime.fromisoformat(prediction.event_time_utc).isoformat(),  # normalized, see get_latest_print_predictions_bulk()
        )
        bucket = grouped.setdefault(key, [])
        if len(bucket) < 2:
            bucket.append(prediction)
    return grouped


def get_latest_print_predictions_bulk(
    conn: sqlite3.Connection, event_titles: list[str],
) -> dict[tuple[str, str], PrintPrediction]:
    """
    Batched version of get_latest_print_prediction() — one query covering
    every title in `event_titles` (all of that title's occurrences, since
    a title recurs monthly/quarterly with a different event_time_utc each
    time — see get_latest_print_prediction()'s own docstring) instead of
    one query per occurrence. Returns a dict keyed by
    (event_title, event_time_utc); an occurrence with no row is absent.
    Hindsight guard (2026-12-15): only rows scored strictly before the
    release, same rule as get_pre_release_print_prediction().
    """
    if not event_titles:
        return {}
    placeholders = ",".join("?" for _ in event_titles)
    rows = conn.execute(
        f"SELECT * FROM print_predictions WHERE event_title IN ({placeholders}) "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY event_title, event_time_utc, julianday(scored_at_utc) DESC, id DESC",
        event_titles,
    ).fetchall()
    latest: dict[tuple[str, str], PrintPrediction] = {}
    for row in rows:
        d = dict(row)
        # Normalized via parse+isoformat, not the raw stored string — same
        # reasoning as webapp/app.py's own "compare parsed datetimes, not
        # raw strings" rule (Finding 1, 2026-09-06): this codebase has more
        # than one producer of event_time_utc strings, and their formatting
        # isn't guaranteed byte-identical even for the same instant.
        key = (d["event_title"], dt.datetime.fromisoformat(d["event_time_utc"]).isoformat())
        if key in latest:
            continue  # first row seen per key is already the latest, per the ORDER BY above
        latest[key] = PrintPrediction(
            id=d["id"], event_title=d["event_title"], event_time_utc=d["event_time_utc"],
            predicted_vs_forecast=d["predicted_vs_forecast"], confidence=d["confidence"],
            article_count=d["article_count"], scored_at_utc=d["scored_at_utc"],
            source=d["source"],
        )
    return latest


def get_latest_kalshi_reads_bulk(
    conn: sqlite3.Connection, event_titles: list[str],
) -> dict[tuple[str, str], KalshiReadRecord]:
    """
    Batched version of get_latest_kalshi_read() — same approach, occurrence-keying
    and (2026-12-15) strict pre-release as-of bound as get_latest_print_predictions_bulk().
    """
    if not event_titles:
        return {}
    placeholders = ",".join("?" for _ in event_titles)
    rows = conn.execute(
        f"SELECT * FROM kalshi_reads WHERE event_title IN ({placeholders}) "
        "AND julianday(read_at_utc) < julianday(event_time_utc) "
        "ORDER BY event_title, event_time_utc, julianday(read_at_utc) DESC, id DESC",
        event_titles,
    ).fetchall()
    latest: dict[tuple[str, str], KalshiReadRecord] = {}
    for row in rows:
        d = dict(row)
        key = (d["event_title"], dt.datetime.fromisoformat(d["event_time_utc"]).isoformat())  # normalized, see get_latest_print_predictions_bulk()
        if key in latest:
            continue
        latest[key] = KalshiReadRecord(
            id=d["id"], event_title=d["event_title"], event_time_utc=d["event_time_utc"],
            strike=d["strike"], implied_direction=d["implied_direction"],
            implied_probability=d["implied_probability"], open_interest=d["open_interest"],
            read_at_utc=d["read_at_utc"],
            p_higher=d.get("p_higher"), p_in_line=d.get("p_in_line"), p_lower=d.get("p_lower"),
        )
    return latest


def get_latest_tier1_predictions_bulk(
    conn: sqlite3.Connection, event_titles: list[str], instruments: list[str],
) -> dict[tuple[str, str, str], Tier1PredictionRow]:
    """
    Batched version of get_latest_tier1_prediction_for_occurrence() — one
    query covering every (event_title, instrument) combination in
    `event_titles` x `instruments` (all occurrences of each) instead of
    one query per occurrence. Returns a dict keyed by
    (event_title, instrument, event_time_utc); an occurrence with no row
    is absent. Callers should still wrap this in try/except — a bulk
    failure must not take down the whole /api/predictions route, same
    "fail open" reasoning as the per-occurrence call this replaces
    (final whole-branch review, 2026-09-07 — Finding 2).

    As-of guard (B3 / T1-03): a row stamped after its event_time_utc is
    hindsight and never returned. Compared as instants with julianday(),
    not as strings -- naive and "+00:00" stamps differ textually.

    Display-only odds rows (TIER1_ODDS_SOURCE) are not calls and are never returned.
    """
    if not event_titles or not instruments:
        return {}
    title_placeholders = ",".join("?" for _ in event_titles)
    instrument_placeholders = ",".join("?" for _ in instruments)
    rows = conn.execute(
        f"SELECT * FROM tier1_predictions WHERE event_title IN ({title_placeholders}) "
        f"AND instrument IN ({instrument_placeholders}) "
        "AND source != ? AND julianday(logged_at_utc) <= julianday(event_time_utc) "
        "ORDER BY event_title, instrument, event_time_utc, logged_at_utc DESC, id DESC",
        (*event_titles, *instruments, TIER1_ODDS_SOURCE),
    ).fetchall()
    latest: dict[tuple[str, str, str], Tier1PredictionRow] = {}
    for row in rows:
        d = dict(row)
        key = (d["event_title"], d["instrument"], dt.datetime.fromisoformat(d["event_time_utc"]).isoformat())  # normalized, see get_latest_print_predictions_bulk()
        if key in latest:
            continue
        latest[key] = Tier1PredictionRow(
            id=d["id"], event_title=d["event_title"], instrument=d["instrument"],
            event_time_utc=d["event_time_utc"], value=d["value"], confidence=d["confidence"],
            source=d["source"], predicted_direction=d["predicted_direction"],
            logged_at_utc=d["logged_at_utc"],
        )
    return latest


def get_prediction_history(
    conn: sqlite3.Connection, event_title: str, instrument: str, limit: int = 10,
) -> list[Prediction]:
    """
    The full recorded progression for this (event_title, instrument) pair,
    most recent first, capped at `limit` — every material-change snapshot
    scoring/backtest_accumulator.py ever wrote, each carrying its own
    top_contributions (2026-08-17's "why did this call change" feature).
    Unlike get_latest_two_predictions() (exactly 0-2 rows, for the
    dashboard's diff strip), this is the full timeline a user can inspect
    to see how a call evolved — e.g. "51% indecisive -> 52% Sell" plus
    whatever came before or after.

    Hindsight guard (2026-12-15): each row is kept only if scored strictly
    before its OWN occurrence's release — still title-wide, minus the
    post-release rows.
    """
    rows = conn.execute(
        "SELECT * FROM predictions WHERE event_title = ? AND instrument = ? "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT ?",
        (event_title, instrument, limit),
    ).fetchall()
    return [Prediction(**dict(row)) for row in rows]


def record_outcome(
    conn: sqlite3.Connection,
    event_title: str,
    instrument: str,
    event_time_utc: dt.datetime,
    actual_direction: str,
    actual_move_note: str,
    confirmed_at_utc: Optional[dt.datetime] = None,
    source: str = "live",
) -> int:
    # Validated here, not just in the interactive CLI (scripts/confirm_backtest_outcomes.py)
    # — that check is UI-layer only and doesn't protect any other caller. An
    # unrecognized value (typo, wrong case) would otherwise sit silently in the
    # DB until build_real_backtest_report() crashes on Direction(...) much later,
    # for every case in the report, not just the bad one.
    try:
        Direction(actual_direction)
    except ValueError:
        valid = ", ".join(d.value for d in Direction)
        raise ValueError(
            f"actual_direction={actual_direction!r} is not valid — must be one of: {valid}"
        )

    confirmed_at = confirmed_at_utc or dt.datetime.now(dt.timezone.utc)
    cursor = conn.execute(
        "INSERT INTO outcomes (event_title, instrument, event_time_utc, actual_direction, "
        "actual_move_note, confirmed_at_utc, source) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event_title, instrument, event_time_utc.isoformat(), actual_direction,
         actual_move_note, confirmed_at.isoformat(), source),
    )
    conn.commit()
    return cursor.lastrowid


def record_dismissal(
    conn: sqlite3.Connection,
    event_title: str,
    instrument: str,
    event_time_utc: dt.datetime,
    reason: str,
    dismissed_at_utc: Optional[dt.datetime] = None,
) -> int:
    """
    Marks a (event, instrument, occurrence) prediction as never going to
    get a real outcome — e.g. Forex Factory rescheduled or canceled the
    event after the prediction was made. Without this, such a prediction
    has no way to leave get_predictions_awaiting_outcome()'s queue: it
    would resurface on every future --list / interactive run forever,
    since a matching outcomes row can never legitimately arrive.

    Refuses to dismiss a pair that already has a real confirmed outcome —
    dismissal and confirmation are mutually exclusive terminal states for
    a given (event_title, instrument, event_time_utc), and a genuine
    result must never be silently discarded by a later dismissal.
    """
    already_confirmed = conn.execute(
        "SELECT 1 FROM outcomes WHERE event_title = ? AND instrument = ? AND event_time_utc = ?",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchone()
    if already_confirmed:
        raise ValueError(
            f"{event_title!r}/{instrument!r} at {event_time_utc.isoformat()} already has a "
            "confirmed real outcome — refusing to dismiss it"
        )

    dismissed_at = dismissed_at_utc or dt.datetime.now(dt.timezone.utc)
    cursor = conn.execute(
        "INSERT INTO dismissals (event_title, instrument, event_time_utc, reason, dismissed_at_utc) "
        "VALUES (?, ?, ?, ?, ?)",
        (event_title, instrument, event_time_utc.isoformat(), reason, dismissed_at.isoformat()),
    )
    conn.commit()
    return cursor.lastrowid


def record_check(conn: sqlite3.Connection, checked_at_utc: dt.datetime) -> int:
    """
    Logs one accumulator run that fetched articles (one row per run, however
    many events it covered; see scoring/backtest_accumulator.py's _RunCheck) —
    used by scoring/backtest_accumulator.py to self-throttle its own polling
    frequency against a rolling 24h budget.
    Deliberately NOT keyed to a specific (event, instrument) pair — this
    tracks aggregate run VOLUME across everything the accumulator is doing.
    It limits how often the loop runs, not Alpha Vantage credits, which are
    spent once per active event per run.
    """
    cursor = conn.execute(
        "INSERT INTO check_log (checked_at_utc) VALUES (?)",
        (checked_at_utc.isoformat(),),
    )
    conn.commit()
    return cursor.lastrowid


def count_recent_checks(conn: sqlite3.Connection, since: dt.datetime) -> int:
    """How many checks have been logged at or after `since` — the rolling-window count record_check() feeds."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM check_log WHERE checked_at_utc >= ?",
        (since.isoformat(),),
    ).fetchone()
    return row["n"]


def get_last_check_utc(conn: sqlite3.Connection) -> Optional[dt.datetime]:
    """
    The most recent record_check() timestamp across everything the
    accumulator has done — a proxy for "is the accumulator process alive
    and actually completing cycles," same role
    data_layer.calendar_feed.get_last_successful_fetch_age_seconds() plays
    for the calendar fetch. Returns None if no check has ever been logged
    (fresh install, or the accumulator process has never run) — never a
    fabricated "just now."
    """
    row = conn.execute("SELECT MAX(checked_at_utc) AS latest FROM check_log").fetchone()
    if row is None or row["latest"] is None:
        return None
    return dt.datetime.fromisoformat(row["latest"])


def get_all_confirmed_cases(conn: sqlite3.Connection) -> list[tuple[Prediction, Outcome]]:
    """
    Joins each (event, instrument) pair's last PRE-RELEASE prediction
    snapshot with its confirmed outcome, for reporting. Pairs with no
    confirmed outcome yet are excluded — never fabricate a result.

    Hindsight guard (2026-12-15): this used to join MAX(scored_at_utc), which
    graded a row written after the print (Core CPI y/y 2026-10-14: bullish
    call, bearish hindsight row, bearish outcome -> graded "correct"). The
    pick is now _LAST_PRE_RELEASE_PREDICTION_ID_SQL; an outcome whose
    occurrence has no pre-release row is left out — it was never a prediction.
    """
    rows = conn.execute(
        f"""
        SELECT p.*, o.actual_direction, o.actual_move_note, o.confirmed_at_utc,
               o.id AS outcome_id, o.source AS outcome_source
        FROM outcomes o
        JOIN predictions p ON p.event_title = o.event_title
                           AND p.instrument = o.instrument
                           AND p.event_time_utc = o.event_time_utc
        WHERE p.id = ({_LAST_PRE_RELEASE_PREDICTION_ID_SQL})
        ORDER BY p.event_time_utc ASC
        """
    ).fetchall()

    cases = []
    for row in rows:
        d = dict(row)
        prediction = _prediction_from_row(d)
        outcome = Outcome(
            id=d["outcome_id"], event_title=d["event_title"], instrument=d["instrument"],
            event_time_utc=d["event_time_utc"], actual_direction=d["actual_direction"],
            actual_move_note=d["actual_move_note"], confirmed_at_utc=d["confirmed_at_utc"],
            source=d["outcome_source"],
        )
        cases.append((prediction, outcome))
    return cases


def _print_prediction_from_row(d: dict) -> PrintPrediction:
    return PrintPrediction(
        id=d["id"], event_title=d["event_title"], event_time_utc=d["event_time_utc"],
        predicted_vs_forecast=d["predicted_vs_forecast"], confidence=d["confidence"],
        article_count=d["article_count"], scored_at_utc=d["scored_at_utc"],
        source=d["source"],
    )


def get_latest_print_prediction(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime,
) -> Optional[PrintPrediction]:
    """
    Most recent recorded print-direction call for this specific (event_title,
    event_time_utc) OCCURRENCE — None if never scored. Scoped to occurrence,
    not title-only, for the same reason count_predictions() in this module
    is: Forex Factory event titles recur monthly/quarterly with the SAME
    title but a DIFFERENT event_time_utc each time, so a title-only lookup
    would leak a prior occurrence's call onto an unrelated later one.
    """
    row = conn.execute(
        "SELECT * FROM print_predictions WHERE event_title = ? AND event_time_utc = ? "
        "ORDER BY scored_at_utc DESC, id DESC LIMIT 1",
        (event_title, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return _print_prediction_from_row(dict(row))


def get_pre_release_print_prediction(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime,
) -> Optional[PrintPrediction]:
    """
    The print call the engine actually held going into this occurrence: the
    last row scored strictly before the release, None if there is none, never
    a post-release row. See get_pre_release_prediction_for_occurrence() for why.
    record_print_prediction_if_changed() keeps using the unbounded reader above:
    its change gate has to compare against the true latest row.
    """
    row = conn.execute(
        "SELECT * FROM print_predictions WHERE event_title = ? AND event_time_utc = ? "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT 1",
        (event_title, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return _print_prediction_from_row(dict(row))


def record_print_prediction_if_changed(
    conn: sqlite3.Connection,
    event_title: str,
    event_time_utc: dt.datetime,
    call,  # PrintCall from scoring.print_direction — duck-typed to avoid a circular import (print_direction doesn't import this module, but keeping this module free of a hard dependency on it costs nothing)
    now: Optional[dt.datetime] = None,
    source: str = "live",
) -> bool:
    """
    Writes a new print_predictions row only if `call.direction` differs
    from the latest recorded call for this exact (event_title,
    event_time_utc) OCCURRENCE — same "current call is the truth until
    articles contradict it" principle as _is_material_change() in
    scoring/backtest_accumulator.py, applied to a categorical value instead
    of a probability threshold. Returns True if a row was written, False if
    skipped as unchanged.
    """
    latest = get_latest_print_prediction(conn, event_title, event_time_utc)
    if latest is not None and latest.predicted_vs_forecast == call.direction:
        return False

    scored_at = now or dt.datetime.now(dt.timezone.utc)
    conn.execute(
        "INSERT INTO print_predictions (event_title, event_time_utc, predicted_vs_forecast, confidence, article_count, scored_at_utc, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (event_title, event_time_utc.isoformat(), call.direction, call.confidence, call.article_count, scored_at.isoformat(), source),
    )
    conn.commit()
    return True


def get_latest_prediction_for_occurrence(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
) -> Optional[Prediction]:
    """
    Most recent prediction snapshot for this EXACT (event_title,
    instrument, event_time_utc) occurrence — unlike get_latest_prediction()
    (title+instrument only), this is scoped to the specific occurrence,
    same reasoning as get_latest_print_prediction()'s occurrence scoping:
    a title recurs monthly/quarterly with the SAME title but a DIFFERENT
    event_time_utc each time, so a title-only lookup would leak a prior
    occurrence's prediction onto an unrelated later one.
    """
    row = conn.execute(
        "SELECT * FROM predictions WHERE event_title = ? AND instrument = ? AND event_time_utc = ? "
        "ORDER BY scored_at_utc DESC, id DESC LIMIT 1",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return _prediction_from_row(dict(row))


def get_pre_release_prediction_for_occurrence(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
) -> Optional[Prediction]:
    """
    The call the engine actually held going into this occurrence: the last
    prediction scored strictly before the release, None if there is none. The
    accumulator keeps scoring for POST_RELEASE_GRACE_MINUTES after a print, so
    get_latest_prediction_for_occurrence() can return a row written with the
    number already public (AHE 2026-11-06: bullish all week, bearish six
    minutes after the print). Those rows stay stored; they are just never a
    prediction, so there is deliberately no fallback to them. Compared as
    instants via julianday(), as webapp/stats_service.py does, but strictly:
    Stats uses <=, so a row stamped exactly at the release would count there
    and not here.
    """
    row = conn.execute(
        "SELECT * FROM predictions WHERE event_title = ? AND instrument = ? AND event_time_utc = ? "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT 1",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return None
    return _prediction_from_row(dict(row))


def get_pre_release_prediction_history(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime, limit: int = 10,
) -> list[Prediction]:
    """
    get_prediction_history() for one resolved occurrence: its snapshots scored
    strictly before the release, most recent first, capped at `limit`. Feeds the
    History tab's "why" panel, which has to explain the call the row shows and
    grades. Scoped to the occurrence because a title-wide read would mix in
    earlier months' rows.
    """
    rows = conn.execute(
        "SELECT * FROM predictions WHERE event_title = ? AND instrument = ? AND event_time_utc = ? "
        "AND julianday(scored_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(scored_at_utc) DESC, id DESC LIMIT ?",
        (event_title, instrument, event_time_utc.isoformat(), limit),
    ).fetchall()
    return [Prediction(**dict(row)) for row in rows]


def get_outcome(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
) -> Optional[Outcome]:
    """Confirmed outcome for this exact occurrence, or None if not yet confirmed — never fabricated."""
    row = conn.execute(
        "SELECT * FROM outcomes WHERE event_title = ? AND instrument = ? AND event_time_utc = ?",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    return Outcome(
        id=d["id"], event_title=d["event_title"], instrument=d["instrument"],
        event_time_utc=d["event_time_utc"], actual_direction=d["actual_direction"],
        actual_move_note=d["actual_move_note"], confirmed_at_utc=d["confirmed_at_utc"],
        source=d["source"],
    )


def get_latest_kalshi_read(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime,
) -> Optional[KalshiReadRecord]:
    """
    Most recent recorded Kalshi read for this specific (event_title,
    event_time_utc) OCCURRENCE — None if never recorded. Scoped to
    occurrence, not title-only, same reasoning as get_latest_print_prediction():
    Forex Factory event titles recur monthly/quarterly with the SAME
    title but a DIFFERENT event_time_utc each time.
    """
    row = conn.execute(
        "SELECT * FROM kalshi_reads WHERE event_title = ? AND event_time_utc = ? "
        "ORDER BY read_at_utc DESC, id DESC LIMIT 1",
        (event_title, event_time_utc.isoformat()),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    return KalshiReadRecord(
        id=d["id"], event_title=d["event_title"], event_time_utc=d["event_time_utc"],
        strike=d["strike"], implied_direction=d["implied_direction"],
        implied_probability=d["implied_probability"], open_interest=d["open_interest"],
        read_at_utc=d["read_at_utc"],
        p_higher=d.get("p_higher"), p_in_line=d.get("p_in_line"), p_lower=d.get("p_lower"),
    )


# Smallest move in any of p_higher / p_in_line / p_lower (probability, 0.05 = 5 points) that stores a new
# Kalshi read on an unchanged direction and forecast; lower it for fresher card odds and more rows.
KALSHI_READ_MIN_CHANGE = 0.05
_KALSHI_READ_TOLERANCE = 1e-9  # float noise: a move of exactly 5 points counts, a re-parsed equal strike does not


def _kalshi_read_unchanged(latest: KalshiReadRecord, read) -> bool:
    """True when `read` says the same as the last stored row, so there is nothing to write."""
    if latest.implied_direction != read.implied_direction:
        return False
    new_odds = [getattr(read, name, None) for name in ("p_higher", "p_in_line", "p_lower")]
    if any(p is None for p in new_odds):
        return True  # no three-way odds to compare: direction is the whole rule
    old_odds = [latest.p_higher, latest.p_in_line, latest.p_lower]
    if any(p is None for p in old_odds):
        return False  # legacy single-strike row, replaced by the three-way read
    if abs(latest.strike - read.strike) > _KALSHI_READ_TOLERANCE:
        return False  # the forecast changed, so the odds answer a different question
    return all(abs(new - old) < KALSHI_READ_MIN_CHANGE - _KALSHI_READ_TOLERANCE for new, old in zip(new_odds, old_odds))


def record_kalshi_read_if_changed(
    conn: sqlite3.Connection,
    event_title: str,
    event_time_utc: dt.datetime,
    read,  # KalshiRead from data_layer.kalshi_feed — duck-typed to avoid a hard dependency
    now: Optional[dt.datetime] = None,
) -> bool:
    """
    Writes a new kalshi_reads row only if the read differs from the latest
    recorded read for this exact occurrence — same "current read is the
    truth until the market moves it" principle as
    record_print_prediction_if_changed(). Returns True if a row was
    written, False if skipped as unchanged.

    "Differs" (next-fixes, 2026-12-15) means another direction, another
    strike (the forecast the odds are measured against), or any of the
    three odds moved by KALSHI_READ_MIN_CHANGE or more. Moves are measured
    from the last STORED row, so a slow drift is written once it adds up.
    Direction alone left the dashboard card showing odds days old. A read
    without the three odds is still compared on direction only.

    One more case writes (2026-12-06): the latest row is an old
    single-strike read (p_in_line NULL) and this read carries the
    three-way split. Its strike and implied_probability mean something
    else, so it must not stay the latest row behind an unchanged
    direction and be shown with the new wording.
    """
    latest = get_latest_kalshi_read(conn, event_title, event_time_utc)
    if latest is not None and _kalshi_read_unchanged(latest, read):
        return False

    read_at = now or dt.datetime.now(dt.timezone.utc)
    conn.execute(
        "INSERT INTO kalshi_reads (event_title, event_time_utc, strike, implied_direction, implied_probability, "
        "open_interest, read_at_utc, p_higher, p_in_line, p_lower) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_title, event_time_utc.isoformat(), read.strike, read.implied_direction,
         read.implied_probability, read.open_interest, read_at.isoformat(),
         getattr(read, "p_higher", None), getattr(read, "p_in_line", None), getattr(read, "p_lower", None)),
    )
    conn.commit()
    return True


_VALID_TIER1_CONFIDENCE = ("Certain", "Likely", "Guessing")


def record_tier1_prediction(
    conn: sqlite3.Connection,
    event_title: str,
    instrument: str,
    event_time_utc: dt.datetime,
    value: str,
    confidence: str,
    source: str,
    predicted_direction: str,
    logged_at_utc: Optional[dt.datetime] = None,
) -> int:
    """
    Persists a Causation-Matrix Tier 1 prediction (scoring.backtest.Tier1Prediction)
    for one (event_title, instrument, event_time_utc) occurrence -- a
    human-researched value/confidence/source/predicted_direction, never
    auto-derived (see Tier1Prediction's own docstring). One row per
    instrument, same as record_prediction() -- a Tier 1 finding's raw
    value/confidence/source don't change per instrument, but
    predicted_direction can (XAUUSD is inverse-mapped, US30 is
    risk-sentiment-dampened), so each instrument gets its own row.

    confidence and predicted_direction are validated here, not just by
    callers -- same reasoning as record_outcome()'s Direction validation:
    an unrecognized value must never sit silently in the DB until
    something crashes on it much later, for every reader, not just the
    one bad write.
    """
    if confidence not in _VALID_TIER1_CONFIDENCE:
        raise ValueError(
            f"confidence={confidence!r} is not valid — must be one of: "
            f"{', '.join(_VALID_TIER1_CONFIDENCE)}"
        )
    try:
        Direction(predicted_direction)
    except ValueError:
        valid = ", ".join(d.value for d in Direction)
        raise ValueError(
            f"predicted_direction={predicted_direction!r} is not valid — must be one of: {valid}"
        )

    if source == TIER1_ODDS_SOURCE:
        raise ValueError(f"source {source!r} is reserved for odds rows: use record_tier1_odds()")

    logged_at = logged_at_utc or dt.datetime.now(dt.timezone.utc)
    cursor = conn.execute(
        "INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, "
        "confidence, source, predicted_direction, logged_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (event_title, instrument, event_time_utc.isoformat(), value, confidence, source,
         predicted_direction, logged_at.isoformat()),
    )
    conn.commit()
    return cursor.lastrowid


def get_latest_tier1_prediction_for_occurrence(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
    source: Optional[str] = None,
) -> Optional[Tier1PredictionRow]:
    """
    Most recent Tier 1 prediction logged for this EXACT (event_title,
    instrument, event_time_utc) occurrence -- same occurrence-scoping
    reasoning as get_latest_prediction_for_occurrence(): a title recurs
    monthly with the SAME title but a DIFFERENT event_time_utc each time,
    so a title-only lookup would leak a prior occurrence's Tier 1 call
    onto an unrelated later one.

    Same as-of guard as get_latest_tier1_predictions_bulk() (B3 / T1-03): a
    row logged after the release is hindsight and is never returned. `source`,
    when given, restricts to that source (e.g. the formula source); without
    it, display-only odds rows (TIER1_ODDS_SOURCE) are left out: the call of
    record is never an odds row.
    """
    sql = (
        "SELECT * FROM tier1_predictions WHERE event_title = ? AND instrument = ? AND event_time_utc = ? "
        "AND julianday(logged_at_utc) <= julianday(event_time_utc) "
    )
    params: list = [event_title, instrument, event_time_utc.isoformat()]
    if source is not None:
        sql += "AND source = ? "
        params.append(source)
    else:
        sql += "AND source != ? "
        params.append(TIER1_ODDS_SOURCE)
    row = conn.execute(sql + "ORDER BY logged_at_utc DESC, id DESC LIMIT 1", params).fetchone()
    if row is None:
        return None
    d = dict(row)
    return Tier1PredictionRow(
        id=d["id"], event_title=d["event_title"], instrument=d["instrument"],
        event_time_utc=d["event_time_utc"], value=d["value"], confidence=d["confidence"],
        source=d["source"], predicted_direction=d["predicted_direction"],
        logged_at_utc=d["logged_at_utc"],
    )


def _check_tier1_odds(p_higher: Optional[float], p_in_line: Optional[float], p_lower: Optional[float],
                      p_status: str) -> None:
    """'full' = three probabilities summing to 1; 'one_sided' = exactly one of higher / lower. ValueError otherwise."""
    known = [p for p in (p_higher, p_in_line, p_lower) if p is not None]
    if any(not math.isfinite(p) or not -1e-9 <= p <= 1 + 1e-9 for p in known):
        raise ValueError(f"probabilities must be between 0 and 1, got {known}")
    if p_status == TIER1_ODDS_FULL:
        valid = len(known) == 3 and abs(sum(known) - 1.0) < 1e-6
    elif p_status == TIER1_ODDS_ONE_SIDED:
        valid = len(known) == 1 and p_in_line is None
    else:
        raise ValueError(f"p_status={p_status!r} is not valid — must be {TIER1_ODDS_FULL} or {TIER1_ODDS_ONE_SIDED}")
    if not valid:
        raise ValueError(f"p_status {p_status!r} does not fit higher={p_higher} in_line={p_in_line} lower={p_lower}")


def record_tier1_odds(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime, value: str,
    p_higher: Optional[float], p_in_line: Optional[float], p_lower: Optional[float], p_status: str,
    logged_at_utc: dt.datetime,
) -> int:
    """
    Appends one display-only odds row for an occurrence: market probabilities of the print against the forecast.
    It is not a call: the direction is the neutral / Guessing no-call pair, and the instrument is
    TIER1_ODDS_INSTRUMENT because the odds are about the number, not about one instrument's price.
    ValueError for odds that do not fit p_status, a naive stamp, or a read at or after the release.
    """
    _check_tier1_odds(p_higher, p_in_line, p_lower, p_status)
    if logged_at_utc.tzinfo is None or logged_at_utc.utcoffset() is None:
        raise ValueError(f"logged_at_utc must be timezone-aware, got naive {logged_at_utc!r}")
    if logged_at_utc >= event_time_utc:
        raise ValueError(f"odds read at {logged_at_utc.isoformat()} are not before the release "
                         f"{event_time_utc.isoformat()}")
    cursor = conn.execute(
        "INSERT INTO tier1_predictions (event_title, instrument, event_time_utc, value, confidence, source, "
        "predicted_direction, logged_at_utc, p_higher, p_in_line, p_lower, p_source, p_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_title, TIER1_ODDS_INSTRUMENT, event_time_utc.isoformat(), value, "Guessing", TIER1_ODDS_SOURCE,
         Direction.NEUTRAL.value, logged_at_utc.isoformat(), p_higher, p_in_line, p_lower, TIER1_ODDS_LADDER, p_status),
    )
    conn.commit()
    return cursor.lastrowid


def get_latest_tier1_odds_bulk(
    conn: sqlite3.Connection, event_titles: list[str],
) -> dict[tuple[str, str], Tier1OddsRow]:
    """
    Newest odds row read strictly before the release per (event_title, event_time_utc); an occurrence without
    odds is absent. Keys are normalised like get_latest_print_predictions_bulk().
    """
    if not event_titles:
        return {}
    placeholders = ",".join("?" for _ in event_titles)
    rows = conn.execute(
        f"SELECT * FROM tier1_predictions WHERE event_title IN ({placeholders}) AND source = ? "
        "AND julianday(logged_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(logged_at_utc) DESC, id DESC", (*event_titles, TIER1_ODDS_SOURCE),
    ).fetchall()
    latest: dict[tuple[str, str], Tier1OddsRow] = {}
    for row in rows:
        key = (row["event_title"], dt.datetime.fromisoformat(row["event_time_utc"]).isoformat())
        if key not in latest:
            latest[key] = Tier1OddsRow(**{name: row[name] for name in Tier1OddsRow.__dataclass_fields__})
    return latest


def get_latest_tier1_odds(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime,
) -> Optional[Tier1OddsRow]:
    """The newest odds row read strictly before this release, or None. Release times are compared as instants."""
    row = conn.execute(
        "SELECT * FROM tier1_predictions WHERE event_title = ? AND source = ? "
        "AND julianday(event_time_utc) = julianday(?) AND julianday(logged_at_utc) < julianday(event_time_utc) "
        "ORDER BY julianday(logged_at_utc) DESC, id DESC LIMIT 1",
        (event_title, TIER1_ODDS_SOURCE, event_time_utc.isoformat()),
    ).fetchone()
    return None if row is None else Tier1OddsRow(**{name: row[name] for name in Tier1OddsRow.__dataclass_fields__})


def get_pre_release_tier1_values(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime, source: str,
) -> list[str]:
    """The value text of every pre-release Tier 1 row of `source` for this occurrence, any instrument, oldest first."""
    rows = conn.execute(
        "SELECT value FROM tier1_predictions WHERE event_title = ? AND source = ? "
        "AND julianday(event_time_utc) = julianday(?) AND julianday(logged_at_utc) <= julianday(event_time_utc) "
        "ORDER BY id", (event_title, source, event_time_utc.isoformat()),
    ).fetchall()
    return [row["value"] for row in rows]


_VALID_LATE_CHECK_REASONS = ("stale_call", "release_within_24h")


def record_tier1_late_check(
    conn: sqlite3.Connection,
    event_title: str,
    instrument: str,
    event_time_utc: dt.datetime,
    new_value: str,
    new_confidence: str,
    new_direction: str,
    source: str,
    reason: str,
    checked_at_utc: Optional[dt.datetime] = None,
) -> int:
    """
    Appends one late check for a judgment Tier 1 call (B3 / T7). The call of
    record is whatever get_latest_tier1_prediction_for_occurrence() returns
    (the row the dashboard shows); outcome is 'same' when new_direction
    equals its predicted_direction, else 'changed'. Never touches
    tier1_predictions -- the first pre-release call stands.

    ValueError when there is no call of record, when checked_at is naive or
    after event_time_utc (a check made after the release is hindsight), or
    when confidence / direction / reason is invalid.
    """
    if new_confidence not in _VALID_TIER1_CONFIDENCE:
        raise ValueError(
            f"new_confidence={new_confidence!r} is not valid — must be one of: "
            f"{', '.join(_VALID_TIER1_CONFIDENCE)}"
        )
    try:
        Direction(new_direction)
    except ValueError:
        valid = ", ".join(d.value for d in Direction)
        raise ValueError(f"new_direction={new_direction!r} is not valid — must be one of: {valid}")
    if reason not in _VALID_LATE_CHECK_REASONS:
        raise ValueError(
            f"reason={reason!r} is not valid — must be one of: {', '.join(_VALID_LATE_CHECK_REASONS)}"
        )
    checked_at = checked_at_utc or dt.datetime.now(dt.timezone.utc)
    if checked_at.tzinfo is None:
        raise ValueError("checked_at_utc must be timezone-aware")
    event_aware = event_time_utc if event_time_utc.tzinfo is not None else event_time_utc.replace(tzinfo=dt.timezone.utc)
    if checked_at > event_aware:
        raise ValueError("checked_at_utc is after event_time_utc -- a late check must be made before the release")
    call = get_latest_tier1_prediction_for_occurrence(conn, event_title, instrument, event_time_utc)
    if call is None:
        raise ValueError(f"no pre-release Tier 1 call of record for {event_title!r} / {instrument!r} at {event_time_utc.isoformat()}")
    outcome = "same" if new_direction == call.predicted_direction else "changed"
    cursor = conn.execute(
        "INSERT INTO tier1_late_checks (event_title, instrument, event_time_utc, call_of_record_id, "
        "call_direction, outcome, new_value, new_confidence, new_direction, source, reason, checked_at_utc) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event_title, instrument, event_time_utc.isoformat(), call.id, call.predicted_direction, outcome,
         new_value, new_confidence, new_direction, source, reason, checked_at.isoformat()),
    )
    conn.commit()
    return cursor.lastrowid


def _late_check_row(d: dict) -> Tier1LateCheckRow:
    return Tier1LateCheckRow(
        id=d["id"], event_title=d["event_title"], instrument=d["instrument"],
        event_time_utc=d["event_time_utc"], call_of_record_id=d["call_of_record_id"],
        call_direction=d["call_direction"], outcome=d["outcome"], new_value=d["new_value"],
        new_confidence=d["new_confidence"], new_direction=d["new_direction"], source=d["source"],
        reason=d["reason"], checked_at_utc=d["checked_at_utc"],
    )


def get_tier1_late_checks_for_occurrence(
    conn: sqlite3.Connection, event_title: str, instrument: str, event_time_utc: dt.datetime,
) -> list[Tier1LateCheckRow]:
    """Every late check for this occurrence, oldest first. Matched as instants (julianday), not strings."""
    rows = conn.execute(
        "SELECT * FROM tier1_late_checks WHERE event_title = ? AND instrument = ? "
        "AND julianday(event_time_utc) = julianday(?) ORDER BY julianday(checked_at_utc), id",
        (event_title, instrument, event_time_utc.isoformat()),
    ).fetchall()
    return [_late_check_row(dict(r)) for r in rows]


def get_latest_tier1_late_checks_bulk(
    conn: sqlite3.Connection, event_titles: list[str], instruments: list[str],
) -> dict[tuple[str, str, str], Tier1LateCheckRow]:
    """Newest late check per (event_title, instrument, event_time_utc); keys normalised like get_latest_tier1_predictions_bulk()."""
    if not event_titles or not instruments:
        return {}
    title_placeholders = ",".join("?" for _ in event_titles)
    instrument_placeholders = ",".join("?" for _ in instruments)
    rows = conn.execute(
        f"SELECT * FROM tier1_late_checks WHERE event_title IN ({title_placeholders}) "
        f"AND instrument IN ({instrument_placeholders}) "
        "ORDER BY event_title, instrument, event_time_utc, julianday(checked_at_utc) DESC, id DESC",
        (*event_titles, *instruments),
    ).fetchall()
    latest: dict[tuple[str, str, str], Tier1LateCheckRow] = {}
    for row in rows:
        d = dict(row)
        key = (d["event_title"], d["instrument"], dt.datetime.fromisoformat(d["event_time_utc"]).isoformat())
        if key not in latest:
            latest[key] = _late_check_row(d)
    return latest


_SNAPSHOT_KINDS = ("live", "reconstructed")


def _utc_iso(value: dt.datetime, name: str) -> str:
    """
    Normalise a tz-aware datetime to a UTC ISO string. The lookahead guard compares these strings
    lexicographically, which is only correct if every value is UTC with the same format, so naive
    datetimes are rejected and other offsets are converted (08:00-05:00 is 13:00Z, not 08:00Z).
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware, got naive {value!r}")
    return value.astimezone(dt.timezone.utc).isoformat()


def record_nowcast_snapshot(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime, nowcast_value: float,
    as_of_utc: dt.datetime, source: str, kind: str, rule_version: Optional[str] = None,
    inputs: Optional[dict] = None,
) -> int:
    """
    Append-only (spec 2026-10-15 ruling R1): a snapshot is never updated. A duplicate
    (title, release, as_of, kind) is ignored, so re-running a backfill is idempotent and a rule
    change must write a new rule_version/as_of rather than rewrite history.
    """
    if kind not in _SNAPSHOT_KINDS:
        raise ValueError(f"kind must be one of {_SNAPSHOT_KINDS}, got {kind!r}")
    event_iso = _utc_iso(event_time_utc, "event_time_utc")
    as_of_iso = _utc_iso(as_of_utc, "as_of_utc")
    conn.execute(
        "INSERT OR IGNORE INTO tier1_nowcast_snapshots (event_title, event_time_utc, nowcast_value, "
        "as_of_utc, source, kind, rule_version, inputs_json, recorded_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
        (event_title, event_iso, float(nowcast_value), as_of_iso, source, kind,
         rule_version, None if inputs is None else json.dumps(inputs, sort_keys=True),
         dt.datetime.now(dt.timezone.utc).isoformat()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM tier1_nowcast_snapshots WHERE event_title=? AND event_time_utc=? AND as_of_utc=? AND kind=?",
        (event_title, event_iso, as_of_iso, kind),
    ).fetchone()
    return row["id"]


def get_scored_nowcast_snapshot(
    conn: sqlite3.Connection, event_title: str, event_time_utc: dt.datetime,
    kinds: tuple[str, ...] = _SNAPSHOT_KINDS,
) -> Optional[sqlite3.Row]:
    """
    The snapshot that gets scored: the LATEST as_of_utc that is <= the release time (no lookahead),
    live preferred over reconstructed. None if there is no such snapshot.
    """
    release_iso = _utc_iso(event_time_utc, "event_time_utc")
    placeholders = ",".join("?" for _ in kinds)
    return conn.execute(
        f"SELECT * FROM tier1_nowcast_snapshots WHERE event_title = ? AND event_time_utc = ? "
        f"AND as_of_utc <= ? AND kind IN ({placeholders}) "
        "ORDER BY CASE kind WHEN 'live' THEN 0 ELSE 1 END, as_of_utc DESC, id DESC LIMIT 1",
        (event_title, release_iso, release_iso, *kinds),
    ).fetchone()


_REACTION_STATUSES = ("ok", "no_data")
_REACTION_CALLS = ("buy", "sell", "none")


def _check_quantile(value: float, name: str) -> float:
    """A baseline quantile is a finite fraction strictly between 0 and 1 (0.5 = median, 0.75 = 75th pct)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not 0 < value < 1:
        raise ValueError(f"{name} must be a finite number strictly between 0 and 1, got {value!r}")
    return float(value)


def record_release_reaction(
    conn: sqlite3.Connection, event_time_utc: dt.datetime, instrument: str, status: str,
    p0: Optional[float] = None, p5: Optional[float] = None, typical_abs_move: Optional[float] = None,
    reaction: Optional[str] = None, bar_source: str = "dukascopy_1m",
    *, baseline_quantile: float, reaction_multiple: float,
) -> int:
    """
    Append-only: the first row for (event_time_utc, instrument, baseline_quantile, reaction_multiple) wins and
    a duplicate is ignored, never updated, so a re-run is idempotent. Returns the row id (the existing row's id
    on a duplicate). Rows judged against another quantile or multiple are separate rows and never block each other.
    reaction_multiple (finite, > 0) is the multiple of typical_abs_move a move had to exceed. Both are
    required keyword arguments (no defaults) so a caller can never silently write an old version.

    status 'ok' needs p0 and p5 and derives move = p5 - p0 and move_pct = move / p0 * 100 (percent).
    status 'no_data' stores NULL prices/move/move_pct/reaction; passing p0, p5 or reaction with it is a
    contradictory call and raises ValueError (an append-only table must not silently drop data).
    typical_abs_move may be kept on either status. reaction is 'buy'/'sell'/'none' or None (no call).
    Prices and typical_abs_move must be finite (NaN/inf would be bound as NULL by sqlite).
    """
    if status not in _REACTION_STATUSES:
        raise ValueError(f"status must be one of {_REACTION_STATUSES}, got {status!r}")
    if reaction is not None and reaction not in _REACTION_CALLS:
        raise ValueError(f"reaction must be one of {_REACTION_CALLS} or None, got {reaction!r}")
    baseline_quantile = _check_quantile(baseline_quantile, "baseline_quantile")
    if isinstance(reaction_multiple, bool) or not isinstance(reaction_multiple, (int, float)) \
            or not math.isfinite(reaction_multiple) or reaction_multiple <= 0:
        raise ValueError(f"reaction_multiple must be finite and > 0, got {reaction_multiple!r}")
    event_iso = _utc_iso(event_time_utc, "event_time_utc")
    for name, value in (("p0", p0), ("p5", p5), ("typical_abs_move", typical_abs_move)):
        if value is not None and not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
    if typical_abs_move is not None and typical_abs_move < 0:
        raise ValueError(f"typical_abs_move must be >= 0, got {typical_abs_move!r}")
    move: Optional[float] = None
    move_pct: Optional[float] = None
    if status == "ok":
        if p0 is None or p5 is None:
            raise ValueError("status 'ok' requires both p0 and p5")
        if p0 == 0:
            raise ValueError("p0 must be non-zero to derive move_pct")
        p0, p5 = float(p0), float(p5)
        move = p5 - p0
        move_pct = round(move / p0 * 100.0, 6)
    elif p0 is not None or p5 is not None or reaction is not None:
        raise ValueError("status 'no_data' must not carry p0, p5 or reaction")
    conn.execute(
        "INSERT OR IGNORE INTO release_reactions (event_time_utc, instrument, status, p0, p5, move, "
        "move_pct, typical_abs_move, reaction, baseline_quantile, reaction_multiple, bar_source, "
        "computed_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (event_iso, instrument, status, p0, p5, move, move_pct,
         None if typical_abs_move is None else float(typical_abs_move), reaction, baseline_quantile,
         float(reaction_multiple), bar_source, dt.datetime.now(dt.timezone.utc).isoformat()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM release_reactions WHERE event_time_utc=? AND instrument=? AND baseline_quantile=? "
        "AND reaction_multiple=?",
        (event_iso, instrument, baseline_quantile, float(reaction_multiple)),
    ).fetchone()
    return row["id"]


def get_release_reactions(
    conn: sqlite3.Connection, instrument: str, quantile: float, multiple: float,
) -> dict[str, sqlite3.Row]:
    """
    Stored reactions for an instrument judged against the given baseline quantile AND reaction multiple, keyed
    by the UTC-normalised ISO event time. Both are required so a caller can never mix versions.
    """
    rows = conn.execute(
        "SELECT * FROM release_reactions WHERE instrument = ? AND baseline_quantile = ? AND reaction_multiple = ? "
        "ORDER BY event_time_utc",
        (instrument, float(quantile), float(multiple)),
    ).fetchall()
    return {r["event_time_utc"]: r for r in rows}


def record_reaction_baseline(
    conn: sqlite3.Connection, instrument: str, utc_hour: int, baseline_abs_move: float, n_windows: int,
    period_start_utc: dt.datetime, period_end_utc: dt.datetime, *, quantile: float,
) -> int:
    """
    Append-only: a duplicate (instrument, utc_hour, quantile, period_end_utc) is ignored. A refreshed
    baseline uses a later period_end_utc and is added alongside the old one. `baseline_abs_move` is the
    `quantile` of |5-min move|; `quantile` is a required keyword argument (no default). Returns the row id.
    """
    if isinstance(utc_hour, bool) or not isinstance(utc_hour, int) or not 0 <= utc_hour <= 23:
        raise ValueError(f"utc_hour must be an integer 0..23, got {utc_hour!r}")
    if not math.isfinite(baseline_abs_move) or baseline_abs_move < 0:
        raise ValueError(f"baseline_abs_move must be finite and >= 0, got {baseline_abs_move!r}")
    if n_windows < 0:
        raise ValueError(f"n_windows must be >= 0, got {n_windows!r}")
    quantile = _check_quantile(quantile, "quantile")
    start_iso = _utc_iso(period_start_utc, "period_start_utc")
    end_iso = _utc_iso(period_end_utc, "period_end_utc")
    if period_start_utc > period_end_utc:
        raise ValueError(f"period_start_utc {start_iso} is after period_end_utc {end_iso}")
    conn.execute(
        "INSERT OR IGNORE INTO reaction_baselines (instrument, utc_hour, baseline_abs_move, n_windows, "
        "period_start_utc, period_end_utc, computed_at_utc, quantile) VALUES (?,?,?,?,?,?,?,?)",
        (instrument, int(utc_hour), float(baseline_abs_move), int(n_windows), start_iso, end_iso,
         dt.datetime.now(dt.timezone.utc).isoformat(), quantile),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM reaction_baselines WHERE instrument=? AND utc_hour=? AND quantile=? AND period_end_utc=?",
        (instrument, int(utc_hour), quantile, end_iso),
    ).fetchone()
    return row["id"]


def get_latest_reaction_baselines(conn: sqlite3.Connection, instrument: str, quantile: float) -> dict[int, float]:
    """
    {utc_hour: value} for the given quantile from, per hour, the row with the latest period_end_utc (by
    instant). `quantile` is required so baselines of different quantiles are never mixed.
    """
    rows = conn.execute(
        "SELECT utc_hour, baseline_abs_move, period_end_utc FROM reaction_baselines "
        "WHERE instrument = ? AND quantile = ?",
        (instrument, float(quantile)),
    ).fetchall()
    best: dict[int, tuple[dt.datetime, float]] = {}
    for r in rows:
        end = dt.datetime.fromisoformat(r["period_end_utc"])
        current = best.get(r["utc_hour"])
        if current is None or end > current[0]:
            best[r["utc_hour"]] = (end, r["baseline_abs_move"])
    return {hour: value for hour, (_, value) in best.items()}
