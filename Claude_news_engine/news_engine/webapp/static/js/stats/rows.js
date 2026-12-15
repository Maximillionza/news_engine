// webapp/static/js/stats/rows.js
//
// Pure string builders for the Stats tab: table rows, chips, the next-release brief card, the
// scoreboard and the disclaimers. No DOM access, so every function is unit-testable under plain Node.
import { escapeHtml, directionNoteHtml } from "../format.js";

const LEAN = { buy: "🟢 potential BUY", sell: "🔴 potential SELL-OFF", mixed: "⚪ no clear lean" };
const CPI_FAMILY = new Set(["CPI m/m", "Core CPI m/m"]);
const METHOD_LABEL = { tier1: "Tier 1 only", news: "News only", combined: "Combined (70/30)" };
const SAST_OFFSET_MS = 2 * 60 * 60 * 1000;

// The News side is pre-registered (server: |lean| >= 0.2 gives higher/lower, otherwise no call). The row field
// `news_call` is the only way the side reaches the UI; News is never described as "in line".
export const NEWS_CALL_TEXT = { higher: "calls higher", lower: "calls lower", no_call: "no call" };
// `reason` is the server's news_no_call_reason ("|lean| under 0.2", "too few articles (n=2)"); the text is the
// server's, so a threshold change never needs a UI edit. Absent reason -> plain "no call".
export function newsCallText(newsCall, reason) {
  if (!Object.prototype.hasOwnProperty.call(NEWS_CALL_TEXT, newsCall)) return "";
  if (newsCall === "no_call" && reason) return `no call (${reason})`;
  return NEWS_CALL_TEXT[newsCall];
}

// FIX B1: for the FOMC and CPI families the News lean is article tone, not the policy stance.
export const NEWS_LOW_TRUST_NOTE = "News = article tone, not policy stance";

// FIX A3: the signal-bearing article count beside every News word. null/undefined = not recoverable.
// A "too few articles" reason already names n, so it is not repeated.
export function newsCountText(row) {
  if (row.news_call === "no_call" && String(row.news_no_call_reason || "").startsWith("too few")) return "";
  const n = row.detail ? row.detail.news_article_count : null;
  return n == null || Number.isNaN(Number(n)) ? "n unknown" : `n=${Number(n)}`;
}

// " · calls higher · n=5" style tail for a News cell; "" when the row has no News call word.
export function newsWordWithCount(row) {
  const word = newsCallText(row.news_call, row.news_no_call_reason);
  if (!word) return "";
  const count = newsCountText(row);
  return count ? `${word} · ${count}` : word;
}

function lowTrustHtml(row) {
  return row.news_low_trust ? `<div class="meta-text-sm">${escapeHtml(NEWS_LOW_TRUST_NOTE)}</div>` : "";
}

// Up to 2 decimals, no trailing zeros: 0.4 -> "0.4", 89 -> "89", 0.3499 -> "0.35".
function num(n) {
  return n === null || n === undefined || Number.isNaN(Number(n)) ? "—" : String(Number(Number(n).toFixed(2)));
}

// The unit after a forecast's number ("65K" -> "K", "3.2%" -> "%", "54.5" -> "") and its published decimals.
function unitOf(text) { return String(text ?? "").replace(/^-?[\d.,]+/, "").trim(); }
function decimalsOf(text) {
  const m = /-?\d+(?:\.(\d+))?/.exec(String(text ?? ""));
  return m && m[1] ? m[1].length : 0;
}

// The implied median at the forecast's own precision and unit: 3.1765 against "3.2%" -> "3.2%".
function impliedText(value, forecastText) {
  const fixed = Number(value).toFixed(decimalsOf(forecastText));
  return `${Number(fixed) === 0 ? fixed.replace("-", "") : fixed}${unitOf(forecastText)}`;
}

// FIX 5: "hotter · 75K" for a market-implied call, the word alone when no number could be read, "" for every
// other row (the server sets direction_word on market-implied rows only). Not escaped: callers escape it.
export function marketCallText(row) {
  const call = row.tier1;
  if (!call || !call.direction_word) return "";
  return call.implied == null ? call.direction_word : `${call.direction_word} · ${impliedText(call.implied, row.forecast_text)}`;
}

export function verdictChip(verdict) {
  if (verdict === "right") return '<span class="chip chip-right">Right</span>';
  if (verdict === "wrong") return '<span class="chip chip-wrong">Wrong</span>';
  return '<span class="chip chip-none">No call</span>';
}

// One lean word ("🟢 potential BUY"); anything unknown reads as no clear lean.
export function leanLabel(lean) { return LEAN[lean] || LEAN.mixed; }

// `notes`: the server's {symbol: label} for leans whose direction is unproven (row.direction_notes).
export function leanText(leans, notes = {}) {
  return Object.entries(leans || {})
    .map(([sym, l]) => `${escapeHtml(sym)} ${leanLabel(l)}${directionNoteHtml((notes || {})[sym])}`).join(" · ");
}

// UTC ISO time -> SAST date and time. South Africa is a fixed UTC+2 (no DST), so a plain +2h is exact
// and the date rolls over for releases after 22:00 UTC.
export function toSast(isoUtc) {
  const iso = new Date(new Date(isoUtc).getTime() + SAST_OFFSET_MS).toISOString();
  return { date: iso.slice(0, 10), time: iso.slice(11, 16) };
}

function dateCell(row) { return escapeHtml(toSast(row.event_time_utc).date); }

// A tracked row is scored from a nowcast snapshot (CPI family, or any row whose call has a snapshot kind);
// every other tracked row is a hand-logged, direction-only call.
function isNowcastRow(row) {
  return CPI_FAMILY.has(row.event_title) || Boolean(row.tier1 && row.tier1.kind);
}

// Which breakdown a Tier 1 row opens when clicked, or null (untracked rows have nothing to open).
export function componentFor(row) {
  if (!row.tier1_tracked) return null;
  return isNowcastRow(row) ? "cleveland_nowcast" : null;
}

// Scoring criteria shown on hover over a tracked Tier 1 row's info icon (spec §5), in plain language.
export const CRITERIA = {
  nowcast: "Scored when a Cleveland Fed nowcast was recorded before the release and a forecast and actual exist. "
    + "Call = nowcast above or below the forecast by at least one rounding step. Click the row for the inputs.",
  handLogged: "Scored when a hand-researched Tier 1 call was logged before the release. Direction only - no number.",
  marketImplied: "Scored when a market-implied Tier 1 call was logged before the release and a forecast and actual exist. "
    + "Right or Wrong follows the call's direction against the forecast; an in-line call is not graded. "
    + "The implied number is shown for reference.",
};

export function tier1Criteria(row) {
  if (!row.tier1_tracked) return "";
  if (isNowcastRow(row)) return CRITERIA.nowcast;
  return row.tier1_tier === "market_implied" ? CRITERIA.marketImplied : CRITERIA.handLogged;
}

// Identifies a row for the click-through panel (title + release instant is unique in event_history).
// Epoch milliseconds, so no raw UTC date string leaks into the SAST-only markup.
export function rowKey(row) { return `${row.event_title}|${Date.parse(row.event_time_utc)}`; }

// Attributes that make a tracked row open its readings; `component` adds the inputs list beside them.
function clickAttrs(row, view, component) {
  const comp = component ? ` data-component="${escapeHtml(component)}"` : "";
  return ` class="row-click" data-row="${escapeHtml(rowKey(row))}" data-view="${view}"${comp}`;
}

const RECON_CHIP = ' <span class="chip chip-none">reconstructed</span>';

// The row's Tier 1 input came from the backfill (Combined inherits it), so it is tagged in both tables.
function isReconstructed(row) { return Boolean(row.tier1 && row.tier1.kind === "reconstructed"); }
function reconTag(row) { return isReconstructed(row) ? RECON_CHIP : ""; }

// Which Tier 1 source produced the call (served as tier1_tier); absent or unknown renders nothing.
export const TIER_LABEL = { formula: "formula", market_implied: "market-implied", judgment: "judgment" };
export function tierTag(row) {
  const label = TIER_LABEL[row.tier1_tier];
  return label ? ` <span class="meta-text-sm tier-tag">${label}</span>` : "";
}

// Informational only: whether Tier 1 and News lean the same way. Never changes the Combined call.
export const AGREEMENT_TITLE = {
  agree: "Tier 1 and News point the same way",
  disagree: "Tier 1 and News point opposite ways; informational only, Combined is still 70/30",
};
export function agreementChip(agreement) {
  return AGREEMENT_TITLE[agreement]
    ? ` <span class="chip chip-none" title="${escapeHtml(AGREEMENT_TITLE[agreement])}">${agreement}</span>` : "";
}

export function tier1RowHtml(row) {
  const title = escapeHtml(row.event_title);
  if (row.status === "not_scoreable") {
    return `<tr class="row-off"><td>${title}</td><td>${dateCell(row)}</td><td colspan="3">No forecast — not scoreable</td></tr>`;
  }
  if (!row.tier1_tracked) {
    return `<tr class="row-off"><td>${title}</td><td>${dateCell(row)}</td><td colspan="3">Not tracked by Tier 1</td></tr>`;
  }
  // Tracked, but Tier 1 may have recorded no call for this occurrence (e.g. no nowcast was captured).
  const call = row.tier1 || { predicted: null, verdict: null, leans: {}, note: null, kind: null };
  const tag = reconTag(row);
  const predicted = marketCallText(row)
    || (call.predicted == null ? (call.note === "hand-logged" ? "hand-logged call" : "no call") : num(call.predicted));
  const actual = row.status === "pending" ? "pending" : escapeHtml(row.actual_text ?? "");
  const result = row.status === "pending" ? "pending" : verdictChip(call.verdict);
  const asOf = row.nowcast_as_of_utc
    ? `<div class="meta-text-sm">nowcast as of ${escapeHtml(sastText(row.nowcast_as_of_utc))}</div>` : "";
  const criteria = escapeHtml(tier1Criteria(row));
  const icon = ` <span class="info-btn row-info" role="img" title="${criteria}" aria-label="${criteria}">&#9432;</span>`;
  return `<tr${clickAttrs(row, "tier1", componentFor(row))}><td>${title}${icon}${tag}${asOf}</td>`
    + `<td>${dateCell(row)}</td><td>${escapeHtml(predicted)}${tierTag(row)} <div class="meta-text-sm">${leanText(call.leans, row.direction_notes)}</div></td>`
    + `<td>${actual}</td><td>${result}</td></tr>`;
}

export function combinedRowHtml(row) {
  const title = escapeHtml(row.event_title);
  const c = row.combined;
  const cell = (call) => (call == null ? "—" : `${num(call.predicted)} ${verdictChip(call.verdict)}`);
  const market = marketCallText(row);
  const tier1Cell = market
    ? `${escapeHtml(market)} · ${row.status === "pending" ? "pending" : verdictChip(row.tier1.verdict)}` : cell(row.tier1);
  const newsCell = (call) => {
    if (call == null) return "—";
    const word = newsWordWithCount(row);
    return `${num(call.predicted)}${word ? ` · ${escapeHtml(word)}` : ""} ${verdictChip(call.verdict)}${lowTrustHtml(row)}`;
  };
  const flag = c && c.note === "news_missing" ? ' <span class="meta-text-sm">Tier 1 only</span>' : "";
  const attrs = row.tier1_tracked ? clickAttrs(row, "combined", "combined") : "";
  return `<tr${attrs}><td>${title}${reconTag(row)}</td><td>${dateCell(row)}</td><td>${escapeHtml(row.forecast_text ?? "")}</td>`
    + `<td>${tier1Cell + (row.tier1 ? tierTag(row) : "")}</td><td>${newsCell(row.news)}</td><td>${row.tier1_tracked ? cell(c) + flag + agreementChip(row.agreement) : "n/a"}</td>`
    + `<td>${row.status === "pending" ? "pending" : escapeHtml(row.actual_text ?? "")}</td></tr>`;
}

// Signed to 2 decimals: 0.5 -> "+0.50", -0.254 -> "-0.25".
export function signedLean(x) { return `${x > 0 ? "+" : ""}${Number(x).toFixed(2)}`; }

// "7 articles · lean +0.50" from the row's detail; "—" when neither is known.
function articlesLeanCell(row) {
  const d = row.detail || {};
  const parts = [];
  if (d.news_article_count != null) {
    const count = Number(d.news_article_count);
    parts.push(`${count} article${count === 1 ? "" : "s"}`);
  }
  if (d.news_lean != null) parts.push(`lean ${signedLean(d.news_lean)}`);
  return parts.length ? escapeHtml(parts.join(" · ")) : "—";
}

export function sentimentRowHtml(row) {
  const n = row.news;
  const title = escapeHtml(row.event_title);
  if (!n) {
    const why = row.pre_news_period ? "No news predictions before 12 Aug 2026" : "No news call";
    return `<tr class="row-off"><td>${title}</td><td>${dateCell(row)}</td><td>${articlesLeanCell(row)}</td>`
      + `<td colspan="3">${why}</td></tr>`;
  }
  const word = newsWordWithCount(row);
  return `<tr><td>${title}</td><td>${dateCell(row)}</td><td>${articlesLeanCell(row)}</td>`
    + `<td>${num(n.predicted)}${word ? ` · ${escapeHtml(word)}` : ""} <div class="meta-text-sm">${leanText(n.leans, row.direction_notes)}</div>${lowTrustHtml(row)}</td>`
    + `<td>${row.status === "pending" ? "pending" : escapeHtml(row.actual_text ?? "")}</td><td>${verdictChip(n.verdict)}</td></tr>`;
}

// ---- next-release brief card -------------------------------------------------

// Soonest upcoming row for this sub-tab's method: status pending, in the future, with a predicted number.
// News additionally needs a real call (higher/lower); a no-call or unsized-without-call row has nothing to brief.
export function pickNextRow(rows, now, method) {
  const nowMs = now.getTime();
  const candidates = (rows || []).filter((r) => {
    const call = r[method];
    const hasCall = method !== "news" || r.news_call === "higher" || r.news_call === "lower";
    return r.status === "pending" && call && call.predicted != null && r.forecast != null && hasCall
      && new Date(r.event_time_utc).getTime() > nowMs;
  });
  candidates.sort((a, b) => new Date(a.event_time_utc) - new Date(b.event_time_utc));
  return candidates[0] || null;
}

// "2026-10-16 14:30 SAST" from a UTC ISO time (South Africa is UTC+2, no DST).
export function sastText(iso) {
  const t = toSast(iso);
  return `${t.date} ${t.time} SAST`;
}

// Same rule as the server: within one step of the forecast's own published precision is "in line".
function stepOf(text) {
  const m = /-?\d+(?:\.(\d+))?/.exec(String(text ?? ""));
  return m ? Math.pow(10, -(m[1] ? m[1].length : 0)) : null;
}

export function expectedWord(forecast, predicted, forecastText) {
  const diff = predicted - forecast;
  const step = stepOf(forecastText);
  if (step !== null && Math.abs(diff) < step - 1e-9) return "in line with consensus";
  if (step === null && diff === 0) return "in line with consensus";
  return diff > 0 ? "hotter than consensus" : "cooler than consensus";
}

// News expectation comes from the pre-registered call, never from comparing its number with the forecast.
function newsExpectedWord(newsCall) {
  return newsCall === "lower" ? "cooler than consensus" : "hotter than consensus";
}

// `impactFiltered`: the impact chips are hiding some levels, so an empty card may just mean "none at these levels".
export function briefCardHtml(row, method, disclaimers, impactFiltered = false) {
  if (!row) {
    const none = impactFiltered ? "No upcoming call yet for the selected impact levels." : "No upcoming call yet.";
    return `<div class="brief-card"><b>Next release</b><div class="meta-text-sm">${none}</div></div>`;
  }
  const call = row[method];
  const unit = unitOf(row.forecast_text);
  const lean = leanText(call.leans, row.direction_notes);
  const newsTail = method === "news" ? ` · ${escapeHtml(newsCountText(row) || "")}` : "";
  const newsNote = method === "news" ? lowTrustHtml(row) : "";
  return `<div class="brief-card"><b>Next release: ${escapeHtml(row.event_title)}</b>`
    + `<div class="meta-text-sm">${escapeHtml(sastText(row.event_time_utc))}</div>`
    + `<div>Expected: ${method === "news" ? newsExpectedWord(row.news_call) : expectedWord(row.forecast, call.predicted, row.forecast_text)} `
    + `(call ${escapeHtml(num(call.predicted) + unit)} vs forecast ${escapeHtml(row.forecast_text ?? "")})${newsTail}</div>`
    + (lean ? `<div>${lean}</div>` : "") + newsNote
    + `<div class="meta-text-sm">${escapeHtml((disclaimers && disclaimers.typical_reaction) || "")}</div></div>`;
}

// ---- scoreboard --------------------------------------------------------------

// Counts only (no percentages): the spec keeps live and reconstructed calls, and blends with and
// without news, as separate populations even though the headline total adds them up.
function populationLines(m) {
  const kOfN = (c) => `${Number((c && c.right) || 0)} of ${Number((c && c.scored) || 0)}`;
  const lines = [];
  if (m.by_kind) lines.push(`live ${kOfN(m.by_kind.live)} · reconstructed ${kOfN(m.by_kind.reconstructed)}`);
  if (m.with_news) lines.push(`with news ${kOfN(m.with_news)}`);
  return lines.map((t) => `<div class="meta-text-sm">${t}</div>`).join("");
}

// "k of n (p%)" - the percentage only when the server says n is large enough to show it.
function rateText(r) {
  const x = r || { scored: 0, right: 0 };
  const pct = x.accuracy_shown ? ` (${Math.round(x.accuracy * 100)}%)` : "";
  return `${Number(x.right || 0)} of ${Number(x.scored || 0)}${pct}`;
}

// Display-only market odds (2026-12-15): a Brier score beside the base rate's, apart from the methods above it.
// The server decides when there are enough prints (`shown`).
function oddsScoreText(o) {
  const score = o.shown
    ? `Brier ${Number(o.brier).toFixed(2)} vs ${Number(o.base_brier).toFixed(2)} for the base rate on ${Number(o.prints)} prints`
    : `too few prints (${Number(o.prints)} of ${Number(o.min_prints)})`;
  const skipped = [o.one_sided ? `${Number(o.one_sided)} one-sided` : "",
    o.forecast_changed ? `${Number(o.forecast_changed)} with a later forecast` : ""].filter(Boolean);
  return skipped.length ? `${score}; ${skipped.join(", ")}, not graded` : score;
}

function oddsScoreHtml(sb) {
  if (!sb.odds) return "";
  const all = sb.odds_all ? `<div>All events: ${oddsScoreText(sb.odds_all)}</div>` : "";
  return '<div class="stats-odds meta-text-sm"><strong>Kalshi odds (display only, not part of any call)</strong>'
    + `<div>This event: ${oddsScoreText(sb.odds)}</div>${all}`
    + "<div>Brier score: how far the odds were from what happened, lower is better. Base rate: how often the event "
    + "came in higher, in line or lower before.</div></div>";
}

export function scoreboardHtml(sb, unit) {
  const u = escapeHtml(unit || "");
  const rows = ["tier1", "news", "combined"].map((key) => {
    const m = (sb.methods || {})[key] || { scored: 0, right: 0 };
    const pct = m.accuracy_shown ? ` (${Math.round(m.accuracy * 100)}%)` : "";
    const miss = m.mean_miss == null ? "" : `<div class="meta-text-sm">mean miss ${Number(m.mean_miss).toFixed(2)}${u}</div>`;
    const noCall = key === "news" && m.no_call != null
      ? `<div class="meta-text-sm">no call on ${Number(m.no_call)} of ${Number(m.scored || 0) + Number(m.no_call)} graded releases (${Number(m.no_call_weak_lean || 0)} weak lean, ${Number(m.no_call_floor || 0)} too few articles)</div>` : "";
    return `<tr><td>${METHOD_LABEL[key]}</td><td>${m.right} of ${m.scored}${pct}${populationLines(m)}${noCall}${miss}</td>`
      + `<td>${rateText(m.directional)}</td></tr>`;
  }).join("");
  const b = sb.in_line_baseline || {};
  const baseline = `<tr><td>Always in line (baseline)</td><td colspan="2">Tier 1 releases ${rateText(b.tier1)} · `
    + `News releases ${rateText(b.news)} · Combined releases ${rateText(b.combined)}</td></tr>`;
  return `<table class="stats-table"><tr><th>Method</th><th>Right calls</th><th>Directional only</th></tr>${rows}${baseline}</table>`
    + '<div class="meta-text-sm">Directional only: releases that came in higher or lower than forecast. '
    + 'Baseline: what always answering "in line" would score on the same releases.</div>'
    + oddsScoreHtml(sb)
    + `<div class="meta-text-sm">${escapeHtml(sb.footnote || "")}</div>`;
}

// ---- filters and disclaimers -------------------------------------------------

export function yearsPresent(rows) {
  return [...new Set(rows.map((r) => Number(r.event_time_utc.slice(0, 4))))].sort((a, b) => a - b);
}

export function emptyRowHtml(columns, message = "No releases match this selection.") {
  return `<tr class="row-off"><td colspan="${columns}">${escapeHtml(message)}</td></tr>`;
}

// Tier 1 table body: tracked events under a "Tracked by Tier 1" caption, the rest under
// "Not tracked by Tier 1"; chronological (newest first) inside each group.
export function tier1BodyHtml(rows) {
  if (rows.length === 0) return emptyRowHtml(5);
  const ordered = orderTier1(rows);
  const tracked = ordered.filter((r) => r.tier1_tracked);
  const rest = ordered.filter((r) => !r.tier1_tracked);
  const caption = (text) => `<tr class="group-row"><th colspan="5">${text}</th></tr>`;
  return (tracked.length ? caption("Tracked by Tier 1") + tracked.map(tier1RowHtml).join("") : "")
    + (rest.length ? caption("Not tracked by Tier 1") + rest.map(tier1RowHtml).join("") : "");
}

// Tier 1 table order: tracked events first (those are the ones with calls), then the greyed rest;
// newest first within each group.
export function orderTier1(rows) {
  return [...rows].sort((a, b) => (Number(b.tier1_tracked) - Number(a.tier1_tracked))
    || b.event_time_utc.localeCompare(a.event_time_utc));
}

// Year/Month filters deliberately stay UTC-based: US releases are 12:30-19:00 UTC, so their SAST
// date equals their UTC date and the filter never disagrees with the date shown in the table.
export function filterRows(rows, { year, month, event } = {}) {
  return rows.filter((r) => {
    const y = Number(r.event_time_utc.slice(0, 4));
    const m = Number(r.event_time_utc.slice(5, 7));
    return (!year || y === Number(year)) && (!month || m === Number(month)) && (!event || r.event_title === event);
  });
}

export function preNewsDisclaimer(rows, subtab, disclaimers) {
  const applies = (subtab === "news" || subtab === "combined") && rows.some((r) => r.pre_news_period);
  return applies ? escapeHtml(disclaimers.pre_news) : "";
}

export function reconstructedDisclaimer(rows, subtab, disclaimers) {
  const applies = (subtab === "tier1" || subtab === "combined") && rows.some(isReconstructed);
  return applies ? escapeHtml(disclaimers.reconstructed) : "";
}

export function disclaimerHtml(rows, subtab, disclaimers) {
  return [preNewsDisclaimer(rows, subtab, disclaimers), reconstructedDisclaimer(rows, subtab, disclaimers)]
    .filter(Boolean).map((t) => `<div>${t}</div>`).join("");
}
