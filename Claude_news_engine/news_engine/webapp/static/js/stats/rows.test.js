// webapp/static/js/stats/rows.test.js
import test from "node:test";
import assert from "node:assert/strict";
import {
  tier1RowHtml, combinedRowHtml, sentimentRowHtml, verdictChip, leanText,
  pickNextRow, briefCardHtml, scoreboardHtml, filterRows, yearsPresent, disclaimerHtml, componentFor, orderTier1,
  toSast, emptyRowHtml, tier1BodyHtml, tier1Criteria, rowKey, CRITERIA, AGREEMENT_TITLE,
  newsCallText, NEWS_LOW_TRUST_NOTE, marketCallText,
} from "./rows.js";

const base = { event_title: "CPI m/m", event_time_utc: "2026-10-14T12:30:00+00:00", forecast: 0.3, forecast_text: "0.3%",
  actual: 0.4, actual_text: "0.4%", status: "scored", tier1_tracked: true, nowcast_as_of_utc: "2026-10-12T06:06:00+00:00",
  pre_news_period: false, news: null, combined: null,
  tier1: { predicted: 0.4, verdict: "right", miss: 0, leans: { XAUUSD: "sell", US30: "sell" }, note: null, kind: "reconstructed" } };

const DISC = { pre_news: "PRE", reconstructed: "RECON", typical_reaction: "Typical reaction, not a trade signal." };

test("a tracked row shows the call, a Right chip and the reconstructed tag", () => {
  const html = tier1RowHtml(base);
  assert.ok(html.includes("Right") && html.includes("reconstructed"));
  assert.ok(html.includes("potential SELL-OFF"));
});

test("an untracked row is greyed with the not-tracked message", () => {
  const html = tier1RowHtml({ ...base, tier1_tracked: false, tier1: null });
  assert.ok(html.includes("row-off") && html.includes("Not tracked by Tier 1"));
});

test("a pending row shows pending and no verdict chip", () => {
  const html = tier1RowHtml({ ...base, status: "pending", actual_text: null, tier1: { ...base.tier1, verdict: null } });
  assert.ok(html.includes("pending") && !html.includes("chip-right"));
});

test("a not-scoreable row says so", () => {
  assert.ok(tier1RowHtml({ ...base, status: "not_scoreable", tier1: null, tier1_tracked: false }).includes("No forecast"));
});

test("verdictChip escapes unknown input and handles null", () => {
  assert.ok(verdictChip("right").includes("Right") && verdictChip("wrong").includes("Wrong"));
  assert.ok(verdictChip(null).includes("No call"));
  assert.ok(!verdictChip("<script>").includes("<script>"));
});

test("event text is escaped", () => {
  assert.ok(!tier1RowHtml({ ...base, event_title: "<script>x</script>" }).includes("<script>"));
});

test("leanText maps each lean and falls back to no clear lean", () => {
  assert.equal(leanText({ XAUUSD: "buy" }), "XAUUSD 🟢 potential BUY");
  assert.ok(leanText({ US30: "weird" }).includes("no clear lean"));
  assert.equal(leanText(null), "");
});

test("componentFor: CPI family and any row with a kind open the nowcast breakdown; untracked rows open nothing", () => {
  assert.equal(componentFor(base), "cleveland_nowcast");
  assert.equal(componentFor({ ...base, event_title: "Core CPI m/m", tier1: { ...base.tier1, kind: null } }), "cleveland_nowcast");
  assert.equal(componentFor({ ...base, event_title: "PPI m/m", tier1: { ...base.tier1, kind: null } }), null);
  assert.equal(componentFor({ ...base, event_title: "PPI m/m", tier1: { ...base.tier1, kind: "live" } }), "cleveland_nowcast");
  assert.equal(componentFor({ ...base, tier1_tracked: false, tier1: null }), null);
  assert.equal(componentFor({ ...base, tier1: null }), "cleveland_nowcast");   // tracked CPI with no stored call
});

test("a tracked row with no recorded call says so, is not greyed as untracked, and still opens the breakdown", () => {
  const html = tier1RowHtml({ ...base, tier1: null });
  assert.ok(html.includes("no call") && html.includes("No call") && !html.includes("Not tracked"));
  assert.ok(html.includes('data-component="cleveland_nowcast"'));
});

test("a clickable tier-1 row carries its metric; an untracked row is not clickable", () => {
  assert.ok(tier1RowHtml(base).includes('data-component="cleveland_nowcast"'));
  const off = tier1RowHtml({ ...base, tier1_tracked: false, tier1: null });
  assert.ok(!off.includes("data-component") && !off.includes("row-click"));
});

test("combined row shows all three calls, and flags Tier 1 only when news is missing", () => {
  const row = { ...base, news: null, combined: { predicted: 0.4, verdict: "right", note: "news_missing", leans: {}, kind: null } };
  const html = combinedRowHtml(row);
  assert.ok(html.includes("Tier 1 only") && html.includes("Right"));
  assert.ok(combinedRowHtml({ ...base, tier1_tracked: false, tier1: null }).includes("n/a"));
});

test("sentiment row: no news before the news start says so; a call shows its lean", () => {
  assert.ok(sentimentRowHtml({ ...base, pre_news_period: true }).includes("No news predictions before 12 Aug 2026"));
  assert.ok(sentimentRowHtml({ ...base }).includes("No news call"));
  const html = sentimentRowHtml({ ...base, news: { predicted: 0.35, verdict: "wrong", leans: { XAUUSD: "buy" }, note: null, kind: null } });
  assert.ok(html.includes("0.35") && html.includes("Wrong") && html.includes("potential BUY"));
});

// ---- next-release brief card -------------------------------------------------
const NOW = new Date("2026-10-15T08:00:00Z");
const pend = (title, time, extra = {}) => ({ ...base, event_title: title, event_time_utc: time, status: "pending", actual: null,
  actual_text: null, tier1: { predicted: 0.5, verdict: null, miss: null, leans: { XAUUSD: "sell" }, note: null, kind: "live" }, ...extra });

test("pickNextRow picks the soonest future pending row that has a call", () => {
  const rows = [
    pend("A", "2026-10-20T12:30:00+00:00"),
    pend("B", "2026-10-16T12:30:00+00:00"),
    pend("C", "2026-10-17T12:30:00+00:00"),
  ];
  assert.equal(pickNextRow(rows, NOW, "tier1").event_title, "B");
});

test("pickNextRow ignores past pending rows, scored rows and rows without a call", () => {
  const rows = [
    pend("past", "2026-10-14T12:30:00+00:00"),
    { ...base, event_time_utc: "2026-10-16T12:30:00+00:00" },                    // scored, not pending
    pend("nocall", "2026-10-16T13:30:00+00:00", { tier1: null }),
    pend("nopred", "2026-10-16T14:30:00+00:00", { tier1: { predicted: null, leans: {}, kind: null } }),
    pend("later", "2026-10-18T12:30:00+00:00"),
  ];
  assert.equal(pickNextRow(rows, NOW, "tier1").event_title, "later");
});

test("pickNextRow uses the sub-tab's own method and returns null when nothing qualifies", () => {
  assert.equal(pickNextRow([pend("A", "2026-10-20T12:30:00+00:00")], NOW, "news"), null);
  assert.equal(pickNextRow([], NOW, "combined"), null);
});

test("brief card shows name, SAST time, expected direction, number, lean and the disclaimer", () => {
  const html = briefCardHtml(pend("CPI m/m", "2026-10-16T12:30:00+00:00"), "tier1", DISC);
  assert.ok(html.includes("CPI m/m"));
  assert.ok(html.includes("2026-10-16 14:30 SAST"));                 // UTC+2
  assert.ok(html.includes("hotter than consensus"));                 // 0.5 vs 0.3
  assert.ok(html.includes("0.5") && html.includes("potential SELL-OFF"));
  assert.ok(html.includes("Typical reaction, not a trade signal."));
});

test("brief card: cooler, and in line within one published step of the forecast", () => {
  const cool = briefCardHtml(pend("CPI m/m", "2026-10-16T12:30:00+00:00", { tier1: { predicted: 0.1, leans: {}, kind: "live" } }), "tier1", DISC);
  assert.ok(cool.includes("cooler than consensus"));
  const flat = briefCardHtml(pend("CPI m/m", "2026-10-16T12:30:00+00:00", { tier1: { predicted: 0.34, leans: {}, kind: "live" } }), "tier1", DISC);
  assert.ok(flat.includes("in line with consensus"));
});

test("brief card with no row says there is no upcoming call, and escapes the title", () => {
  assert.ok(briefCardHtml(null, "combined", DISC).includes("No upcoming call yet."));
  assert.ok(!briefCardHtml(pend("<script>", "2026-10-16T12:30:00+00:00"), "tier1", DISC).includes("<script>"));
});

// ---- scoreboard, filters, disclaimers ---------------------------------------
const SB = { methods: {
  tier1: { scored: 8, right: 5, accuracy: 0.625, accuracy_shown: false, mean_miss: 0.123456 },
  news: { scored: 25, right: 15, accuracy: 0.6, accuracy_shown: true, mean_miss: null },
  combined: { scored: 0, right: 0, accuracy: null, accuracy_shown: false, mean_miss: null } },
  min_for_percent: 20, footnote: "Weights fixed at 70/30 until the 2027-01-15 review." };

test("scoreboard shows 'k of n', a percentage only when allowed, mean miss to 2dp with the unit, and the footnote", () => {
  const html = scoreboardHtml(SB, "%");
  assert.ok(html.includes("5 of 8") && !html.includes("63%"));
  assert.ok(html.includes("15 of 25 (60%)"));
  assert.ok(html.includes("0.12%") && !html.includes("0.123"));
  assert.ok(html.includes("Weights fixed at 70/30"));
  assert.ok(html.includes("0 of 0"));
});

test("filterRows and yearsPresent", () => {
  const rows = [base, { ...base, event_title: "NFP", event_time_utc: "2027-01-08T13:30:00+00:00" }];
  assert.deepEqual(yearsPresent(rows), [2026, 2027]);
  assert.equal(filterRows(rows, { year: 2027 }).length, 1);
  assert.equal(filterRows(rows, { month: 10 }).length, 1);
  assert.equal(filterRows(rows, { event: "CPI m/m" }).length, 1);
  assert.equal(filterRows(rows, {}).length, 2);
});

test("pre-news disclaimer shows on News/Combined only, when the range includes a pre-news row", () => {
  const rows = [{ ...base, pre_news_period: true }];
  assert.ok(disclaimerHtml(rows, "news", DISC).includes("PRE"));
  assert.ok(disclaimerHtml(rows, "combined", DISC).includes("PRE"));
  assert.ok(!disclaimerHtml(rows, "tier1", DISC).includes("PRE"));
  assert.ok(!disclaimerHtml([base], "news", DISC).includes("PRE"));
});

test("reconstructed disclaimer shows once under the Tier 1 table when a reconstructed row is present", () => {
  assert.equal((disclaimerHtml([base, base], "tier1", DISC).match(/RECON/g) || []).length, 1);
  assert.ok(!disclaimerHtml([{ ...base, tier1: { ...base.tier1, kind: "live" } }], "tier1", DISC).includes("RECON"));
});

test("orderTier1 puts tracked events first, newest first within each group", () => {
  const rows = [
    { ...base, event_title: "old tracked", event_time_utc: "2026-01-01T00:00:00+00:00" },
    { ...base, event_title: "new untracked", tier1_tracked: false, event_time_utc: "2026-10-01T00:00:00+00:00" },
    { ...base, event_title: "new tracked", event_time_utc: "2026-09-01T00:00:00+00:00" },
  ];
  assert.deepEqual(orderTier1(rows).map((r) => r.event_title), ["new tracked", "old tracked", "new untracked"]);
});

// ---- SAST display ------------------------------------------------------------
test("toSast adds two hours and rolls the date over after 22:00 UTC", () => {
  assert.deepEqual(toSast("2026-10-14T12:30:00+00:00"), { date: "2026-10-14", time: "14:30" });
  assert.deepEqual(toSast("2026-10-14T23:00:00+00:00"), { date: "2026-10-15", time: "01:00" });
});

test("table dates and the nowcast 'as of' text are shown in SAST", () => {
  const late = { ...base, event_time_utc: "2026-10-14T23:00:00+00:00", nowcast_as_of_utc: "2026-10-12T23:30:00+00:00" };
  const html = tier1RowHtml(late);
  assert.ok(html.includes("2026-10-15") && !html.includes("2026-10-14"));
  assert.ok(html.includes("nowcast as of 2026-10-13 01:30 SAST") && !html.includes("UTC"));
  assert.ok(combinedRowHtml(late).includes("2026-10-15"));
  assert.ok(sentimentRowHtml({ ...late, news: null }).includes("2026-10-15"));
});

test("brief card time still uses the same SAST conversion", () => {
  assert.ok(briefCardHtml(pend("CPI m/m", "2026-10-16T23:00:00+00:00"), "tier1", DISC).includes("2026-10-17 01:00 SAST"));
});

// ---- empty state and Tier 1 grouping ------------------------------------------
test("emptyRowHtml spans the table and says nothing matches", () => {
  const html = emptyRowHtml(7);
  assert.ok(html.includes('colspan="7"') && html.includes("No releases match this selection."));
});

test("tier1BodyHtml shows the empty message when there are no rows", () => {
  assert.ok(tier1BodyHtml([]).includes("No releases match this selection."));
});

test("tier1BodyHtml groups tracked first under captions, chronological newest first inside each", () => {
  const rows = [
    { ...base, event_title: "old tracked", event_time_utc: "2026-01-01T12:00:00+00:00" },
    { ...base, event_title: "new untracked", tier1_tracked: false, tier1: null, event_time_utc: "2026-10-01T12:00:00+00:00" },
    { ...base, event_title: "new tracked", event_time_utc: "2026-09-01T12:00:00+00:00" },
  ];
  const html = tier1BodyHtml(rows);
  const at = (t) => html.indexOf(t);
  assert.ok(at("Tracked by Tier 1") < at("new tracked") && at("new tracked") < at("old tracked"));
  assert.ok(at("old tracked") < at('Not tracked by Tier 1</th>') && at('Not tracked by Tier 1</th>') < at("new untracked"));
});

test("tier1BodyHtml omits a caption for an empty group", () => {
  const html = tier1BodyHtml([{ ...base }]);
  assert.ok(html.includes("Tracked by Tier 1") && !html.includes("Not tracked by Tier 1</th>"));
});

// ---- final review: separate populations ----------------------------------------
const SB2 = { methods: {
  tier1: { scored: 6, right: 4, accuracy: null, accuracy_shown: false, mean_miss: null,
    by_kind: { live: { scored: 2, right: 1 }, reconstructed: { scored: 4, right: 3 } } },
  news: { scored: 25, right: 15, accuracy: 0.6, accuracy_shown: true, mean_miss: null,
    by_kind: { live: { scored: 25, right: 15 }, reconstructed: { scored: 0, right: 0 } } },
  combined: { scored: 6, right: 5, accuracy: null, accuracy_shown: false, mean_miss: null,
    by_kind: { live: { scored: 2, right: 2 }, reconstructed: { scored: 4, right: 3 } }, with_news: { scored: 1, right: 1 } } },
  min_for_percent: 20, footnote: "F" };

test("scoreboard shows live / reconstructed counts per method and 'with news' for Combined only, no percentages", () => {
  const html = scoreboardHtml(SB2, "%");
  assert.ok(html.includes("live 1 of 2 · reconstructed 3 of 4"));          // Tier 1
  assert.ok(html.includes("live 15 of 25 · reconstructed 0 of 0"));        // News
  assert.ok(html.includes("live 2 of 2 · reconstructed 3 of 4"));          // Combined
  assert.equal((html.match(/with news/g) || []).length, 1);
  assert.ok(html.includes("with news 1 of 1"));
  assert.ok(html.includes("15 of 25 (60%)") && !/live 15 of 25 \(/.test(html));
});

test("scoreboard without the breakdown keys still renders the totals", () => {
  assert.ok(scoreboardHtml(SB, "%").includes("5 of 8") && !scoreboardHtml(SB, "%").includes("live "));
});

test("combined row carries the reconstructed chip when its Tier 1 call is reconstructed", () => {
  const recon = { ...base, combined: { predicted: 0.4, verdict: "right", note: "news_missing", leans: {}, kind: "reconstructed" } };
  assert.ok(combinedRowHtml(recon).includes("reconstructed"));
  const live = { ...recon, tier1: { ...base.tier1, kind: "live" }, combined: { ...recon.combined, kind: "live" } };
  assert.ok(!combinedRowHtml(live).includes("reconstructed"));
});

test("reconstructed disclaimer also shows under the Combined table when a reconstructed row is visible", () => {
  assert.equal((disclaimerHtml([base, base], "combined", DISC).match(/RECON/g) || []).length, 1);
  assert.ok(!disclaimerHtml([{ ...base, tier1: { ...base.tier1, kind: "live" } }], "combined", DISC).includes("RECON"));
  assert.ok(!disclaimerHtml([base], "news", DISC).includes("RECON"));
});

// ---- B1: hover criteria on tracked Tier 1 rows --------------------------------------
const NOWCAST_TEXT = "Scored when a Cleveland Fed nowcast was recorded before the release and a forecast and actual exist. "
  + "Call = nowcast above or below the forecast by at least one rounding step. Click the row for the inputs.";
const HAND_TEXT = "Scored when a hand-researched Tier 1 call was logged before the release. Direction only - no number.";
const handRow = { ...base, event_title: "PPI m/m", nowcast_as_of_utc: null,
  tier1: { predicted: null, verdict: "right", miss: null, leans: { XAUUSD: "sell" }, note: "hand-logged", kind: null } };

test("tier1Criteria states the scoring rule in plain language per kind of tracked row", () => {
  assert.equal(CRITERIA.nowcast, NOWCAST_TEXT);
  assert.equal(CRITERIA.handLogged, HAND_TEXT);
  assert.equal(tier1Criteria(base), NOWCAST_TEXT);
  assert.equal(tier1Criteria({ ...base, tier1: null }), NOWCAST_TEXT);          // tracked CPI, no snapshot yet
  assert.equal(tier1Criteria(handRow), HAND_TEXT);
  assert.equal(tier1Criteria({ ...base, tier1_tracked: false, tier1: null }), "");
});

test("a tracked row carries an info icon whose tooltip is the criteria text", () => {
  const html = tier1RowHtml(base);
  assert.ok(html.includes(`title="${NOWCAST_TEXT}"`));
  assert.ok(html.includes('class="info-btn row-info"'));
  assert.ok(tier1RowHtml(handRow).includes(`title="${HAND_TEXT}"`));
  assert.ok(!tier1RowHtml({ ...base, tier1_tracked: false, tier1: null }).includes("row-info"));
});

test("every tracked row is clickable by its row key; hand-logged rows open readings only (no component list)", () => {
  const key = `CPI m/m|${Date.parse("2026-10-14T12:30:00Z")}`;
  assert.equal(rowKey(base), key);
  assert.ok(tier1RowHtml(base).includes(`data-row="${key}" data-view="tier1"`));
  const hand = tier1RowHtml(handRow);
  assert.ok(hand.includes("row-click") && hand.includes('data-row="PPI m/m|') && !hand.includes("data-component"));
});

test("row key and tooltip are escaped", () => {
  const html = tier1RowHtml({ ...base, event_title: 'A"B<x>' });
  assert.ok(!html.includes('A"B') && !html.includes("<x>"));
});

test("a tracked combined row opens the Combined readings; an untracked one is not clickable", () => {
  assert.ok(combinedRowHtml(base).includes('data-view="combined"') && combinedRowHtml(base).includes('data-component="combined"'));
  assert.ok(!combinedRowHtml({ ...base, tier1_tracked: false, tier1: null }).includes("data-row"));
});

// ---- B3: article count and lean on the News table ------------------------------------
const newsCall = { predicted: 0.35, verdict: "wrong", leans: { XAUUSD: "buy" }, note: "scaled", kind: null };

test("news row shows the article count and the signed lean to 2 decimals", () => {
  const html = sentimentRowHtml({ ...base, news: newsCall, detail: { news_article_count: 7, news_lean: 0.5 } });
  assert.ok(html.includes("7 articles") && html.includes("lean +0.50"));
  const neg = sentimentRowHtml({ ...base, news: newsCall, detail: { news_article_count: 1, news_lean: -0.254 } });
  assert.ok(neg.includes("1 article") && !neg.includes("1 articles") && neg.includes("lean -0.25"));
});

test("a no-call news row still shows any article count and lean it has, and dashes when it has none", () => {
  const html = sentimentRowHtml({ ...base, detail: { news_article_count: 4, news_lean: 0.2 } });
  assert.ok(html.includes("No news call") && html.includes("4 articles") && html.includes("lean +0.20"));
  const bare = sentimentRowHtml({ ...base, pre_news_period: true, detail: null });
  assert.ok(bare.includes("No news predictions before 12 Aug 2026") && bare.includes("—"));
});

test("the empty brief card names the impact levels when the chips are filtering", () => {
  assert.ok(briefCardHtml(null, "combined", DISC, true).includes("No upcoming call yet for the selected impact levels."));
  assert.ok(briefCardHtml(null, "combined", DISC, false).includes("No upcoming call yet.<"));
  assert.ok(briefCardHtml(null, "combined", DISC).includes("No upcoming call yet.<"));
});

const combinedBase = { ...base, news: { predicted: 0.2, verdict: "right", leans: {}, note: null }, combined: { predicted: 0.3, verdict: "right", leans: {}, note: null } };

test("tier tag shows the served tier", () => {
  assert.ok(tier1RowHtml({ ...base, tier1_tier: "formula" }).includes(">formula<"));
  assert.ok(combinedRowHtml({ ...combinedBase, tier1_tier: "market_implied" }).includes(">market-implied<"));
  assert.ok(tier1RowHtml({ ...base, tier1_tier: "judgment" }).includes(">judgment<"));
});

// ---- FIX 5: market-implied calls show direction, implied number and verdict --------------------------
const marketCall = { predicted: null, surprise: null, miss: null, verdict: "right", leans: { XAUUSD: "sell" }, note: "hand-logged",
  kind: null, implied: 75, direction_word: "hotter" };
const nfpRow = { ...base, event_title: "Non-Farm Employment Change", forecast: 65, forecast_text: "65K", actual: 165, actual_text: "165K",
  nowcast_as_of_utc: null, tier1_tier: "market_implied", tier1: marketCall };
const gdpRow = { ...base, event_title: "Advance GDP q/q", forecast: 3.2, forecast_text: "3.2%", actual: 3.4, actual_text: "3.4%",
  nowcast_as_of_utc: null, tier1_tier: "market_implied",
  tier1: { ...marketCall, verdict: null, leans: {}, implied: 3.1765, direction_word: "in line" } };
const RIGHT = '<span class="chip chip-right">Right</span>';
const NOCALL = '<span class="chip chip-none">No call</span>';
const WRONG = '<span class="chip chip-wrong">Wrong</span>';

test("marketCallText gives the direction word and the number in the event's unit and precision", () => {
  assert.equal(marketCallText(nfpRow), "hotter · 75K");
  assert.equal(marketCallText(gdpRow), "in line · 3.2%");
  assert.equal(marketCallText({ ...nfpRow, forecast_text: "54.5", tier1: { ...marketCall, implied: 54.3559, direction_word: "cooler" } }),
    "cooler · 54.4");
  assert.equal(marketCallText({ ...nfpRow, forecast_text: "4.00%", tier1: { ...marketCall, implied: 4.25 } }), "hotter · 4.25%");
});

test("marketCallText shows the direction alone when no number could be read", () => {
  assert.equal(marketCallText({ ...nfpRow, tier1: { ...marketCall, implied: null, direction_word: "bearish" } }), "bearish");
});

test("marketCallText never prints a negative zero", () => {
  const row = { ...gdpRow, forecast_text: "0.0%", tier1: { ...marketCall, implied: -0.04, direction_word: "in line" } };
  assert.equal(marketCallText(row), "in line · 0.0%");
});

test("marketCallText is empty for a row with no word: formula, judgment, or no call", () => {
  assert.equal(marketCallText(base), "");
  assert.equal(marketCallText(handRow), "");
  assert.equal(marketCallText({ ...base, tier1: null }), "");
});

test("the Combined table's Tier 1 cell reads word, number and verdict for a market-implied row", () => {
  const nfp = combinedRowHtml(nfpRow);
  assert.ok(nfp.includes(`hotter · 75K · ${RIGHT}`) && nfp.includes(">market-implied<"));
  assert.ok(!nfp.includes(`— ${RIGHT}`));
  const gdp = combinedRowHtml(gdpRow);
  assert.ok(gdp.includes(`in line · 3.2% · ${NOCALL}`) && !gdp.includes(`— ${NOCALL}`));
  assert.ok(combinedRowHtml({ ...nfpRow, tier1: { ...marketCall, verdict: "wrong" } }).includes(`hotter · 75K · ${WRONG}`));
});

test("a market-implied row with no readable number shows direction and verdict and no invented number", () => {
  const html = combinedRowHtml({ ...nfpRow, tier1: { ...marketCall, implied: null, direction_word: "bearish", verdict: null } });
  assert.ok(html.includes(`bearish · ${NOCALL}`) && !html.includes(`— ${NOCALL}`));
});

test("a pending market-implied call says pending, not No call", () => {
  const pending = { ...nfpRow, status: "pending", actual: null, actual_text: null, tier1: { ...marketCall, verdict: null } };
  const html = combinedRowHtml(pending);
  assert.ok(html.includes("hotter · 75K · pending") && !html.includes(NOCALL));
});

test("the Tier 1 table shows word and number in the call column and the verdict in the result column", () => {
  const nfp = tier1RowHtml(nfpRow);
  assert.ok(nfp.includes("hotter · 75K") && !nfp.includes("hand-logged call") && nfp.includes(">market-implied<"));
  assert.ok(nfp.includes(`<td>${RIGHT}</td>`));
  const gdp = tier1RowHtml(gdpRow);
  assert.ok(gdp.includes("in line · 3.2%") && gdp.includes(`<td>${NOCALL}</td>`));
  assert.ok(tier1RowHtml({ ...nfpRow, tier1: { ...marketCall, implied: null, direction_word: "bearish" } }).includes("<td>bearish"));
});

test("formula and judgment rows render exactly as before", () => {
  const judgment = { ...handRow, tier1_tier: "judgment" };
  assert.ok(tier1RowHtml(judgment).includes("hand-logged call"));
  assert.ok(combinedRowHtml(judgment).includes(`— ${RIGHT}`));
  assert.ok(combinedRowHtml({ ...base, tier1_tier: "formula" }).includes(`0.4 ${RIGHT}`));
});

test("market-implied rows get their own hover criteria; a judgment row keeps the hand-logged text", () => {
  assert.equal(tier1Criteria(nfpRow), CRITERIA.marketImplied);
  assert.ok(!/hand-researched|no number/i.test(CRITERIA.marketImplied));
  assert.equal(tier1Criteria({ ...handRow, tier1_tier: "judgment" }), HAND_TEXT);
});

test("the market-implied word and number are escaped", () => {
  const html = combinedRowHtml({ ...nfpRow, forecast_text: "65<b>", tier1: { ...marketCall, direction_word: "<i>" } });
  assert.ok(!html.includes("<i>") && !html.includes("<b>"));
});

test("tier tag is absent when tier1_tier is null", () => {
  for (const t of [null, "guess"]) {
    assert.ok(!tier1RowHtml({ ...base, tier1_tier: t }).includes("tier-tag"));
    assert.ok(!combinedRowHtml({ ...combinedBase, tier1_tier: t }).includes("tier-tag"));
  }
  assert.ok(!tier1RowHtml({ ...base, tier1_tracked: false, tier1: null, tier1_tier: "formula" }).includes("tier-tag"));
});

test("agreement chip renders agree and disagree with their tooltips", () => {
  const a = combinedRowHtml({ ...combinedBase, agreement: "agree" });
  assert.ok(a.includes(">agree<") && a.includes('title="Tier 1 and News point the same way"'));
  const d = combinedRowHtml({ ...combinedBase, agreement: "disagree" });
  assert.ok(d.includes(">disagree<")
    && d.includes('title="Tier 1 and News point opposite ways; informational only, Combined is still 70/30"'));
});

test("no agreement chip when agreement is null", () => {
  const withNull = combinedRowHtml({ ...combinedBase, agreement: null });
  const { agreement, ...without } = { ...combinedBase, agreement: null };
  assert.equal(withNull, combinedRowHtml(without));
  assert.ok(!withNull.includes(">agree<") && !withNull.includes(">disagree<"));
});

test("agreement chip never uses the word conflict", () => {
  for (const ag of ["agree", "disagree"]) assert.ok(!/conflict/i.test(combinedRowHtml({ ...combinedBase, agreement: ag })));
  for (const v of Object.values(AGREEMENT_TITLE)) assert.ok(!/conflict/i.test(v));
});

test("the combined call cell is unchanged by the marker", () => {
  const callCell = `${"0.3"} ${verdictChip("right")}`;
  assert.ok(combinedRowHtml({ ...combinedBase, agreement: "disagree" }).includes(callCell));
  assert.ok(combinedRowHtml({ ...combinedBase, agreement: null }).includes(callCell));
});

// ---- B9 Task 3: News call word, no-call count, directional-only and the always-in-line baseline ----

test("newsCallText maps the three calls and is empty otherwise", () => {
  assert.equal(newsCallText("higher"), "calls higher");
  assert.equal(newsCallText("lower"), "calls lower");
  assert.equal(newsCallText("no_call"), "no call");
  assert.equal(newsCallText("no_call", "too few articles (n=2)"), "no call (too few articles (n=2))");
  assert.equal(newsCallText("no_call", "|lean| under 0.2"), "no call (|lean| under 0.2)");
  assert.equal(newsCallText("higher", "ignored"), "calls higher");
  assert.equal(newsCallText(null), "");
  assert.equal(newsCallText("<b>"), "");
});

test("sentiment row shows the call word and a no-call chip", () => {
  const none = sentimentRowHtml({ ...base, news: { predicted: 0.31, verdict: null, leans: {}, note: "scaled" }, news_call: "no_call",
    news_no_call_reason: "|lean| under 0.2" });
  assert.ok(none.includes("no call (|lean| under 0.2)") && none.includes("No call"));
  const up = sentimentRowHtml({ ...base, news: { predicted: 0.35, verdict: "right", leans: {}, note: null }, news_call: "higher" });
  assert.ok(up.includes("calls higher") && up.includes("Right"));
});

test("an unsized news call shows a dash for the number but still names the call", () => {
  const html = sentimentRowHtml({ ...base, news: { predicted: null, verdict: "right", leans: {}, note: "unsized" }, news_call: "higher" });
  assert.ok(html.includes("—") && html.includes("calls higher"));
});

test("combined row News cell names the call before the verdict chip", () => {
  const row = { ...base, news: { predicted: 0.3, verdict: null, leans: {}, note: null }, news_call: "no_call",
    news_no_call_reason: "|lean| under 0.2",
    combined: { predicted: 0.4, verdict: "right", note: null, leans: {}, kind: null } };
  assert.ok(combinedRowHtml(row).includes("no call (|lean| under 0.2)"));
});

test("news brief card uses the call word, never in line", () => {
  const row = pend("CPI m/m", "2026-10-16T12:30:00+00:00", { news: { predicted: 0.3, leans: {} }, news_call: "higher" });
  const html = briefCardHtml(row, "news", DISC);
  assert.ok(html.includes("hotter than consensus") && !html.includes("in line"));
  const cool = briefCardHtml({ ...row, news_call: "lower" }, "news", DISC);
  assert.ok(cool.includes("cooler than consensus") && !cool.includes("in line"));
  assert.equal(pickNextRow([{ ...row, news_call: "no_call" }], NOW, "news"), null);
  assert.equal(pickNextRow([row], NOW, "news").event_title, "CPI m/m");
});

test("scoreboard shows directional-only, the News no-call count and the always-in-line baseline with n", () => {
  const sb = { methods: {
    tier1: { scored: 8, right: 5, accuracy: 0.625, accuracy_shown: false, mean_miss: null, directional: { scored: 2, right: 1, accuracy: null, accuracy_shown: false } },
    news: { scored: 8, right: 5, accuracy: null, accuracy_shown: false, mean_miss: null, no_call: 23, no_call_weak_lean: 17, no_call_floor: 6,
      directional: { scored: 6, right: 4, accuracy: null, accuracy_shown: false } },
    combined: { scored: 25, right: 15, accuracy: 0.6, accuracy_shown: true, mean_miss: null,
      directional: { scored: 25, right: 15, accuracy: 0.6, accuracy_shown: true } } },
    in_line_baseline: { tier1: { scored: 19, right: 6, accuracy: null, accuracy_shown: false },
      news: { scored: 8, right: 2, accuracy: null, accuracy_shown: false },
      combined: { scored: 25, right: 10, accuracy: 0.4, accuracy_shown: true } },
    min_for_percent: 20, footnote: "Weights fixed at 70/30." };
  const html = scoreboardHtml(sb, "%");
  for (const t of ["Directional only", "1 of 2", "4 of 6", "15 of 25 (60%)", "no call on 23 of 31 graded releases (17 weak lean, 6 too few articles)",
    "Always in line (baseline)", "6 of 19", "2 of 8", "10 of 25 (40%)", "Weights fixed at 70/30."]) {
    assert.ok(html.includes(t), t);
  }
});

test("scoreboard without the new keys renders 0 of 0 for directional and no baseline numbers", () => {
  const html = scoreboardHtml(SB, "%");
  assert.ok(html.includes("0 of 0") && html.includes("Directional only") && html.includes("Always in line (baseline)"));
});

// ---- FIX A3 / B1: n beside every News word, the server's no-call reason, the low-trust note ----

const withN = (n, extra = {}) => ({ ...base, detail: { news_article_count: n }, ...extra });
const newsMc = { predicted: 0.35, verdict: "right", leans: {}, note: null };

test("combined and sentiment rows show n beside a call and beside a weak-lean no-call", () => {
  const up = withN(5, { news: newsMc, news_call: "higher" });
  assert.ok(combinedRowHtml(up).includes("calls higher · n=5") && sentimentRowHtml(up).includes("calls higher · n=5"));
  const weak = withN(5, { news: newsMc, news_call: "no_call", news_no_call_reason: "|lean| under 0.2" });
  assert.ok(sentimentRowHtml(weak).includes("no call (|lean| under 0.2) · n=5"));
});

test("a too-few-articles no-call names n once, from the server reason", () => {
  const few = withN(2, { news: newsMc, news_call: "no_call", news_no_call_reason: "too few articles (n=2)" });
  const html = sentimentRowHtml(few);
  assert.ok(html.includes("no call (too few articles (n=2))") && !html.includes("· n=2"));
  const unknown = withN(null, { news: newsMc, news_call: "no_call", news_no_call_reason: "too few articles (n unknown)" });
  assert.ok(combinedRowHtml(unknown).includes("no call (too few articles (n unknown))"));
});

test("an unrecoverable count reads n unknown beside a call", () => {
  const up = withN(null, { news: newsMc, news_call: "higher" });
  assert.ok(sentimentRowHtml(up).includes("calls higher · n unknown"));
});

test("the low-trust note shows only when the row says so", () => {
  const on = withN(5, { news: newsMc, news_call: "higher", news_low_trust: true });
  const off = withN(5, { news: newsMc, news_call: "higher", news_low_trust: false });
  assert.equal(NEWS_LOW_TRUST_NOTE, "News = article tone, not policy stance");
  assert.ok(combinedRowHtml(on).includes(NEWS_LOW_TRUST_NOTE) && sentimentRowHtml(on).includes(NEWS_LOW_TRUST_NOTE));
  assert.ok(!combinedRowHtml(off).includes(NEWS_LOW_TRUST_NOTE) && !sentimentRowHtml(off).includes(NEWS_LOW_TRUST_NOTE));
});

test("the news brief card shows n and the note", () => {
  const row = pend("CPI m/m", "2026-10-16T12:30:00+00:00", { news: { predicted: 0.3, leans: {} }, news_call: "higher",
    detail: { news_article_count: 4 }, news_low_trust: true });
  const html = briefCardHtml(row, "news", DISC);
  assert.ok(html.includes("n=4") && html.includes(NEWS_LOW_TRUST_NOTE));
  assert.ok(!briefCardHtml(row, "tier1", DISC).includes("n=4"));
});

// ---- display-only market odds: their own line (2026-12-15) ----
test("scoreboard: odds are 'too few' under 20 prints, then Brier against the base rate; absent without the field", () => {
  const few = { prints: 4, min_prints: 20, shown: false, brier: null, base_brier: null, one_sided: 1, forecast_changed: 0 };
  const enough = { prints: 24, min_prints: 20, shown: true, brier: 0.6123, base_brier: 0.6656, one_sided: 2, forecast_changed: 1 };
  const html = scoreboardHtml({ ...SB, odds: few, odds_all: enough }, "%");
  assert.ok(html.includes("Kalshi odds (display only, not part of any call)"));
  assert.ok(html.includes("This event: too few prints (4 of 20)") && html.includes("1 one-sided, not graded"));
  assert.ok(html.includes("All events: Brier 0.61 vs 0.67 for the base rate on 24 prints"));
  assert.ok(html.includes("2 one-sided, 1 with a later forecast, not graded") && html.includes("lower is better"));
  assert.ok(html.includes("5 of 8") && html.includes("15 of 25 (60%)"));       // the methods are untouched
  assert.ok(!scoreboardHtml(SB, "%").includes("Kalshi odds"));
});
