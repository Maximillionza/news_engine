# Kalshi three-way read deploy runbook

Branch `news-engine/kalshi-label`, built from `eb5b7db`. The owner said yes on 2026-12-04, the morning of that day's NFP. The trigger was the Unemployment Rate read of 2026-12-01, stored as `lower 35.5%`. Times are SAST (UTC+2), stored UTC. `<date>` is the deploy date, `YYYY-MM-DD`.

Nothing in this branch has touched the live worktree, a live database, a Windows task, a Claude task or Telegram. Every command runs from the live app dir:

```
cd C:/Users/Masoodt/Documents/Claude/Projects/.worktrees/news-engine-live/Claude_news_engine/news_engine
```

## 1. What changes

- **The engine's own Kalshi signal now reads the whole ladder.** This is the `kalshi_reads` row and the Kalshi contribution to the news score. The market-implied Tier 1 is unchanged; it already used the ladder.
- **Why the old read was wrong.** Every Kalshi strike asks "will the print be above X", which was checked live with `strike_type` set to `greater`. A "no" at the forecast strike therefore covers an in-line print as well as a lower one, but the old code called any yes-price below 45% "lower".
- **How the new read works.** It takes the liquid strikes: open interest at least 10, a quoted ask, and a spread no wider than 0.25. It forces the "above" curve to be non-increasing, the same rule the Tier 1 uses. Then it splits the outcome three ways around the forecast, using one published step of the forecast's precision:
  - P(higher) = P(above forecast)
  - P(lower) = 1 - P(above forecast - one step)
  - P(in line) = the rest
- **When it calls a side.** It calls `higher` or `lower` only above 0.55, the same bar as before. Anything else is `in_line`, which adds nothing to the score.
- **When it gives no read.** Values between strikes are interpolated linearly. If the liquid strikes do not cover both the forecast and one step below it, there is no read.
- **Fed funds** uses a 25 bp band instead of the printed 0.01.
- **The dashboard card and the "why" panel.** A side read still says "likely HIGHER than forecast (67% implied)". An in-line read now says "no clear side vs forecast (31% exactly in line)", not "likely IN LINE". With a 1K band on NFP, "likely in line" at a few percent would mislead.
- **Stored values.** `kalshi_reads.strike` now stores the forecast, not the nearest strike. `implied_probability` stores the probability of the outcome that was chosen.
- **Older rows.** Rows written before the deploy keep the old meaning. A new row is written whenever an occurrence's direction changes, so the first post-deploy read of an affected event can add one row.

No database migration: no table, column or index changes, nothing to backfill. No change to Windows tasks, Claude tasks, settings or Telegram.

## 2. Stop the single engine copy

PowerShell only. Stop the restart-loop windows first, then the Python processes, otherwise the loop restarts them within 5 seconds:

```
Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" | Where-Object { $_.CommandLine -match '_restart_loop\.bat' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'webapp\\app\.py|webapp\.app|run_accumulator\.py|run_all\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

Verify: re-running both queries without the `Stop-Process` lists nothing, and `netstat -ano | findstr :5001` is empty.

## 3. Backup

`kalshi_reads` lives in `scoring/backtest_log.db`. Back it up with the sqlite backup API after the stop:

```
python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" scoring/backtest_log.db scoring/backtest_log.db.pre_kalshi_<date>
```

## 4. Merge

On the live branch, with `--no-ff` so that there is a merge commit to revert:

```
git merge --no-ff news-engine/kalshi-label
```

Note the merge commit sha for the rollback.

## 5. Restart

```
schtasks /run /tn NewsEngine_AutoStart
```

In Git Bash, prefix it with `MSYS_NO_PATHCONV=1`.

## 6. Checks

- Two processes are running and port 5001 answers. `GET http://localhost:5001/api/health` shows nothing newly red.
- `python -m pytest -q` on live passes. `npm test` passes, 278 of 278.
- Hard-refresh the dashboard so the browser takes the new `webapp/static/js` files.
- After the first accumulator run with a Kalshi-mapped event inside its window, the newest `kalshi_reads` row for that event has:
  - `strike` equal to the event's forecast, in the market's unit, so NFP is in jobs (`92000.0`);
  - `implied_probability` between 0 and 1.

  Read it with `mode=ro`.
- A card with a stored `in_line` read says "no clear side vs forecast".

## 7. Rollback

With the engine stopped (step 2), run `git revert -m 1 <merge sha>` on the live branch, then restart as in step 5.

This branch changes no schema. The rows it writes have the same shape as before, and the reverted code reads them as single-strike reads, so the backup is not needed for a code rollback. Restore `.pre_kalshi_<date>` only if the database itself was damaged, with the engine stopped.
