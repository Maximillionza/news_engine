# Tier 1 research and live-nowcast health: deploy note (built 2026-12-15, branch `news-engine/ppi-day`)

Two health-panel changes (`ops/health.py`) and one new research CLI command (`scripts/tier1_research.py done`).
Nothing here changes a call, a snapshot or a score.

## What changes

- **nowcast_live** ("Tier 1 live nowcast (formula)") is graded as event-driven. `expected_every_seconds` is 604800
  (weekly, was a cosmetic 86400). Amber from T-24h when a CPI-family / Core PCE release in `event_history` has no
  `kind='live'` snapshot yet ("due within 24h without a live snapshot: ..."); red on a missed release, as before.
  When ok, the detail names the next formula release ("event-driven: next formula release Core PCE Price Index m/m
  2026-12-23 15:30 SAST (unconfirmed date)"), taken from `event_history`, falling back to unconfirmed
  `macro_calendar` rows. Age alone never grades it: the capture tasks' own heartbeats (`tier1_capture_daily`,
  `tier1_capture_weekly`) do that.
- **tier1_research** goes amber with "last run planned at <SAST> but never finished" when the `tier1_research`
  (plan) heartbeat is more than 2 h newer than the `tier1_research_done` heartbeat and itself more than 2 h old.
  A missing `tier1_research_done` heartbeat is treated as unknown, never as a failure, so deploy day (plan has
  stamped for weeks, `done` never) and the time before the SKILL.md step below is added stay green.
- **`python scripts/tier1_research.py done`** stamps `tier1_research_done` in the ops DB (job added to
  `ops/state.py` `JOB_NAMES`). It opens only the ops DB. Exit 0 and "done recorded", or exit 1 with an ERROR line
  on stderr when the stamp cannot be written.

## Deploy order

1. Merge into the live worktree and restart the webapp outside a release window (not before the 2026-12-15 PPI
   print; after 15:45 SAST).
2. Add the allow rule (below) BEFORE the SKILL.md edit. Without it the unattended run stops on a permission prompt
   at its last step, which is exactly the failure this change detects.
3. Edit the SKILL.md (below).

## Allow rule

Back up `C:\Users\Masoodt\Documents\Claude\Projects\Claude_news_engine\news_engine\.claude\settings.local.json`,
then add this to `permissions.allow`, next to the existing tier1_research.py alert rule:

```
Bash(python C:/Users/Masoodt/Documents/Claude/Projects/.worktrees/news-engine-live/Claude_news_engine/news_engine/scripts/tier1_research.py done:*)
```

## SKILL.md lines for the controller

File: `C:/Users/Masoodt/.claude/scheduled-tasks/tier1-cpi-ppi-autoresearch/SKILL.md` (outside the repo). Back it
up as `SKILL.md.bak_<date>` first.

(a) Add this as the final step, after the report step (STEP 5):

```
STEP 6 — Finish (always the last command of every run that got past STEP 1, including a run with nothing to do): run python C:/Users/Masoodt/Documents/Claude/Projects/.worktrees/news-engine-live/Claude_news_engine/news_engine/scripts/tier1_research.py done. It records that this run finished; the health panel turns amber when a run plans but never reaches it. Do not run it after a RUN BLOCKED stop. If it exits non-zero, say so in the report; never retry it another way.
```

(b) In STEP 1, change `If the list is empty or everything is covered, say so and stop.` to
`If the list is empty or everything is covered, say so, run STEP 6, and stop.` Without this a quiet day plans
and stops without `done`, and the panel shows a false "never finished" amber 2 h later.

(c) Replace BOTH occurrences of `(plan, record-call, record-late-check, alert)` with
`(plan, record-call, record-late-check, alert, done)` and `the four full-path tier1_research.py subcommands` with
`the five full-path tier1_research.py subcommands`. If the 2026-12-15 WEB SEARCH RULES block is added in the same
edit, its "Run the four tier1_research.py commands" becomes "Run the five tier1_research.py commands".

## Rollback

Revert the merge and restart the webapp; remove the allow rule; restore `SKILL.md.bak_<date>`. A leftover
`tier1_research_done` row in `ops_state.db` `job_runs` is harmless to the old code (it never reads it).
