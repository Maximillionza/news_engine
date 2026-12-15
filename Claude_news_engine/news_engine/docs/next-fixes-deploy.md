# Next-fixes deploy runbook - Alpha Vantage cache, Kalshi odds, shock summary line

Branch `news-engine/next-fixes`, built from `fec62e4`. Nothing in it has touched the live worktree, a live database or a Windows task. Times are SAST (UTC+2), stored UTC. `<date>` is the deploy date, `YYYY-MM-DD`. Every command runs from the live app dir:

```
cd C:/Users/Masoodt/Documents/Claude/Projects/.worktrees/news-engine-live/Claude_news_engine/news_engine
```

## 1. When, and what changes

Deploy after the PPI release window: PPI is 2026-12-15 15:30 SAST (13:30 UTC), so not before 16:30 SAST, and only once its actual has landed. On any other day, stay clear of the hour before and after a High-impact release.

- Alpha Vantage: a refused or failed call serves the last good response while it is under 1 h old, instead of dropping it.
- Kalshi: a read is also stored when the forecast changes or any of the three odds moves 5 points or more, so `kalshi_reads` grows faster than before.
- Shock grading summary: cells and alerts, plus the total since 2026-10-22. Display only.

No schema change, nothing to backfill. The restart resets the in-memory Alpha Vantage counter, so calls before and after it on the same UTC day can together pass the 25-a-day quota; the engine then prints the quota notice and continues on RSS. Deploying after 02:00 SAST the next day avoids that.

## 2. Stop the single engine copy

PowerShell only. Restart-loop windows first, then Python, otherwise the loop restarts them within 5 seconds:

```
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" | Where-Object { $_.CommandLine -match '_restart_loop\.bat' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'webapp\\app\.py|webapp\.app|run_accumulator\.py|run_all\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

Verify: both queries without the `Stop-Process` list nothing, and `netstat -ano | findstr :5001` is empty.

## 3. Backup

SQLite backup API, one copy per database:

```
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" webapp/dashboard.db webapp/dashboard.db.pre_next_<date>
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" scoring/backtest_log.db scoring/backtest_log.db.pre_next_<date>
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" alerting/shock_alerts.db alerting/shock_alerts.db.pre_next_<date>
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" ops/ops_state.db ops/ops_state.db.pre_next_<date>
```

## 4. Merge

On the live branch `news-engine/batch-predictions-queries`, no push. Note the merge commit sha for the rollback:

```
git merge --no-ff news-engine/next-fixes
```

## 5. Restart

PowerShell or cmd (in Git Bash prefix it with `MSYS_NO_PATHCONV=1`):

```
schtasks /run /tn NewsEngine_AutoStart
```

## 6. Checks

- `GET http://localhost:5001/api/health` answers and nothing new is red.
- Exactly one engine copy is running (the step 2 queries list one loop and its Python processes).
- Accumulator log: the first cycle finishes without a traceback. A `[news_feed] WARNING: alpha_vantage_news: ...; serving N article(s) fetched HH:MM UTC` line is the new behaviour working, not a fault. It must never show the key.
- Kalshi, read with `mode=ro`: after a few cycles, `SELECT event_title, strike, p_higher, p_in_line, p_lower, read_at_utc FROM kalshi_reads ORDER BY id DESC LIMIT 10`. Consecutive rows of one event with the same direction and strike differ by at least 0.05 in one of the odds. Dashboard cards show the latest row.
- Shock summary: the stored line changes at the next weekly run, Sunday 2026-12-20 20:00 SAST. It then reads `graded N: ... (cells, from A alerts); ... pending P cells from B alerts; since 2026-10-22, detected: right R, wrong W (cells, from C alerts)`. Do not run the job by hand for this.

## 7. Rollback

Stop as in step 2, `git revert -m 1 <merge sha>` on the live branch, restart as in step 5.

Leave the databases alone: no schema or stored row was rewritten, and the old code reads the extra Kalshi rows and the longer summary line as they are. Restore a `.pre_next_<date>` copy only if that database itself is damaged, with the engine stopped; it discards everything written since the backup.
