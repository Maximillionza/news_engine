// webapp/static/js/dashboard/card-view-model.js
//
// Pure functions: given one prediction event dict (from /api/predictions'
// events[0]) plus this card's UI-only state, compute every value the
// template needs already decided. Extracted from the original
// monolithic renderCard()'s ~20 nested closures — same responsibilities,
// now testable without a DOM. See
// docs/superpowers/specs/2026-09-11-frontend-rendering-refactor-design.md.

import { directionLabel, directionClass, directionPct, tier1DirectionLabel } from "../format.js";
import { NEWS_LOW_TRUST_NOTE, sastText } from "../stats/rows.js";

export function buildArticlePredictionViewModel(pred, prevPred) {
  if (!pred) return null;
  return {
    direction: pred.direction,
    dirClass: directionClass(pred.direction),
    label: directionLabel(pred.direction),
    pct: directionPct(pred.probability, pred.direction),
    articleCount: pred.article_count,
    probability: pred.probability,
    hasDiff: !!prevPred,
    prevDirection: prevPred?.direction,
    prevProbability: prevPred?.probability,
    currDirection: pred.direction,
    currProbability: pred.probability,
  };
}

export function buildArticlePredictionConflictViewModel(conflict) {
  if (!conflict) return null;
  return { titles: conflict.titles };
}

// B3 / T2: the stored tier value -> the short label shown on the Tier 1 line.
const TIER1_TIER_LABELS = { formula: "formula", judgment: "judgment", market_implied: "market-implied" };

function tier1TierLabel(tier) {
  return TIER1_TIER_LABELS[tier] ?? null;
}

export function buildTier1PredictionViewModel(tier1, symbolForCard) {
  if (!tier1) return null;
  return {
    symbolForCard,
    tierLabel: tier1TierLabel(tier1.tier),
    // B3 / T7: only a late check that changed the call is worth a line; "same" is silent.
    lateCheckChangedLabel: tier1.late_check?.outcome === "changed" ? directionLabel(tier1.late_check.new_direction) : null,
    directionLabel: tier1DirectionLabel(tier1),
    dirClass: directionClass(tier1.predicted_direction),
    confidence: tier1.confidence,
    source: tier1.source,
    value: tier1.value,
  };
}

// Display-only market odds beside the Tier 1 call (2026-12-15; server: webapp/tier1_odds_view.py). Words for the
// three outcomes: NFP has no in-line band (nothing is invented for it) and "hotter" would misread unemployment.
const ODDS_WORDS = {
  hot_cool: () => ({ higher: "hotter", inLine: "in line", lower: "cooler" }),
  above_below: (f) => ({ higher: `above ${f}`, inLine: `at ${f}`, lower: `below ${f}` }),
  above_at_below: (f) => ({ higher: `above ${f}`, inLine: `at ${f}`, lower: `below ${f}` }),
};
const ODDS_LEAN_LABELS = { higher: "Leans hotter", lower: "Leans cooler", in_line: "Leans in line" };
const oddsPct = (p) => `${Math.round(p * 100)}%`;

// `tier1` is the event's call or null: odds never stand in for a call, so without one the card says NO CALL
// (except for an odds-only title, which never has a call). No lean is named from a one-sided ladder.
export function buildTier1OddsViewModel(odds, tier1) {
  if (!odds) return null;
  const forecast = odds.forecast_text;
  const words = (ODDS_WORDS[odds.wording] ?? ODDS_WORDS.hot_cool)(forecast);
  const full = odds.status === "full";
  let split;
  let note = null;
  if (full && odds.wording === "above_below") {
    split = `${words.higher} ${oddsPct(odds.p_higher)} | ${words.lower} ${oddsPct(odds.p_lower)}`;
    note = `Exactly ${forecast} about ${oddsPct(odds.p_in_line)}`;
  } else if (full) {
    split = `${words.higher} ${oddsPct(odds.p_higher)} | ${words.inLine} ${oddsPct(odds.p_in_line)} | ${words.lower} ${oddsPct(odds.p_lower)}`;
  } else if (odds.p_higher != null) {
    split = `${words.higher} ${oddsPct(odds.p_higher)} | ${words.inLine} or ${words.lower} ${oddsPct(1 - odds.p_higher)} (cannot be split)`;
    note = "Kalshi has no usable strike to split the rest";
  } else {
    split = `${words.lower} ${oddsPct(odds.p_lower)} | ${words.inLine} or ${words.higher} ${oddsPct(1 - odds.p_lower)} (cannot be split)`;
    note = "Kalshi has no usable strike to split the rest";
  }
  return {
    // Odds read before a forecast revision stay visible, named as such and without a lean (2026-12-15).
    heading: `Odds vs ${odds.forecast_changed ? "old forecast " : ""}${forecast}`, split,
    noCall: !tier1 && !odds.odds_only,
    leanLabel: full && !odds.odds_only && !odds.forecast_changed ? (ODDS_LEAN_LABELS[odds.lean] ?? "No clear side") : null,
    note,
    source: `Market odds, Kalshi, read ${sastText(odds.read_at_utc)}`,
  };
}

export function buildTier1SentimentConflictViewModel(conflict) {
  if (!conflict) return null;
  return {
    tier1DirectionLabel: directionLabel(conflict.tier1_direction),
    tierLabel: tier1TierLabel(conflict.tier1_tier),
    sentimentDirectionLabel: directionLabel(conflict.sentiment_direction),
  };
}

export function buildTier1ConfidenceDowngradeViewModel(downgrade) {
  if (!downgrade) return null;
  return {
    displayedConfidence: downgrade.displayed_confidence,
    originalConfidence: downgrade.original_confidence,
    reason: downgrade.reason || null,
  };
}

const RELEVANCE_MAGNITUDE_NOTE_LABELS = {
  not_relevant: "Not confirmed relevant to this symbol",
  low_magnitude: "Low expected impact",
  unverified: "Relevance/magnitude not yet researched",
};

export function buildRelevanceMagnitudeNoteViewModel(note) {
  if (!note) return null;
  const label = RELEVANCE_MAGNITUDE_NOTE_LABELS[note];
  if (!label) return null;
  return { label };
}

export function buildPrintPredictionViewModel(printPred) {
  if (!printPred) return null;
  const label = printPred.direction === "higher" ? "HIGHER than forecast"
    : printPred.direction === "lower" ? "LOWER than forecast" : "IN LINE with forecast";
  const confPct = Math.round(printPred.confidence * 100);
  return { label, confPct };
}

// Since the 2026-12-06 three-way read, implied_probability is the chosen outcome's own probability:
// P(above forecast) for higher, P(below) for lower, P(exactly the forecast) for in_line. An in_line read
// means neither side passed 55%, not that in line is likely, so it is worded as "no clear side".
// A row stored before that (p_in_line explicitly null) holds one strike's yes price and a direction
// from the old rule, whose "lower" was the bug this fixed: it is shown as an older read, no direction.
export function kalshiReadWording(kalshi) {
  const pct = Math.round(kalshi.implied_probability * 100);
  if (kalshi.p_in_line === null) return { lead: "", label: "older single-strike read", detail: `${pct}% yes at the nearest strike` };
  if (kalshi.implied_direction === "higher") return { lead: "likely", label: "HIGHER than forecast", detail: `${pct}% implied` };
  if (kalshi.implied_direction === "lower") return { lead: "likely", label: "LOWER than forecast", detail: `${pct}% implied` };
  return { lead: "", label: "no clear side vs forecast", detail: `${pct}% exactly in line` };
}

export function buildKalshiReadViewModel(kalshi) {
  if (!kalshi) return null;
  return { ...kalshiReadWording(kalshi), openInterest: Math.round(kalshi.open_interest) };
}

export function buildTrendSignalViewModel(trend) {
  if (!trend) return null;
  const lean = trend.instrument_lean;
  return {
    direction: trend.direction,
    strength: trend.strength.toFixed(2),
    leanLabel: lean ? (lean === "bullish" ? "BUY" : "SELL") : null,
  };
}

export function buildBreakdownPanelViewModel(prediction) {
  const rows = [];
  if (prediction.article_prediction) {
    rows.push({ icon: "📰", text: `Article sentiment: ${directionLabel(prediction.article_prediction.direction)} (${prediction.article_prediction.article_count} articles)` });
  }
  if (prediction.print_prediction) {
    rows.push({ icon: "📊", text: `Print-direction lexicon: ${prediction.print_prediction.direction} (${Math.round(prediction.print_prediction.confidence * 100)}% conf.)` });
  }
  if (prediction.news_low_trust && (prediction.article_prediction || prediction.print_prediction)) {
    rows.push({ icon: "ℹ️", text: NEWS_LOW_TRUST_NOTE });
  }
  if (prediction.trend_signal) {
    const lean = prediction.trend_signal.instrument_lean;
    const leanLabel = lean ? ` — lean: ${lean === "bullish" ? "BUY" : "SELL"}` : "";
    rows.push({ icon: "📈", text: `Trend streak: ${prediction.trend_signal.direction} (strength ${prediction.trend_signal.strength.toFixed(2)})${leanLabel}` });
  }
  if (prediction.kalshi_read) {
    const k = kalshiReadWording(prediction.kalshi_read);
    rows.push({ icon: "💰", text: `Kalshi market: ${k.lead ? `${k.lead} ` : ""}${k.label} (${k.detail})` });
  }
  return { rows, isEmpty: rows.length === 0 };
}

export function buildEssenceArticleViewModel(e) {
  const essence = e.direction === "pending"
    ? { pending: true }
    : { pending: false, dirClass: directionClass(e.direction), label: directionLabel(e.direction), pct: directionPct(e.probability, e.direction) };
  const article = e.article_prediction
    ? { dirClass: directionClass(e.article_prediction.direction), label: directionLabel(e.article_prediction.direction), pct: directionPct(e.article_prediction.probability, e.article_prediction.direction) }
    : null;
  return { essence, article };
}

export function buildOtherEventTier1MarkerViewModel(tier1, symbolForCard) {
  if (!tier1) return null;
  return { symbolForCard, dirClass: directionClass(tier1.predicted_direction), label: tier1DirectionLabel(tier1) };
}

// Sibling/other-tracked-event row view model: title, when-label (optional,
// only for otherTrackedEventsHtml's cross-day list, not the same-time
// otherEventsHtml list), essence/article dual-numbers, and every marker
// (tier1, tier1 conflict, tier1 downgrade).
export function buildOtherEventRowViewModel(e, symbolForCard, includeWhenLabel) {
  return {
    title: e.event_title,
    whenLabel: includeWhenLabel ? e.event_time_utc : null,
    essenceArticle: buildEssenceArticleViewModel(e),
    tier1Marker: buildOtherEventTier1MarkerViewModel(e.tier1_prediction, symbolForCard),
    tier1Odds: buildTier1OddsViewModel(e.tier1_odds, e.tier1_prediction),
    hasConflict: !!e.tier1_sentiment_conflict,
    hasDowngrade: !!e.tier1_confidence_downgrade,
    downgradeDisplayedConfidence: e.tier1_confidence_downgrade?.displayed_confidence ?? null,
    hasRelevanceMagnitudeNote: !!buildRelevanceMagnitudeNoteViewModel(e.relevance_magnitude_note),
    relevanceMagnitudeNoteLabel: buildRelevanceMagnitudeNoteViewModel(e.relevance_magnitude_note)?.label ?? null,
    directionNote: e.direction_note ?? null,
  };
}

export function buildOtherEventsViewModel(events, symbolForCard) {
  if (!events || events.length === 0) return null;
  const simultaneous = events.slice(1).filter((e) => e.event_time_utc === events[0].event_time_utc);
  if (simultaneous.length === 0) return null;
  return {
    count: simultaneous.length,
    rows: simultaneous.map((e) => buildOtherEventRowViewModel(e, symbolForCard, false)),
  };
}

const OTHER_TRACKED_EVENTS_LIMIT = 3;

// Bug fix (2026-09-13, user-reported): this only ever excluded the exact
// same timestamp as the featured event — a sibling that already happened
// (its event_time_utc is in the past) had nothing stopping it from
// showing up in "Other tracked events" alongside genuinely upcoming ones.
// A resolved event belongs in the History tab, not this card's live/
// upcoming-context list. `now` is an explicit parameter (defaulting to
// the real clock) so this stays testable against a fixed point in time,
// same reasoning as other testable "now" parameters in this codebase.
export function buildOtherTrackedEventsViewModel(allEvents, symbolForCard, now = new Date()) {
  if (!allEvents || allEvents.length === 0) return null;
  const featuredTime = allEvents[0].event_time_utc;
  const candidates = allEvents.slice(1).filter((e) => e.event_time_utc !== featuredTime && new Date(e.event_time_utc) >= now);
  const conflicts = candidates.filter((e) => e.tier1_sentiment_conflict);
  const nonConflicts = candidates.filter((e) => !e.tier1_sentiment_conflict);
  const rest = conflicts.concat(nonConflicts).slice(0, OTHER_TRACKED_EVENTS_LIMIT);
  if (rest.length === 0) return null;
  return { rows: rest.map((e) => buildOtherEventRowViewModel(e, symbolForCard, true)) };
}

// buildCardViewModel: the top-level entry point. `prediction` is one
// entry from /api/predictions' `predictions[].events[0]` PLUS its
// sibling `events` array (the whole symbol entry, per the API's actual
// shape: { symbol, symbol_class, events: [...] }). `uiState` is this
// card's entry from the cardState Map (Task 6), defaulting to {} for a
// card with no prior interaction.
export function buildCardViewModel(symbolEntry, uiState = {}) {
  const { symbol, symbol_class, events } = symbolEntry;

  // Ground truth: webapp/static/app.js's original renderCard() (still
  // present, untouched) early-returns for these two cases BEFORE it ever
  // destructures events[0] — an fx_cross symbol has no USD exposure to any
  // tracked event, so there is no essence/direction data at all, and an
  // empty `events` array (a newly-added symbol still awaiting its first
  // tracked event) has no `events[0]` to read. Both render only the header
  // (symbol + Remove button) plus one fixed line of text, with no flip
  // trigger wired up (the original only attaches the flip click listener
  // later, in code these early returns never reach). Replicating that
  // shape here, not guessing at it.
  if (symbol_class === "fx_cross") {
    return { symbol, kind: "fx_cross" };
  }
  if (!events || events.length === 0) {
    return { symbol, kind: "no_events" };
  }

  const next = events[0];

  if (next.direction === "pending") {
    const articlePrediction = buildArticlePredictionViewModel(next.article_prediction, next.previous_article_prediction);
    const tier1Prediction = buildTier1PredictionViewModel(next.tier1_prediction, symbol);
    const tier1Odds = buildTier1OddsViewModel(next.tier1_odds, next.tier1_prediction);
    const printPrediction = buildPrintPredictionViewModel(next.print_prediction);
    const kalshiRead = buildKalshiReadViewModel(next.kalshi_read);
    const trendSignal = buildTrendSignalViewModel(next.trend_signal);
    const tier1SentimentConflict = buildTier1SentimentConflictViewModel(next.tier1_sentiment_conflict);
    const tier1ConfidenceDowngrade = buildTier1ConfidenceDowngradeViewModel(next.tier1_confidence_downgrade);
    const relevanceMagnitudeNote = buildRelevanceMagnitudeNoteViewModel(next.relevance_magnitude_note);
    // Fix (Task 9, deferred from Task 4's review): the original renderCard()'s
    // equivalent check was `tier1PredictionLine` — a STRING concatenation of
    // tier1PredictionHtml() + tier1SentimentConflictHtml() +
    // tier1ConfidenceDowngradeHtml() (webapp/static/app.js, commit 79865bd) —
    // so a conflict or downgrade present with no tier1_prediction itself still
    // made that combined string non-empty and counted as "a signal". Checking
    // only `tier1Prediction` here missed that corner case (conflict/downgrade-
    // only), producing the wrong "Awaiting: <title>" heading instead of
    // "Awaiting essence score: <title>" when one of those two fires alone.
    const hasAnySignal = !!(articlePrediction || tier1Prediction || tier1Odds || tier1SentimentConflict
      || tier1ConfidenceDowngrade || printPrediction || kalshiRead || trendSignal);
    return {
      symbol, isPending: true,
      pendingHeading: hasAnySignal ? `Awaiting essence score: ${next.event_title}` : `Awaiting: ${next.event_title}`,
      eventTitle: next.event_title,
      eventTimeUtc: next.event_time_utc,
      directionNote: next.direction_note ?? null,
      articlePrediction,
      articlePredictionConflict: articlePrediction ? null : buildArticlePredictionConflictViewModel(next.article_prediction_conflict),
      tier1Prediction,
      tier1Odds,
      tier1SentimentConflict,
      tier1ConfidenceDowngrade,
      relevanceMagnitudeNote,
      printPrediction, kalshiRead, trendSignal,
      otherEvents: buildOtherEventsViewModel(events, symbol),
      otherTrackedEvents: buildOtherTrackedEventsViewModel(events, symbol),
      next, uiState,
    };
  }

  const pct = directionPct(next.probability, next.direction);
  const dirClass = directionClass(next.direction);
  const hasPreviousChange = next.previous_probability !== null && next.previous_probability !== undefined
    && next.previous_direction !== "pending"
    && Math.abs(next.previous_probability - next.probability) > 1e-6;
  const justReleased = next.previous_direction === "pending" && next.direction !== "pending";
  const articlePrediction = buildArticlePredictionViewModel(next.article_prediction, next.previous_article_prediction);

  return {
    symbol, isPending: false,
    eventTitle: next.event_title, eventTimeUtc: next.event_time_utc,
    directionNote: next.direction_note ?? null,
    direction: next.direction, pct, dirClass, directionLabel: directionLabel(next.direction), probability: next.probability,
    justReleased,
    hasPreviousChange,
    prevDirection: next.previous_direction, prevProbability: next.previous_probability,
    articlePrediction,
    articlePredictionConflict: articlePrediction ? null : buildArticlePredictionConflictViewModel(next.article_prediction_conflict),
    tier1Prediction: buildTier1PredictionViewModel(next.tier1_prediction, symbol),
    tier1Odds: buildTier1OddsViewModel(next.tier1_odds, next.tier1_prediction),
    tier1SentimentConflict: buildTier1SentimentConflictViewModel(next.tier1_sentiment_conflict),
    tier1ConfidenceDowngrade: buildTier1ConfidenceDowngradeViewModel(next.tier1_confidence_downgrade),
    relevanceMagnitudeNote: buildRelevanceMagnitudeNoteViewModel(next.relevance_magnitude_note),
    printPrediction: buildPrintPredictionViewModel(next.print_prediction),
    kalshiRead: buildKalshiReadViewModel(next.kalshi_read),
    trendSignal: buildTrendSignalViewModel(next.trend_signal),
    otherEvents: buildOtherEventsViewModel(events, symbol),
    otherTrackedEvents: buildOtherTrackedEventsViewModel(events, symbol),
    breakdownPanel: buildBreakdownPanelViewModel(next),
    next, uiState,
  };
}
