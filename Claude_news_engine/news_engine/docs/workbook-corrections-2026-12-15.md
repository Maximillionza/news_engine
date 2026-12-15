# Workbook corrections - 2026-12-15

For the owner to read before this goes live. File: `docs/News_Engine_Causation_Matrix_v2.xlsx`, changed on branch `news-engine/tier1-odds` only; the live copy is untouched. The engine does not read the workbook, so no call, weight or grade changes. The research task reads its text export, `docs/tier1-methodology.md`, which was regenerated with it.

Every planned correction was applied; none was skipped. Before each edit the cell was checked against the text the correction table quoted. Afterwards every cell of all 20 sheets was compared with the old file: 49 cells have new text, 6 empty cells (column D of the added Kalshi rows) took the tab's normal format, and nothing else changed. Widths, frozen panes and all other formats are the same. The file has no formulas and no merged cells.

"..." in a cell below means the rest of that cell is unchanged.

## Main finding

The workbook said PPI comes out before CPI. It is the other way round. Release dates stored in `event_history` (live `webapp/dashboard.db`, opened read-only):

| Month measured | CPI released | PPI released | PPI after CPI (days) |
|---|---|---|---|
| December 2025 | 2026-01-13 | 2026-01-30 | 17 |
| January | 2026-02-13 | 2026-02-27 | 14 |
| February | 2026-03-11 | 2026-03-18 | 7 |
| March | 2026-04-10 | 2026-04-14 | 4 |
| April | 2026-05-12 | 2026-05-13 | 1 |
| May | 2026-06-10 | 2026-06-11 | 1 |
| June | 2026-07-14 | 2026-07-15 | 1 |
| July | 2026-08-12 | 2026-08-13 | 1 |
| August | 2026-09-11 | 2026-09-10 | -1 |
| September | 2026-10-14 | 2026-10-15 | 1 |
| October | 2026-11-10 | 2026-11-13 | 3 |
| November | 2026-12-10 | 2026-12-15 | 5 |

CPI first in 11 of 12; August 2026 is the exception. `event_history` stores dates, not the month a release covers, so the pairing follows the normal monthly order. The delayed 2026-01-14 PPI (November 2025) is left out. The November PPI date is the schedule; it had not printed when this was written.

## Corrections

| Sheet | Cell | Old text | New text | Proof |
|---|---|---|---|---|
| POC_PPI_Leading_Indicators | A3 | Tier 1 - Verified core | CORRECTED - scheduling fact, not a Tier 1 indicator | `event_history` release dates (table above) |
| POC_PPI_Leading_Indicators | C3 | PPI is released before CPI in the same month's cycle, which is part of why it is watched as an early signal - this is a scheduling fact, not a statistical claim, so it is trivially verifiable | CPI is usually released before PPI for the same reference month, so PPI is not an early signal for that month's CPI. In 2026 CPI came first in 11 of 12 cycles; the exception was August 2026 (PPI Sep 10, CPI Sep 11). | `event_history` release dates (table above) |
| POC_PPI_Leading_Indicators | D3 | PPI typically 2nd/3rd week of month, CPI shortly after | CPI typically first, PPI 1 to 5 days later in normal months (longer after the 2025 shutdown). Check the schedule: PPI leads in August and September 2027. | `event_history` release dates (table above). The 2027 dates come from the BLS schedule read for the diagnosis and were not re-checked |
| POC_PPI_Leading_Indicators | E3 | Certain - confirmed against BLS's own 2026 release schedule already used elsewhere in this workbook (e.g. Dec 2025 CPI Jan 13 2026, PPI Jan 14 2026) | Certain (corrected). The old example disproved the old claim and mixed months: the Jan 14 2026 PPI was for November 2025. December 2025 PPI came out Jan 30 2026. The 2026 dates were checked against the engine's event_history; the 2027 dates come from the BLS schedule and were not re-checked. | `event_history` release dates (table above); bls.gov/bls/2025-lapse-revised-release-dates.htm (diagnosis) |
| POC_PPI_Leading_Indicators | C6 | PPI's release-timing lead over CPI plus a documented (if imperfect) producer-to-consumer price pass-through mechanism | A documented (if imperfect) producer-to-consumer price pass-through. There is no same-month timing lead (see row 3). | `event_history` release dates (table above) |
| POC_PPI_Leading_Indicators | E6 | ... Guessing to Likely - the TIMING lead is Certain (see Tier 1 row above), but the STRENGTH and LAG of the pass-through ... | ... Guessing. There is no timing lead, and the strength and lag of the pass-through ... | `event_history` release dates (table above) |
| POC_PPI_Leading_Indicators | E4 | Certain - real primary-source test (Cleveland Fed) plus an independent quantified historical correlation (Haver Analytics), agreeing on direction. NEGATIVE FINDING WORTH KEEPING: the same paper found no such predictive value for CPI - if this index is ever considered for CPI's Tier 2, this finding argues against it, not for it | Likely. The paper tests PPI for intermediate processed goods, annualized over 1-12 months: about 7% lower error at one month, near the boundary of significance. It does not test final-demand m/m or surprise vs consensus. The 79% Haver figure was not re-verified. | Cleveland Fed EC 2018-05, DOI 10.26509/frbc-ec-201805, as read for the diagnosis; not re-read for this edit |
| POC_PPI_Leading_Indicators | A10 | ... to be settled by next week's actual PPI release. | ... to be settled by next week's actual PPI release. Result: August 2026 PPI printed 0.4% against 0.4% forecast, up from 0.0%. In line with consensus; the muted call was not borne out. | `event_history`, PPI m/m 2026-09-10: forecast 0.4%, previous 0.0%, actual 0.4% |
| POC_Core_PCE | A4 | Tier 1 - Verified core | Structural context, not a conversion rule | Same as E4 |
| POC_Core_PCE | E4 | Certain - multiple independent corroborating sources agree on both the specific weighting figures and the resulting systematic gap (PCE running 0.25-0.5pp below CPI on average) | Certain that the weights differ; the fixed gap is REJECTED as a conversion rule. Headline CPI minus PCE y/y averaged 0.36pp over 2000-Sep 2026 (sd 0.42), but only 27% of months fell in 0.25-0.50. Core PCE ran above core CPI in every month from Dec 2025 to Sep 2026. | Recomputed 2026-12-15 from the FRED index files CPIAUCNS, PCEPI, CPILFENS, PCEPILFE: mean 0.362, sd 0.424, 26.6% of 320 months; core PCE above core CPI in all 10 months |
| POC_Core_PCE | A8 | ... the same-month CPI print itself as a leading input (a real, near-mechanical relationship, not assumed) ... | ... the same-month CPI print as a Tier 2 input only (downgraded in row 3 after the July 2026 test failed) ... | POC_Core_PCE E3; Pending_Predictions_Log G4 |
| POC_Core_PCE | A8 | ... Not yet tested against a real PCE print. ... | ... Tested on July 2026 PCE: the CPI conversion FAILED (Pending_Predictions_Log row 4). ... | POC_Core_PCE E3; Pending_Predictions_Log G4 |
| Project_Roadmap | A17 | (empty) | B12 Tier 1 expansion (live 2026-10-29 SAST) | `docs/roadmap-2026-10-20.md` owner decision 7; `docs/b12-deploy.md` section 1; `data_layer/tier1_events.py` |
| Project_Roadmap | B17 | (empty) | Decision | `docs/roadmap-2026-10-20.md` owner decision 7; `docs/b12-deploy.md` section 1; `data_layer/tier1_events.py` |
| Project_Roadmap | C17 | (empty) | Owner decision 7: Kalshi is accepted as Tier 1, labelled market-implied, never Certain. It produces the call for PPI m/m, Non-Farm Employment Change, Federal Funds Rate, Advance GDP q/q, ISM Manufacturing PMI and Retail Sales m/m. Core PCE m/m, CPI y/y and Core CPI y/y use the Cleveland Fed nowcast formula. Each tab's original method is kept as context. | `docs/roadmap-2026-10-20.md` owner decision 7; `docs/b12-deploy.md` section 1; `data_layer/tier1_events.py` |
| Pending_Predictions_Log | F2 | TBD - fill in from BLS's actual release when it publishes | CPI m/m 0.4, core m/m 0.3, y/y 3.4, core y/y 2.4 | `event_history`, CPI family 2026-09-11 |
| Pending_Predictions_Log | G2 | TBD | At one decimal: 3 of 4 match; core m/m missed (0.20 vs 0.3) | C2 of the same row against `event_history` 2026-09-11 |
| Pending_Predictions_Log | F3 | TBD - fill in from BLS's actual release when it publishes | PPI m/m 0.4, core 0.2 | `event_history`, PPI m/m and Core PPI m/m 2026-09-10 |
| Pending_Predictions_Log | G3 | TBD - also note whether the PPI-side (now two agreeing Tier 1 inputs) or the CPI-side nowcast proved more predictive for PPI specifically | Muted call not borne out; the CPI nowcast's reacceleration signal was closer | C3 of the same row against `event_history` 2026-09-10 |
| POC_NFP_Leading_Indicators | E2 | ... not the academic paper itself) | ... not the academic paper itself). Scope: tested on the unemployment rate, not on payrolls | F2 of the same row: the paper forecasts the unemployment rate |

## Added rows: the six Kalshi titles

"Kalshi" appeared nowhere in the workbook, although it has produced the live call for these six titles since 2026-10-29. One row was added to each tab, in the blank row above the closing note, so no existing row moved: POC_PPI_Leading_Indicators A9, POC_NFP_Leading_Indicators A9, POC_FOMC_Rate_Decision A7, POC_GDP_Nowcast A8, POC_ISM_Manufacturing_PMI A7, POC_Retail_Sales A8.

Three cells are the same on every tab (old text: empty). Column A: "Market-implied - live producer (owner decision 7)". Column E: "Likely". Column F: "Kalshi public market data; docs/roadmap-2026-10-20.md owner decision 7; docs/b12-deploy.md; webapp/tier1_market.py".

| Sheet | Cell | Old text | New text | Proof |
|---|---|---|---|---|
| POC_PPI_Leading_Indicators | B9 | (empty) | Kalshi KXUSPPI ladder (PPI m/m) | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_PPI_Leading_Indicators | C9 | (empty) | The live call is this ladder's implied median compared with the forecast (docs/tier1-methodology.md). A traded market price, not a verified leading indicator. It replaced rows 2 and 4 as the producer; they stay as context. | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_NFP_Leading_Indicators | B9 | (empty) | Kalshi KXPAYROLLS ladder (Non-Farm Employment Change) | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_NFP_Leading_Indicators | C9 | (empty) | The live call is this ladder's implied median compared with the forecast (docs/tier1-methodology.md). A traded market price, not a verified leading indicator. It replaced row 2 (initial claims) as the producer; that row stays as context. | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_FOMC_Rate_Decision | B7 | (empty) | Kalshi KXFED ladder (Federal Funds Rate only) | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_FOMC_Rate_Decision | C7 | (empty) | The live call is this ladder's implied median compared with the forecast (docs/tier1-methodology.md). A traded market price, not a verified leading indicator. It replaced row 2 (CME FedWatch) as the producer for Federal Funds Rate; row 2 still serves FOMC Statement and Minutes. | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_GDP_Nowcast | B8 | (empty) | Kalshi KXGDP ladder (Advance GDP q/q only) | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_GDP_Nowcast | C8 | (empty) | The live call is this ladder's implied median compared with the forecast (docs/tier1-methodology.md). A traded market price, not a verified leading indicator. It replaced row 2 (GDPNow) as the producer for Advance GDP q/q; row 2 still serves the other GDP titles. | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_ISM_Manufacturing_PMI | B7 | (empty) | Kalshi KXISMPMI ladder (ISM Manufacturing PMI) | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_ISM_Manufacturing_PMI | C7 | (empty) | The live call is this ladder's implied median compared with the forecast (docs/tier1-methodology.md). A traded market price, not a verified leading indicator. It replaced row 3 (regional Fed average, Likely) as the producer; that row stays as context. | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_Retail_Sales | B8 | (empty) | Kalshi KXUSRETAIL ladder (Retail Sales m/m, headline only) | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |
| POC_Retail_Sales | C8 | (empty) | The live call is this ladder's implied median compared with the forecast (docs/tier1-methodology.md). A traded market price, not a verified leading indicator. It replaced row 4 (card trackers) as the producer for the headline; row 4 still serves Core Retail Sales m/m. The costliest swap: row 4 is rated Certain and above consensus, and no conclusive head-to-head test exists. | `data_layer/tier1_events.py`; `webapp/tier1_market.py` `MARKET_SERIES`; `docs/b12-deploy.md` section 1 |

## Where the wording differs from the approved table

- PPI E3 has one added sentence saying which dates were checked. The claim that PPI leads in August and September 2027 comes from the BLS schedule read for the diagnosis; `event_history` has no 2027 dates, so it was not re-checked.
- Retail Sales C8 says "no conclusive head-to-head test exists", not "no head-to-head test exists". One print can be compared (September 16 2026: Kalshi right, card trackers wrong), which proves nothing.
- Columns B, C and F of the Kalshi rows were written from the table's "live series" and "method it replaced" columns.

## Not re-checked

The Cleveland Fed paper's scope (PPI E4) and the BLS shutdown notice (PPI E3) are quoted from the diagnosis. The CPI and PCE averages (Core PCE E4) were recomputed and match.

## Left alone, for the owner

- PPI B4/C4/A4/A10 and Pending_Predictions_Log C3 still call ISM Prices Paid a verified Tier 1 input and quote the 79% figure without the new limits in E4. The old E4 also noted that the paper found no predictive value for CPI; that finding stays in C4.
- PPI m/m 2026-07-15 and CPI m/m 2026-07-14 have different forecasts in the workbook and in `event_history` (0.0% against -0.3%, and -0.1% against -0.2%). Not resolved; neither was changed.
