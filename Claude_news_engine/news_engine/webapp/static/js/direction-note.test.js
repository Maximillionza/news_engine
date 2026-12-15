// webapp/static/js/direction-note.test.js
//
// "Direction unproven" (US30 on growth releases, 2026-12-15) on every screen that shows a direction. The server
// decides which release and symbol get the label (data_layer/direction_evidence.py); here it must be printed as
// sent beside an unchanged direction, and nothing may appear when the server sends none.
import "./dashboard/dom-setup.js";
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { render } from "../vendor/lit-html.js";
import { cardTemplate } from "./dashboard/card.js";
import { buildCardViewModel } from "./dashboard/card-view-model.js";
import { createCardFlipHandlers } from "./dashboard/card-flip.js";
import { callLineTemplate } from "./calendar/date-panel.js";
import { leanText, tier1RowHtml, sentimentRowHtml, briefCardHtml } from "./stats/rows.js";
import { releasesHtml } from "./stats/reaction.js";

const NOTE = "direction unproven";
const WHEN = "2099-01-01T13:30:00+00:00";
const noop = () => {};
const flipHandlers = { onFlipClick: noop, onRemoveClick: noop, onHistoryToggle: noop, onBreakdownToggle: noop,
  historyPanelContent: () => "", articleProgressionContent: () => "" };
const count = (text, needle) => text.split(needle).length - 1;

function textOf(template) {
  const box = document.createElement("div");
  render(template, box);
  return box.textContent.replace(/\s+/g, " ");
}

function cardText(symbol, featured, others = []) {
  return textOf(cardTemplate(buildCardViewModel({ symbol, symbol_class: "index_risk", events: [
    { event_title: "Retail Sales m/m", event_time_utc: WHEN, direction: "pending", ...featured }, ...others] }), flipHandlers));
}

const ARTICLE = { direction: "bearish", probability: 0.3, article_count: 8, top_contributions: [] };
const TIER1 = { predicted_direction: "bearish", confidence: "Likely", source: "Kalshi market-implied", value: "v", tier: "market_implied" };

test("card: the label stands above the calls in the pending and the resolved branch, the calls stay as sent", () => {
  for (const branch of [{}, { direction: "bearish", probability: 0.3, previous_direction: "pending" }]) {
    const text = cardText("US30", { ...branch, article_prediction: ARTICLE, tier1_prediction: TIER1, direction_note: NOTE });
    assert.equal(count(text, "US30: direction unproven"), 1, text);
    assert.ok(text.indexOf(NOTE) < text.indexOf("SELL"), text);
    assert.ok(text.includes("Article-based read: SELL 70%") && text.includes("Tier 1 [market-implied] (US30): SELL"), text);
  }
});

test("card: no label when the server sends none", () => {
  const text = cardText("XAUUSD", { direction: "bearish", probability: 0.3, article_prediction: ARTICLE, direction_note: null });
  assert.ok(text.includes("SELL 70%") && !text.includes("unproven"), text);
});

test("card: other-event rows carry their own label, not the featured event's", () => {
  const others = [
    { event_title: "Unemployment Claims", event_time_utc: WHEN, direction: "bearish", probability: 0.3, direction_note: null },
    { event_title: "ISM Services PMI", event_time_utc: "2099-01-05T15:00:00+00:00", direction: "bearish", probability: 0.3, direction_note: NOTE },
  ];
  const vm = buildCardViewModel({ symbol: "US30", symbol_class: "index_risk", events: [
    { event_title: "CPI m/m", event_time_utc: WHEN, direction: "pending", direction_note: null }, ...others] });
  assert.equal(vm.directionNote, null);
  assert.equal(vm.otherEvents.rows[0].directionNote, null);
  assert.equal(vm.otherTrackedEvents.rows[0].directionNote, NOTE);
  assert.equal(count(textOf(cardTemplate(vm, flipHandlers)), NOTE), 1);
});

test("card back: every past article call carries the label from its own response", async () => {
  const entry = { ...ARTICLE, scored_at_utc: "2026-12-14T10:00:00+00:00" };
  for (const [note, expected] of [[NOTE, 2], [null, 0]]) {
    globalThis.fetch = async () => ({ ok: true, json: async () => ({ progression: [entry, entry], direction_note: note }) });
    const state = new Map();
    const handlers = createCardFlipHandlers(state, { onRender: noop, onSymbolRemoved: noop });
    await handlers.onFlipClick("US30", true, "Retail Sales m/m");
    const html = handlers.articleProgressionContent(state.get("US30"));
    assert.equal(count(html, "SELL 70% (direction unproven)"), expected);
    assert.equal(count(html, "SELL 70%"), 2);
  }
});

test("calendar date panel: the label follows the symbol", () => {
  const call = { direction: "bearish", probability: 0.3, article_prediction: ARTICLE, print_prediction: null };
  assert.ok(textOf(callLineTemplate("US30", { ...call, direction_note: NOTE })).includes("US30 (direction unproven): SELL 70%"));
  assert.ok(textOf(callLineTemplate("XAUUSD", { ...call, direction_note: null })).includes("XAUUSD: SELL 70%"));
  assert.ok(!textOf(callLineTemplate("US30", null)).includes("unproven"));
});

const LEANS = { XAUUSD: "sell", US30: "sell" };
const LABELLED = "XAUUSD 🔴 potential SELL-OFF · US30 🔴 potential SELL-OFF (direction unproven)";

test("stats: leanText labels only the symbol the server names, and escapes the label", () => {
  assert.equal(leanText(LEANS, { US30: NOTE }), LABELLED);
  assert.equal(leanText(LEANS), "XAUUSD 🔴 potential SELL-OFF · US30 🔴 potential SELL-OFF");
  assert.ok(leanText(LEANS, { US30: "<b>" }).includes("(&lt;b&gt;)"));
});

test("stats: the Tier 1 row, the News row and the next-release card all show the label", () => {
  const call = { predicted: 0.4, verdict: null, leans: LEANS, note: null, kind: null };
  const row = { event_title: "Retail Sales m/m", event_time_utc: WHEN, forecast: 0.2, forecast_text: "0.2%", status: "pending",
    tier1_tracked: true, tier1: call, news: call, news_call: "higher", direction_notes: { US30: NOTE } };
  for (const html of [tier1RowHtml(row), sentimentRowHtml(row), briefCardHtml(row, "tier1", {}), briefCardHtml(row, "news", {})]) {
    assert.ok(html.includes(LABELLED), html);
  }
  assert.ok(!tier1RowHtml({ ...row, direction_notes: {} }).includes("unproven"));
});

test("market reaction: the implied lean and each same-minute event carry their own label", () => {
  const release = { event_time_utc: WHEN, move: -40, move_pct: -0.1, threshold: 20, reaction: "sell", lean: "sell", credit: "matched",
    cluster: [{ event_title: "Retail Sales m/m", lean: "sell", credit: "matched", impact_effective: "High", direction_note: NOTE },
      { event_title: "Unemployment Claims", lean: "buy", credit: "overruled", impact_effective: "Medium", direction_note: null }],
    hidden_in_cluster: 0, engine_call: null, note: null };
  const growth = releasesHtml({ event_title: "Retail Sales m/m", instrument: "US30", direction_note: NOTE, releases: [release] });
  assert.equal(count(growth, NOTE), 1, "its own lean; the claims row beside it has none");
  assert.ok(growth.includes("US30 🔴 potential SELL-OFF (direction unproven)"));
  const claims = releasesHtml({ event_title: "Unemployment Claims", instrument: "US30", direction_note: null, releases: [release] });
  assert.ok(claims.includes("Retail Sales m/m (High): 🔴 potential SELL-OFF (direction unproven) - "));
  assert.equal(count(claims, NOTE), 1);
});

test("history: the row, its Tier 1 badge and the why panel keep the call and add the label", async () => {
  // table.js binds its listeners at import, so the real page markup has to be there first.
  const page = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  document.body.innerHTML = page.slice(page.indexOf("<body"), page.indexOf("</body>")).replace(/<script[\s\S]*?<\/script>/g, "");
  const row = { event_title: "Retail Sales m/m", event_time_utc: "2026-11-17T13:30:00+00:00", previous: "0.1%", forecast: "0.2%",
    actual: "0.5%", unchanged_vs_previous: false, ne_prediction: "bearish", ne_confidence: 0.6, outcome: "Confirmed",
    unjudged_reason: null, source: "live", tier1_conflict: null, tier1_prediction: TIER1 };
  const replies = {
    "/api/history": { rows: [{ ...row, instrument: "US30", direction_note: NOTE }, { ...row, instrument: "XAUUSD", direction_note: null }] },
    "/api/history/stats": { overall: { correct: 0, wrong: 0, no_call: 0 }, by_event_title: {} },
  };
  const why = { progression: [{ ...ARTICLE, scored_at_utc: "2026-11-17T10:00:00+00:00" }], direction_note: NOTE };
  globalThis.fetch = async (url) => ({ ok: true, json: async () => replies[url] ?? why });
  const { loadHistoryIfNeeded } = await import("./history/table.js");
  await loadHistoryIfNeeded();

  const body = document.getElementById("history-tbody");
  const [us30, gold] = [...body.querySelectorAll("tr")].filter((tr) => !tr.classList.contains("history-drill-row"));
  assert.ok(us30.textContent.includes("Bearish") && us30.textContent.includes("Tier 1: bearish") && us30.textContent.includes("Correct"));
  assert.equal(count(us30.textContent, NOTE), 1);
  assert.ok(gold.textContent.includes("Bearish") && !gold.textContent.includes("unproven"));
  assert.ok(document.getElementById("history-legend").textContent.toLowerCase().includes(NOTE));

  us30.querySelector(".history-drill-toggle-btn").dispatchEvent(new window.Event("click", { bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(body.querySelector(".history-panel").textContent.includes("SELL 70% (direction unproven)"));
});
