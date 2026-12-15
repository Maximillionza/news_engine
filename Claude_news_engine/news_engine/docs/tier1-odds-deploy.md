# Tier 1 odds deploy runbook - Kalshi odds, half-step correction, softer back-off, US30 label, workbook

Branch `news-engine/tier1-odds`, built from `c7c77e8`. Nothing in it has touched the live worktree, a live database or a Windows task. Times are SAST (UTC+2), stored UTC. `<date>` is the deploy date, `YYYY-MM-DD`. Every command runs from the live app dir:

```
cd C:/Users/Masoodt/Documents/Claude/Projects/.worktrees/news-engine-live/Claude_news_engine/news_engine
```

## 0. Before you start

The owner reads `docs/workbook-corrections-2026-12-15.md` first: merging puts those workbook edits live.

## 1. When, and what changes

Stay clear of the hour before and after a High-impact release. PPI is 2026-12-15 15:30 and Retail Sales is 2026-12-16 15:30, so deploy after 16:30 on either day, once that day's actual has landed.

- Kalshi median: each strike is read half a published step from where it was, which is where the contract really pays. A release that already has an uncorrected Kalshi row keeps the old reading until it prints.
- Odds beside the Tier 1 calls: hotter / in line / cooler, display only, with their own score line in Stats. No direction, grade or weight uses them.
- Accumulator: after 20 runs in 24 h the gap between runs is at least 1 hour, was 3. About 20% more runs a day.
- "Direction unproven" label beside US30 on nine growth releases. The direction itself is unchanged.
- Alpha Vantage news source off (`ALPHA_VANTAGE_ENABLED = False`): the news endpoint needs a paid plan. Scoring input is unchanged.
- Accumulator: a cycle refused by the shared 600 s calendar cooldown retries 5 s after it ends, was a flat 15 minutes.
- One shared copy of the calendar download (`data_layer/.last_ff_calendar.json`, git-ignored, created by the first download): a process that cannot download works from the other's copy if it is at most 30 minutes old. FF is still asked at most once per 600 s. The dashboard also wakes one minute into every final hour. Nothing to set up; on a rollback the old code ignores the file.
- Workbook corrections, the methodology export and docs.

Schema: five nullable columns on `tier1_predictions` in `scoring/backtest_log.db` (`p_higher`, `p_in_line`, `p_lower`, `p_source`, `p_status`). They are added by themselves the first time new code opens the database. Adding them twice does nothing, and stored rows are not touched. Nothing to backfill.

No Windows task needs registering again. The two Tier 1 tasks run the code in this folder, so they use the new version from their next run.

## 2. Stop the single engine copy

PowerShell only. Restart-loop windows first, then Python, otherwise the loop restarts them within 5 seconds:

```
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" | Where-Object { $_.CommandLine -match '_restart_loop\.bat' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'webapp\\app\.py|webapp\.app|run_accumulator\.py|run_all\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

Verify: both queries without the `Stop-Process` list nothing, and `netstat -ano | findstr :5001` is empty.

## 3. Backup

Before the merge, because any new code that opens the scoring database adds the columns. The outcome task runs every 15 minutes whether or not the engine is stopped. SQLite backup API, one copy per database:

```
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" webapp/dashboard.db webapp/dashboard.db.pre_odds_<date>
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" scoring/backtest_log.db scoring/backtest_log.db.pre_odds_<date>
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" alerting/shock_alerts.db alerting/shock_alerts.db.pre_odds_<date>
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" ops/ops_state.db ops/ops_state.db.pre_odds_<date>
```

## 4. Merge

On the live branch `news-engine/batch-predictions-queries`, no push. Note the merge commit sha for the rollback:

```
git merge --no-ff news-engine/tier1-odds
```

## 5. Restart

PowerShell or cmd (in Git Bash prefix it with `MSYS_NO_PATHCONV=1`):

```
schtasks /run /tn NewsEngine_AutoStart
```

Then hard-refresh the dashboard (Ctrl+F5), so the browser takes the new script files.

## 6. Checks

- `GET http://localhost:5001/api/health` answers and nothing new is red.
- Exactly one engine copy is running: the step 2 queries list one loop and its Python for each of the dashboard and the accumulator.
- Accumulator window: the first cycle finishes without a traceback. Within the 600 s cooldown it logs `using shared calendar from Ns ago` (the dashboard: `using the shared copy from HH:MM:SS UTC`). The first start after this deploy has no copy yet, so it may log "cycle skipped" instead; the next cycle then starts after 30 s or about 5 s after the 600 s end, not 15 minutes later. No `alpha_vantage_news` line appears.
- Schema, read-only. Expect the five `p_` columns:

```
python -c "import sqlite3; c=sqlite3.connect('file:scoring/backtest_log.db?mode=ro',uri=True); print([r[1] for r in c.execute('PRAGMA table_info(tier1_predictions)') if r[1].startswith('p_')])"
```

- `python scripts/capture_tier1.py --dry-run --window-hours 192` writes no rows and exits 0. `ODDS ... (would write)` lines show what the next run would store. A title with no readable forecast or no Kalshi ladder gives no odds line; that is normal. A dry run always shows the corrected median, also for a release that keeps its old reading.
- Odds reach the cards after the next Tier 1 task run, daily at 07:00 for releases within 48 hours. Read with `mode=ro`: `SELECT event_title, p_higher, p_in_line, p_lower, p_status, logged_at_utc FROM tier1_predictions WHERE source = 'Kalshi odds (display only)' ORDER BY id DESC LIMIT 10`.
- Stats shows the odds line as "too few" until 20 prints are graded. Expected for months.
- The US30 card for a growth release (for example Retail Sales) says "direction unproven"; the XAUUSD card for the same release does not.
- `python scripts/export_tier1_methodology.py --check` exits 0.

## 7. Rollback

Stop as in step 2, `git revert -m 1 <merge sha>` on the live branch, restart as in step 5. The revert also brings the old workbook back.

Leave the databases alone. The five columns are additive and nullable: the old reading and insert code was run against a migrated copy of the live database on 2026-12-15 and worked. Two effects of leftover odds rows under the old code:

- Dashboard, History and Stats do not see them, because they ask for a tracked symbol and odds rows use `*`.
- The health page does not tell odds from calls. A release that has only odds would look as if it had a call, and odds rows would count as research activity, until those rows age out of its window. Check Tier 1 calls by eye for a week after a rollback. Deleting the odds rows is possible but needs the owner's yes.

After a rollback the next capture may also store a new Kalshi row with the old, uncorrected median for a release that had a corrected one. The newest row is the one shown.

Restore a `.pre_odds_<date>` copy only if that database itself is damaged, with the engine stopped; it discards everything written since the backup.
