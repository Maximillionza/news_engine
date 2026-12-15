// webapp/static/js/dashboard/card.js
//
// lit-html templates for one Dashboard card. Thin — reads already-decided
// values from the view model (card-view-model.js); minimal branching of
// its own. Each sub-signal is its own named template function, matching
// the original renderCard()'s nested-closure boundaries.
//
// Note on raw-HTML interpolation: format.js's SVG builders and
// buildDiffStripHtml still return pre-built HTML strings rather than
// lit-html templates (Task 3 extracted them verbatim to avoid also
// rewriting their internals here — see the design doc's YAGNI framing).
// The design brief for this task suggested interpolating those strings
// via `html([someString])`, treating a plain array as a stand-in for a
// tagged-template strings array. That does not work: lit-html's internal
// `P()` validation requires the strings array to carry a `.raw` property
// (only real tagged-template call sites produce one), so `html([str])`
// throws "invalid template strings array" the moment it's actually
// rendered — confirmed with a throwaway script against the vendored
// lit-html before writing this file. This uses lit-html's actual,
// documented mechanism for the same job instead: the `unsafeHTML`
// directive, vendored into webapp/static/vendor/directives/unsafe-html.js
// the same way Task 1 vendored repeat.js.
import { html } from "../../vendor/lit-html.js";
import { unsafeHTML } from "../../vendor/directives/unsafe-html.js";
import { gaugeSvg, bullBearScaleSvg, buildDiffStripHtml, dayStripHtml, formatEventDateTime } from "../format.js";

// Note on escapeHtml: format.js's `escapeHtml` is NOT used in this file.
// A value interpolated through lit-html's normal `${}` binding (child text
// or an attribute) is set via a direct DOM property/attribute assignment
// (e.g. a text node's `.data`, `element.setAttribute(...)`) — never parsed
// as HTML — so lit-html already prevents injection there with no entity-
// encoding needed. Calling `escapeHtml()` first and THEN binding through
// `${}` double-escapes: the entities `escapeHtml()` produces (e.g. `&#39;`
// for `'`) are never decoded back, because nothing downstream parses them
// as HTML, so they show up as literal `&#39;` on screen instead of `'`.
// Confirmed empirically: `"Fed's Beige Book"` rendered as literal
// `Fed&#39;s Beige Book` before this fix. `escapeHtml()` remains necessary
// only where a raw string is concatenated into a pre-built HTML string
// that then goes through `unsafeHTML()` (which does NOT auto-escape) —
// format.js's own SVG/HTML builders used via `unsafeHTML()` below don't
// take arbitrary external text as input, so no such case exists in this
// file today.

export function articlePredictionTemplate(vm) {
  if (!vm) return html``;
  const diffHtml = vm.hasDiff
    ? buildDiffStripHtml(vm.prevDirection, vm.prevProbability, vm.currDirection, vm.currProbability)
    : "";
  return html`<div class="article-prediction ${vm.dirClass}">
    📰 Article-based read: <b>${vm.label} ${vm.pct}%</b>
    <span class="meta-text">(backed by ${vm.articleCount} article${vm.articleCount === 1 ? "" : "s"})</span>
    <div class="bull-bear-scale">${unsafeHTML(bullBearScaleSvg(vm.probability))}</div>
    ${unsafeHTML(diffHtml)}
  </div>`;
}

export function articlePredictionConflictTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="article-prediction-conflict">
    ⚠ Conflicting signals across co-released events
    <span class="meta-text">(${vm.titles.join(", ")})</span>
  </div>`;
}

export function tier1PredictionTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="tier1-prediction ${vm.dirClass}">
    🧮 Tier 1${vm.tierLabel ? html` [${vm.tierLabel}]` : ""} (${vm.symbolForCard}): <b>${vm.directionLabel}</b>
    <span class="meta-text">— ${vm.confidence}, ${vm.source}</span>
    <div class="meta-text-sm" style="color:#999">${vm.value}</div>
    ${vm.lateCheckChangedLabel ? html`<div class="tier1-late-check meta-text-sm">late check: changed, now ${vm.lateCheckChangedLabel}</div>` : ""}
  </div>`;
}

// Display only: the market's odds around the forecast, beside the Tier 1 call and never in place of it.
export function tier1OddsTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="tier1-odds">
    ${vm.noCall ? html`<div>🧮 Tier 1: <b>NO CALL</b></div>` : ""}
    <div>🎲 ${vm.heading}: <b>${vm.split}</b></div>
    ${vm.leanLabel ? html`<div>${vm.leanLabel}</div>` : ""}
    <div class="meta-text-sm">${vm.source}${vm.note ? html`. ${vm.note}` : ""}</div>
  </div>`;
}

export function otherEventTier1OddsMarkerTemplate(vm) {
  if (!vm) return html``;
  return html`<span class="other-event-tier1-odds">🎲 ${vm.heading}: ${vm.split}</span>`;
}

export function tier1SentimentConflictTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="tier1-sentiment-conflict">
    ⚠ Tier 1${vm.tierLabel ? html` (${vm.tierLabel})` : ""} vs. sentiment disagree: <b>${vm.tier1DirectionLabel}</b> vs <b>${vm.sentimentDirectionLabel}</b>
  </div>`;
}

export function tier1ConfidenceDowngradeTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="tier1-confidence-downgrade">
    ⚠ Confidence downgraded to <b>${vm.displayedConfidence}</b>
    (was ${vm.originalConfidence}) — ${vm.reason}
  </div>`;
}

export function relevanceMagnitudeNoteTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="relevance-magnitude-note">
    ⚠ ${vm.label}
  </div>`;
}

// One label above every direction on the card (essence, article, Tier 1, trend), which all stay as computed.
export function directionNoteTemplate(symbol, note) {
  if (!note) return html``;
  return html`<div class="direction-note">
    ⚠ ${symbol}: ${note}
    <div class="meta-text-sm">On past growth releases this symbol did not follow the engine's direction reliably. The calls below are shown as computed.</div>
  </div>`;
}

export function printPredictionTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="print-prediction">
    📊 Print call: likely <b>${vm.label}</b> <span class="confidence-${vm.confPct >= 66 ? "high" : vm.confPct >= 33 ? "medium" : "low"}">(${vm.confPct}% confidence)</span>
  </div>`;
}

export function kalshiReadTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="kalshi-read">
    💰 Kalshi market: ${vm.lead} <b>${vm.label}</b> <span class="meta-text">(${vm.detail}, ${vm.openInterest} open interest)</span>
  </div>`;
}

export function trendSignalTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="trend-signal">
    📈 Trend streak: <b>${vm.direction}</b> <span class="meta-text">(strength ${vm.strength})</span>${vm.leanLabel ? html` — lean: <b>${vm.leanLabel}</b>` : html``}
  </div>`;
}

export function breakdownPanelTemplate(vm) {
  if (!vm || vm.isEmpty) return html`<div class="meta-text">No structured signals fired for this event yet.</div>`;
  return html`${vm.rows.map((r) => html`<div>${r.icon} ${r.text}</div>`)}`;
}

export function otherEventTier1MarkerTemplate(vm) {
  if (!vm) return html``;
  return html`<span class="other-event-tier1 ${vm.dirClass}">🧮 Tier 1 (${vm.symbolForCard}): <b>${vm.label}</b></span>`;
}

export function otherEventTier1ConflictMarkerTemplate(hasConflict) {
  if (!hasConflict) return html``;
  return html`<span class="other-event-tier1-conflict">⚠ Tier 1 vs. sentiment disagree</span>`;
}

export function otherEventTier1DowngradeMarkerTemplate(hasDowngrade, displayedConfidence) {
  if (!hasDowngrade) return html``;
  return html`<span class="other-event-tier1-downgrade">⚠ Confidence downgraded to <b>${displayedConfidence}</b></span>`;
}

export function otherEventRelevanceMagnitudeMarkerTemplate(label) {
  if (!label) return html``;
  return html`<span class="other-event-relevance-magnitude">⚠ ${label}</span>`;
}

export function otherEventDirectionNoteMarkerTemplate(note) {
  if (!note) return html``;
  return html`<span class="other-event-direction-note">⚠ ${note}</span>`;
}

export function essenceArticleTemplate(vm) {
  const essenceHtml = vm.essence.pending
    ? html`<span class="other-event-pending">Essence: Pending</span>`
    : html`<span class="other-event-call ${vm.essence.dirClass}">Essence: ${vm.essence.label} ${vm.essence.pct}%</span>`;
  const articleHtml = vm.article
    ? html` <span class="other-event-article ${vm.article.dirClass}">Article: ${vm.article.label} ${vm.article.pct}%</span>`
    : html``;
  return html`${essenceHtml}${articleHtml}`;
}

function otherEventRowTemplate(row) {
  return html`<div class="other-event-row">
    <span class="other-event-title">${row.title}${row.whenLabel ? html` <span class="meta-text-sm">(${formatEventDateTime(row.whenLabel)})</span>` : html``}</span>
    ${essenceArticleTemplate(row.essenceArticle)}
    ${otherEventDirectionNoteMarkerTemplate(row.directionNote)}
    ${otherEventTier1MarkerTemplate(row.tier1Marker)}
    ${otherEventTier1OddsMarkerTemplate(row.tier1Odds)}
    ${otherEventTier1ConflictMarkerTemplate(row.hasConflict)}
    ${otherEventTier1DowngradeMarkerTemplate(row.hasDowngrade, row.downgradeDisplayedConfidence)}
    ${otherEventRelevanceMagnitudeMarkerTemplate(row.relevanceMagnitudeNoteLabel)}
  </div>`;
}

export function otherEventsTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="other-events">
    <div class="other-events-heading">${vm.count} more event${vm.count === 1 ? "" : "s"} at this time</div>
    ${vm.rows.map(otherEventRowTemplate)}
  </div>`;
}

export function otherTrackedEventsTemplate(vm) {
  if (!vm) return html``;
  return html`<div class="other-events">
    <div class="other-events-heading">Other tracked events</div>
    ${vm.rows.map(otherEventRowTemplate)}
  </div>`;
}

// cardTemplate: the top-level card. `flipHandlers` is an object of event
// handler functions supplied by card-flip.js (Task 5) — kept as a
// parameter rather than imported directly so card.js has zero dependency
// on cardState/interaction wiring, staying a pure function of (viewModel,
// handlers) -> TemplateResult.
export function cardTemplate(vm, flipHandlers) {
  // fx_cross (no USD exposure to any tracked event) and no_events (a
  // newly-added symbol with no events yet) mirror the original, untouched
  // renderCard()'s early returns in webapp/static/app.js: header + one
  // fixed line, no flip trigger wired up (the original never reaches the
  // code that attaches that listener for these two cases).
  if (vm.kind === "fx_cross") {
    return html`<div class="card">
      <div class="card-header">
        <h3 class="symbol-flip-trigger" data-symbol="${vm.symbol}">${vm.symbol}</h3>
        <button class="remove-btn" @click=${() => flipHandlers.onRemoveClick(vm.symbol)}>Remove</button>
      </div>
      <div class="not-applicable">No USD exposure for tracked events</div>
    </div>`;
  }
  if (vm.kind === "no_events") {
    return html`<div class="card">
      <div class="card-header">
        <h3 class="symbol-flip-trigger" data-symbol="${vm.symbol}">${vm.symbol}</h3>
        <button class="remove-btn" @click=${() => flipHandlers.onRemoveClick(vm.symbol)}>Remove</button>
      </div>
      <div class="pending">Awaiting next tracked event</div>
    </div>`;
  }

  if (vm.isPending) {
    // Regression fix (fix round 1): the original renderCard() calls
    // finalizeCardFlip() UNCONDITIONALLY at the end of both its pending
    // AND resolved branches — a pending card (e.g. an FOMC-style event
    // whose essence-only score can never resolve) is still flippable to
    // show its article-based "why this changed" progression, which can
    // change over time even while essence stays pending. This branch
    // previously omitted the flip structure entirely, making pending
    // cards unflippable — a real behavior regression from the original,
    // not a deliberate simplification. Mirrors the resolved branch's
    // flip structure below (card-has-flip/flipped classes, .card-flip-inner
    // wrapping front/back, same back face shape) but with no History/
    // "Why this call" toggles, since the original's pending branch never
    // computed historyToggleId/breakdownToggleId (those variables didn't
    // exist until the resolved branch's own code, below the `next.direction
    // === "pending"` early return) — nothing to add here that the original
    // didn't have.
    return html`<div class="card card-has-flip ${vm.uiState.flipped ? "flipped" : ""}">
      <div class="card-flip-inner">
        <div class="card-flip-front">
          <div class="card-header">
            <h3 class="symbol-flip-trigger" data-symbol="${vm.symbol}" title="Click for why this call changed" role="button" tabindex="0" @click=${() => flipHandlers.onFlipClick(vm.symbol, undefined, vm.eventTitle)} @keydown=${(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); flipHandlers.onFlipClick(vm.symbol, undefined, vm.eventTitle); } }}>${vm.symbol}</h3>
            <button class="remove-btn" @click=${() => flipHandlers.onRemoveClick(vm.symbol)}>Remove</button>
          </div>
          <div class="pending">${vm.pendingHeading}<br>
            <span class="meta-text">${formatEventDateTime(vm.eventTimeUtc)}</span></div>
          ${directionNoteTemplate(vm.symbol, vm.directionNote)}
          ${articlePredictionTemplate(vm.articlePrediction)}${articlePredictionConflictTemplate(vm.articlePredictionConflict)}
          ${tier1PredictionTemplate(vm.tier1Prediction)}${tier1OddsTemplate(vm.tier1Odds)}${tier1SentimentConflictTemplate(vm.tier1SentimentConflict)}${tier1ConfidenceDowngradeTemplate(vm.tier1ConfidenceDowngrade)}${relevanceMagnitudeNoteTemplate(vm.relevanceMagnitudeNote)}
          ${printPredictionTemplate(vm.printPrediction)}${kalshiReadTemplate(vm.kalshiRead)}${trendSignalTemplate(vm.trendSignal)}
          ${otherEventsTemplate(vm.otherEvents)}${otherTrackedEventsTemplate(vm.otherTrackedEvents)}
        </div>
        <div class="card-flip-back">
          <div class="card-header">
            <h3>${vm.symbol} — why this changed</h3>
            <button class="flip-back-btn" @click=${() => flipHandlers.onFlipClick(vm.symbol, false)}>✕ Back</button>
          </div>
          <div class="article-progression">${unsafeHTML(flipHandlers.articleProgressionContent(vm.uiState))}</div>
        </div>
      </div>
    </div>`;
  }

  return html`<div class="card card-has-flip ${vm.uiState.flipped ? "flipped" : ""}">
    <div class="card-flip-inner">
      <div class="card-flip-front">
        <div class="card-header">
          <h3 class="symbol-flip-trigger" data-symbol="${vm.symbol}" title="Click for why this call changed" role="button" tabindex="0" @click=${() => flipHandlers.onFlipClick(vm.symbol, undefined, vm.eventTitle)} @keydown=${(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); flipHandlers.onFlipClick(vm.symbol, undefined, vm.eventTitle); } }}>${vm.symbol}</h3>
          <button class="remove-btn" @click=${() => flipHandlers.onRemoveClick(vm.symbol)}>Remove</button>
        </div>
        ${directionNoteTemplate(vm.symbol, vm.directionNote)}
        ${vm.justReleased ? html`<div class="just-released ${vm.dirClass}">🎯 Just released — ${vm.directionLabel} ${vm.pct}%</div>` : html``}
        ${vm.hasPreviousChange ? unsafeHTML(buildDiffStripHtml(vm.prevDirection, vm.prevProbability, vm.direction, vm.probability)) : html``}
        <div class="gauge-row">${unsafeHTML(gaugeSvg(vm.pct, vm.direction))}
          <div><div class="gauge-label ${vm.dirClass}">Essence: ${vm.directionLabel} ${vm.pct}%</div>
          <div class="meta-text">${vm.eventTitle}</div>
          ${articlePredictionTemplate(vm.articlePrediction)}${articlePredictionConflictTemplate(vm.articlePredictionConflict)}
          ${tier1PredictionTemplate(vm.tier1Prediction)}${tier1OddsTemplate(vm.tier1Odds)}${tier1SentimentConflictTemplate(vm.tier1SentimentConflict)}${tier1ConfidenceDowngradeTemplate(vm.tier1ConfidenceDowngrade)}${relevanceMagnitudeNoteTemplate(vm.relevanceMagnitudeNote)}
          ${printPredictionTemplate(vm.printPrediction)}${kalshiReadTemplate(vm.kalshiRead)}</div></div>
        <div class="bull-bear-scale">${unsafeHTML(bullBearScaleSvg(vm.probability))}</div>
        ${otherEventsTemplate(vm.otherEvents)}${otherTrackedEventsTemplate(vm.otherTrackedEvents)}
        ${unsafeHTML(dayStripHtml(vm.eventTimeUtc))}
        <div class="history-toggle">
          <button class="history-toggle-btn" aria-expanded="${vm.uiState.historyPanelOpen ? "true" : "false"}" aria-controls="history-panel-${vm.symbol}" @click=${() => flipHandlers.onHistoryToggle(vm.symbol, vm.eventTitle)}>History ▾</button>
          <div id="history-panel-${vm.symbol}" class="history-panel" style="display:${vm.uiState.historyPanelOpen ? "" : "none"}">${flipHandlers.historyPanelContent(vm.uiState)}</div>
        </div>
        <div class="history-toggle">
          <button class="breakdown-toggle-btn" aria-expanded="${vm.uiState.breakdownPanelOpen ? "true" : "false"}" aria-controls="breakdown-panel-${vm.symbol}" @click=${() => flipHandlers.onBreakdownToggle(vm.symbol)}>Why this call ▾</button>
          <div id="breakdown-panel-${vm.symbol}" class="history-panel" style="display:${vm.uiState.breakdownPanelOpen ? "" : "none"}">${breakdownPanelTemplate(vm.breakdownPanel)}</div>
        </div>
      </div>
      <div class="card-flip-back">
        <div class="card-header">
          <h3>${vm.symbol} — why this changed</h3>
          <button class="flip-back-btn" @click=${() => flipHandlers.onFlipClick(vm.symbol, false)}>✕ Back</button>
        </div>
        <div class="article-progression">${unsafeHTML(flipHandlers.articleProgressionContent(vm.uiState))}</div>
      </div>
    </div>
  </div>`;
}
