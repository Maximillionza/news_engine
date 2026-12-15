// webapp/static/js/dashboard/card-view-model.test.js
import test from "node:test";
import assert from "node:assert/strict";
import {
  buildArticlePredictionViewModel, buildTier1PredictionViewModel,
  buildTier1SentimentConflictViewModel, buildTier1ConfidenceDowngradeViewModel, buildEssenceArticleViewModel,
  buildOtherEventsViewModel, buildOtherTrackedEventsViewModel, buildCardViewModel, buildBreakdownPanelViewModel,
  buildKalshiReadViewModel, buildTier1OddsViewModel,
} from "./card-view-model.js";

test("buildKalshiReadViewModel: a side read says 'likely' with that side's own probability", () => {
  const vm = buildKalshiReadViewModel({ implied_direction: "higher", implied_probability: 0.674, open_interest: 300.4 });
  assert.deepEqual(vm, { lead: "likely", label: "HIGHER than forecast", detail: "67% implied", openInterest: 300 });
  const low = buildKalshiReadViewModel({ implied_direction: "lower", implied_probability: 0.69, open_interest: 50 });
  assert.equal(low.label, "LOWER than forecast");
  assert.equal(low.detail, "69% implied");
});

test("buildKalshiReadViewModel: an in_line read is 'no clear side', never 'likely in line' at a small number", () => {
  // Unemployment Rate 2026-12-04 from the ladder: 36% lower, 30.5% exactly 4.1%, 33.5% higher.
  const vm = buildKalshiReadViewModel({ implied_direction: "in_line", implied_probability: 0.305, open_interest: 500 });
  assert.equal(vm.lead, "");
  assert.equal(vm.label, "no clear side vs forecast");
  assert.equal(vm.detail, "31% exactly in line");
  assert.equal(buildKalshiReadViewModel(null), null);
});

test("buildKalshiReadViewModel: a row from before the three-way read shows no direction", () => {
  // The 2026-12-01 Unemployment Rate row: stored 'lower' from a 35.5% yes at the forecast strike.
  const vm = buildKalshiReadViewModel({ implied_direction: "lower", implied_probability: 0.355, open_interest: 4331.7,
                                        p_higher: null, p_in_line: null, p_lower: null });
  assert.deepEqual(vm, { lead: "", label: "older single-strike read", detail: "36% yes at the nearest strike", openInterest: 4332 });
  const panel = buildBreakdownPanelViewModel({ kalshi_read: { implied_direction: "in_line", implied_probability: 0.5,
                                                              open_interest: 10, p_in_line: null } });
  assert.equal(panel.rows[0].text, "Kalshi market: older single-strike read (50% yes at the nearest strike)");
  // A three-way row with a real 0 in-line share is not mistaken for an old one.
  const zero = buildKalshiReadViewModel({ implied_direction: "in_line", implied_probability: 0, open_interest: 10,
                                          p_higher: 0.5, p_in_line: 0, p_lower: 0.5 });
  assert.equal(zero.label, "no clear side vs forecast");
});

test("buildBreakdownPanelViewModel words the Kalshi row the same way as the card", () => {
  const side = buildBreakdownPanelViewModel({ kalshi_read: { implied_direction: "lower", implied_probability: 0.69, open_interest: 50 } });
  assert.equal(side.rows[0].text, "Kalshi market: likely LOWER than forecast (69% implied)");
  const none = buildBreakdownPanelViewModel({ kalshi_read: { implied_direction: "in_line", implied_probability: 0.305, open_interest: 50 } });
  assert.equal(none.rows[0].text, "Kalshi market: no clear side vs forecast (31% exactly in line)");
});

test("buildArticlePredictionViewModel returns null when no prediction exists (never fabricated)", () => {
  assert.equal(buildArticlePredictionViewModel(null, null), null);
});

test("buildArticlePredictionViewModel computes dirClass/pct from a real prediction", () => {
  const vm = buildArticlePredictionViewModel({ direction: "bearish", probability: 0.44, article_count: 12 }, null);
  assert.equal(vm.dirClass, "bearish");
  assert.equal(vm.pct, 56); // directionPct complement for bearish
  assert.equal(vm.articleCount, 12);
  assert.equal(vm.hasDiff, false);
});

test("buildTier1PredictionViewModel returns null when no Tier1 row exists", () => {
  assert.equal(buildTier1PredictionViewModel(null, "XAUUSD"), null);
});

test("buildTier1PredictionViewModel maps the tier to a label, null when absent or unknown", () => {
  const base = { confidence: "Likely", predicted_direction: "bullish", source: "src", value: "v" };
  assert.equal(buildTier1PredictionViewModel({ ...base, tier: "formula" }, "XAUUSD").tierLabel, "formula");
  assert.equal(buildTier1PredictionViewModel({ ...base, tier: "judgment" }, "XAUUSD").tierLabel, "judgment");
  assert.equal(buildTier1PredictionViewModel({ ...base, tier: "market_implied" }, "XAUUSD").tierLabel, "market-implied");
  assert.equal(buildTier1PredictionViewModel(base, "XAUUSD").tierLabel, null);
  assert.equal(buildTier1PredictionViewModel({ ...base, tier: "other" }, "XAUUSD").tierLabel, null);
});

test("buildTier1PredictionViewModel: lateCheckChangedLabel only for a 'changed' late check", () => {
  const base = { confidence: "Likely", predicted_direction: "bullish", source: "src", value: "v", tier: "judgment" };
  const changed = { outcome: "changed", new_direction: "bearish", checked_at_utc: "2026-09-09T12:00:00+00:00" };
  assert.equal(buildTier1PredictionViewModel({ ...base, late_check: changed }, "XAUUSD").lateCheckChangedLabel, "SELL");
  assert.equal(buildTier1PredictionViewModel({ ...base, late_check: { ...changed, outcome: "same" } }, "XAUUSD").lateCheckChangedLabel, null);
  assert.equal(buildTier1PredictionViewModel({ ...base, late_check: null }, "XAUUSD").lateCheckChangedLabel, null);
  assert.equal(buildTier1PredictionViewModel(base, "XAUUSD").lateCheckChangedLabel, null);
});

test("buildTier1SentimentConflictViewModel carries the Tier 1 tier label", () => {
  const conflict = { tier1_direction: "bullish", sentiment_direction: "bearish" };
  assert.equal(buildTier1SentimentConflictViewModel({ ...conflict, tier1_tier: "judgment" }).tierLabel, "judgment");
  assert.equal(buildTier1SentimentConflictViewModel({ ...conflict, tier1_tier: "formula" }).tierLabel, "formula");
  assert.equal(buildTier1SentimentConflictViewModel(conflict).tierLabel, null);
});

test("buildTier1PredictionViewModel: a Guessing/neutral row reads NO CALL", () => {
  const vm = buildTier1PredictionViewModel(
    { confidence: "Guessing", predicted_direction: "neutral", source: "Cleveland Fed", value: "no confident call" },
    "XAUUSD",
  );
  assert.equal(vm.directionLabel, "NO CALL");
  assert.equal(vm.symbolForCard, "XAUUSD");
});

test("buildTier1ConfidenceDowngradeViewModel returns null with no downgrade", () => {
  assert.equal(buildTier1ConfidenceDowngradeViewModel(null), null);
});

test("buildTier1ConfidenceDowngradeViewModel passes through reason=null honestly, never fabricated text", () => {
  const vm = buildTier1ConfidenceDowngradeViewModel({ displayed_confidence: "Likely", original_confidence: "Certain", reason: null });
  assert.deepEqual(vm, { displayedConfidence: "Likely", originalConfidence: "Certain", reason: null });
});

test("buildEssenceArticleViewModel: pending essence with no article prediction", () => {
  const vm = buildEssenceArticleViewModel({ direction: "pending", probability: null, article_prediction: null });
  assert.equal(vm.essence.pending, true);
  assert.equal(vm.article, null);
});

test("buildEssenceArticleViewModel: real essence AND a real article prediction both surface, independently", () => {
  const vm = buildEssenceArticleViewModel({
    direction: "bearish", probability: 0.5,
    article_prediction: { direction: "bullish", probability: 0.559 },
  });
  assert.equal(vm.essence.pending, false);
  assert.equal(vm.essence.label, "SELL");
  assert.equal(vm.article.label, "BUY");
});

test("buildOtherEventsViewModel returns null when no simultaneous sibling exists", () => {
  const events = [{ event_time_utc: "2026-09-11T12:30:00Z" }];
  assert.equal(buildOtherEventsViewModel(events, "XAUUSD"), null);
});

test("buildOtherEventsViewModel includes only genuinely simultaneous siblings", () => {
  const events = [
    { event_title: "Core CPI m/m", event_time_utc: "2026-09-11T12:30:00Z" },
    { event_title: "CPI m/m", event_time_utc: "2026-09-11T12:30:00Z" },
    { event_title: "Unrelated Later Event", event_time_utc: "2026-09-12T09:00:00Z" },
  ];
  const vm = buildOtherEventsViewModel(events, "XAUUSD");
  assert.equal(vm.count, 1);
  assert.equal(vm.rows[0].title, "CPI m/m");
});

test("buildOtherTrackedEventsViewModel promotes conflict-flagged rows to the front before bounding", () => {
  const now = new Date("2026-09-11T00:00:00Z");
  const events = [
    { event_title: "Featured", event_time_utc: "2026-09-11T12:30:00Z" },
    { event_title: "No Conflict A", event_time_utc: "2026-09-12T12:30:00Z" },
    { event_title: "Has Conflict", event_time_utc: "2026-09-13T12:30:00Z", tier1_sentiment_conflict: { tier1_direction: "bullish", sentiment_direction: "bearish" } },
    { event_title: "No Conflict B", event_time_utc: "2026-09-14T12:30:00Z" },
    { event_title: "No Conflict C", event_time_utc: "2026-09-15T12:30:00Z" },
  ];
  const vm = buildOtherTrackedEventsViewModel(events, "XAUUSD", now);
  assert.equal(vm.rows[0].title, "Has Conflict", "the conflict row must be promoted to the front, not lost to the 3-item bound");
  assert.equal(vm.rows.length, 3);
});

test("buildOtherTrackedEventsViewModel excludes a sibling event that has already happened", () => {
  // Bug fix regression test: a past event (its own time already elapsed,
  // not just equal to the featured event's time) must never appear in
  // "Other tracked events" — that's what the History tab is for.
  const now = new Date("2026-09-13T00:00:00Z");
  const events = [
    { event_title: "Featured", event_time_utc: "2026-09-16T14:30:00Z" },
    { event_title: "PPI m/m", event_time_utc: "2026-09-10T12:30:00Z" }, // already happened relative to `now`
    { event_title: "Core CPI m/m", event_time_utc: "2026-09-11T12:30:00Z" }, // already happened relative to `now`
    { event_title: "Retail Sales m/m", event_time_utc: "2026-09-17T12:30:00Z" }, // genuinely upcoming
  ];
  const vm = buildOtherTrackedEventsViewModel(events, "XAUUSD", now);
  assert.equal(vm.rows.length, 1, "only the genuinely upcoming sibling should remain");
  assert.equal(vm.rows[0].title, "Retail Sales m/m");
  assert.ok(!vm.rows.some((r) => r.title === "PPI m/m" || r.title === "Core CPI m/m"), "past events must never appear here");
});

test("buildOtherTrackedEventsViewModel treats a sibling at exactly `now` as still current, not past", () => {
  const now = new Date("2026-09-13T12:30:00Z");
  const events = [
    { event_title: "Featured", event_time_utc: "2026-09-16T14:30:00Z" },
    { event_title: "Right Now", event_time_utc: "2026-09-13T12:30:00Z" },
  ];
  const vm = buildOtherTrackedEventsViewModel(events, "XAUUSD", now);
  assert.equal(vm.rows.length, 1, "an event exactly at `now` (e.g. still resolving) must not be treated as already past");
});

test("buildOtherTrackedEventsViewModel returns null when every sibling has already happened", () => {
  const now = new Date("2026-09-13T00:00:00Z");
  const events = [
    { event_title: "Featured", event_time_utc: "2026-09-16T14:30:00Z" },
    { event_title: "PPI m/m", event_time_utc: "2026-09-10T12:30:00Z" },
  ];
  assert.equal(buildOtherTrackedEventsViewModel(events, "XAUUSD", now), null);
});

test("buildCardViewModel: pending branch produces isPending:true with the right heading when a signal exists", () => {
  const symbolEntry = {
    symbol: "XAUUSD", symbol_class: "metal",
    events: [{
      direction: "pending", event_title: "Prelim UoM Consumer Sentiment", event_time_utc: "2026-09-11T16:00:00Z",
      article_prediction: { direction: "bearish", probability: 0.56, article_count: 139 },
      previous_article_prediction: null, article_prediction_conflict: null,
      tier1_prediction: null, tier1_sentiment_conflict: null, tier1_confidence_downgrade: null,
      print_prediction: null, kalshi_read: null, trend_signal: null,
    }],
  };
  const vm = buildCardViewModel(symbolEntry, {});
  assert.equal(vm.isPending, true);
  assert.match(vm.pendingHeading, /Awaiting essence score/);
});

test("buildCardViewModel: resolved branch computes pct/dirClass and passes uiState through untouched", () => {
  const symbolEntry = {
    symbol: "XAUUSD", symbol_class: "metal",
    events: [{
      direction: "bearish", probability: 0.5, event_title: "Core CPI m/m", event_time_utc: "2026-09-11T12:30:00Z",
      previous_direction: "bullish", previous_probability: 0.53,
      article_prediction: null, article_prediction_conflict: null,
      tier1_prediction: null, tier1_sentiment_conflict: null, tier1_confidence_downgrade: null,
      print_prediction: null, kalshi_read: null, trend_signal: null,
    }],
  };
  const uiState = { flipped: true };
  const vm = buildCardViewModel(symbolEntry, uiState);
  assert.equal(vm.isPending, false);
  assert.equal(vm.dirClass, "bearish");
  assert.equal(vm.hasPreviousChange, true, "a direction reversal from previous must be flagged, even though buildDiffStripHtml renders it as Reversed, not a delta");
  assert.equal(vm.uiState, uiState, "uiState must pass through unchanged for card.js to read");
});

// Fix round 1, Finding 1: the original, untouched renderCard() in
// webapp/static/app.js early-returns for symbol_class === "fx_cross" and
// for an empty/missing `events` array, BEFORE it ever destructures
// events[0] — buildCardViewModel() must replicate that, not crash trying
// to read events[0] off a symbol with no events (the real API shape
// webapp/predictions_service.py unconditionally produces for these cases).

test("buildCardViewModel: fx_cross symbol_class never touches events[0], never throws", () => {
  const symbolEntry = { symbol: "EURGBP", symbol_class: "fx_cross", events: [] };
  assert.doesNotThrow(() => buildCardViewModel(symbolEntry, {}));
  const vm = buildCardViewModel(symbolEntry, {});
  assert.equal(vm.kind, "fx_cross");
  assert.equal(vm.symbol, "EURGBP");
});

test("buildCardViewModel: empty events array never throws, distinct from fx_cross", () => {
  const symbolEntry = { symbol: "XAUUSD", symbol_class: "metal", events: [] };
  assert.doesNotThrow(() => buildCardViewModel(symbolEntry, {}));
  const vm = buildCardViewModel(symbolEntry, {});
  assert.equal(vm.kind, "no_events");
  assert.equal(vm.symbol, "XAUUSD");
});

test("buildCardViewModel: fx_cross takes priority even if events happens to be non-empty (matches the original's branch order)", () => {
  const symbolEntry = {
    symbol: "EURGBP", symbol_class: "fx_cross",
    events: [{ direction: "bearish", probability: 0.5, event_title: "Core CPI m/m", event_time_utc: "2026-09-11T12:30:00Z" }],
  };
  const vm = buildCardViewModel(symbolEntry, {});
  assert.equal(vm.kind, "fx_cross", "the original checks symbol_class before ever looking at events, so fx_cross wins regardless");
});

// Fix round 1, Finding 3: the BUY/SELL/INDECISIVE direction label is a
// decision that belongs in the view model, not recomputed inline in
// card.js's templates (which was happening 3 times).

test("buildArticlePredictionViewModel exposes a pre-computed label, not left for the template to decide", () => {
  const vm = buildArticlePredictionViewModel({ direction: "bearish", probability: 0.44, article_count: 12 }, null);
  assert.equal(vm.label, "SELL");
});

test("buildCardViewModel: resolved branch exposes a pre-computed directionLabel", () => {
  const symbolEntry = {
    symbol: "XAUUSD", symbol_class: "metal",
    events: [{
      direction: "bullish", probability: 0.62, event_title: "Core CPI m/m", event_time_utc: "2026-09-11T12:30:00Z",
      previous_direction: "pending", previous_probability: null,
      article_prediction: null, article_prediction_conflict: null,
      tier1_prediction: null, tier1_sentiment_conflict: null, tier1_confidence_downgrade: null,
      print_prediction: null, kalshi_read: null, trend_signal: null,
    }],
  };
  const vm = buildCardViewModel(symbolEntry, {});
  assert.equal(vm.directionLabel, "BUY");
});

test("buildBreakdownPanelViewModel adds the low-trust note only for flagged events with an article-based row", () => {
  const art = { direction: "bearish", probability: 0.7, article_count: 4 };
  const flagged = buildBreakdownPanelViewModel({ article_prediction: art, news_low_trust: true });
  assert.ok(flagged.rows.some((r) => r.text === "News = article tone, not policy stance"));
  const plain = buildBreakdownPanelViewModel({ article_prediction: art, news_low_trust: false });
  assert.ok(!plain.rows.some((r) => r.text.includes("article tone")));
  const empty = buildBreakdownPanelViewModel({ news_low_trust: true });
  assert.equal(empty.isEmpty, true);
});

// ---- display-only market odds beside the Tier 1 call (2026-12-15) ----
const ODDS = { forecast_text: "0.3%", p_higher: 0.22, p_in_line: 0.38, p_lower: 0.40, status: "full", lean: null,
  wording: "hot_cool", odds_only: false, read_at_utc: "2026-12-09T05:00:00+00:00" };
const CALL = { confidence: "Likely", predicted_direction: "neutral", source: "Cleveland", value: "0.24%", tier: "formula" };

test("odds: three outcomes, no clear side, source and SAST read time", () => {
  assert.deepEqual(buildTier1OddsViewModel(ODDS, CALL), {
    heading: "Odds vs 0.3%", split: "hotter 22% | in line 38% | cooler 40%", noCall: false, leanLabel: "No clear side",
    note: null, source: "Market odds, Kalshi, read 2026-12-09 07:00 SAST",
  });
  assert.equal(buildTier1OddsViewModel({ ...ODDS, lean: "higher" }, CALL).leanLabel, "Leans hotter");
  assert.equal(buildTier1OddsViewModel({ ...ODDS, lean: "in_line" }, CALL).leanLabel, "Leans in line");
  assert.equal(buildTier1OddsViewModel(null, CALL), null);
  assert.equal(buildTier1OddsViewModel(undefined, null), null);
});

test("odds: a one-sided ladder shows only the priced side, keeps NO CALL and names no lean", () => {
  const vm = buildTier1OddsViewModel({ ...ODDS, forecast_text: "-0.1%", p_higher: 0.28, p_in_line: null, p_lower: null,
    status: "one_sided" }, null);
  assert.equal(vm.split, "hotter 28% | in line or cooler 72% (cannot be split)");
  assert.equal(vm.noCall, true);
  assert.equal(vm.leanLabel, null);
  assert.equal(vm.note, "Kalshi has no usable strike to split the rest");
  const top = buildTier1OddsViewModel({ ...ODDS, p_higher: null, p_in_line: null, p_lower: 0.7, status: "one_sided",
    lean: "lower" }, null);
  assert.equal(top.split, "cooler 70% | in line or hotter 30% (cannot be split)");
  assert.equal(top.leanLabel, null);
  assert.equal(top.note, "Kalshi has no usable strike to split the rest");
});

test("odds: a revised forecast is named as old and the lean is dropped", () => {
  const vm = buildTier1OddsViewModel({ ...ODDS, lean: "higher", forecast_changed: true }, CALL);
  assert.equal(vm.heading, "Odds vs old forecast 0.3%");
  assert.equal(vm.leanLabel, null);
  assert.equal(vm.split, "hotter 22% | in line 38% | cooler 40%");
});

test("odds: NFP is above/below only, with the exact-forecast chance as a note and no in-line band", () => {
  const vm = buildTier1OddsViewModel({ ...ODDS, forecast_text: "92K", p_higher: 0.59, p_in_line: 0.01, p_lower: 0.40,
    lean: "higher", wording: "above_below" }, CALL);
  assert.equal(vm.split, "above 92K 59% | below 92K 40%");
  assert.equal(vm.note, "Exactly 92K about 1%");
  assert.equal(vm.leanLabel, "Leans hotter");
});

test("odds: Unemployment Rate shows odds only, never NO CALL and never a lean", () => {
  const vm = buildTier1OddsViewModel({ ...ODDS, forecast_text: "4.2%", p_higher: 0.6, p_in_line: 0.3, p_lower: 0.1,
    wording: "above_at_below", odds_only: true }, null);
  assert.equal(vm.split, "above 4.2% 60% | at 4.2% 30% | below 4.2% 10%");
  assert.equal(vm.noCall, false);
  assert.equal(vm.leanLabel, null);
});

test("odds reach the card in both branches and the sibling rows, and never touch the call or a conflict", () => {
  const event = (extra) => ({ event_title: "CPI m/m", event_time_utc: "2099-01-01T13:30:00+00:00", direction: "pending", ...extra });
  const pending = buildCardViewModel({ symbol: "XAUUSD", symbol_class: "metal", events: [
    event({ tier1_odds: ODDS }), event({ event_title: "Unemployment Rate", tier1_odds: { ...ODDS, odds_only: true } })] });
  assert.equal(pending.tier1Odds.heading, "Odds vs 0.3%");
  assert.equal(pending.tier1Prediction, null);
  assert.equal(pending.tier1SentimentConflict, null);
  assert.equal(pending.pendingHeading, "Awaiting essence score: CPI m/m");
  assert.equal(pending.otherEvents.rows[0].tier1Odds.split, "hotter 22% | in line 38% | cooler 40%");
  const resolved = buildCardViewModel({ symbol: "XAUUSD", symbol_class: "metal", events: [
    event({ direction: "bullish", probability: 0.7, tier1_prediction: CALL, tier1_odds: ODDS })] });
  assert.equal(resolved.tier1Odds.noCall, false);
  assert.equal(resolved.tier1Prediction.directionLabel, buildTier1PredictionViewModel(CALL, "XAUUSD").directionLabel);
});
