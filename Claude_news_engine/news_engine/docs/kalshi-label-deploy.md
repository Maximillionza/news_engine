# Kalshi three-way read deploy runbook

Branch `news-engine/kalshi-label`, built from `eb5b7db`. The owner said yes on 2026-12-04, the morning of that day's NFP. The trigger was the Unemployment Rate read of 2026-12-01, stored as `lower 35.5%`. Times are SAST (UTC+2), stored UTC. `<date>` is the deploy date, `YYYY-MM-DD`.

Nothing in this branch has touched the live worktree, a live database, a Windows task, a Claude task or Telegram. Every command runs from the live app dir:

```
cd C:/Users/Masoodt/Documents/Claude/Projects/.worktrees/news-engine-live/Claude_news_engine/news_engine
```

## 1. What changes

- **The engine's own Kalshi signal now reads the whole ladder.** This is the `kalshi_reads` row and the Kalshi contribution to the news score. The market-implied Tier 1 is unchanged; it already used the ladder.
- **Why the old read was wrong.** A Kalshi strike asks either "will the print be above X" (`strike_type` `greater`: payrolls, CPI, unemployment, PPI, retail sales, GDP, Fed funds and others) or "at least X" (`greater_or_equal`: ISM Manufacturing and jobless claims). Both were checked live on 2026-12-06. Either way, a "no" at the forecast strike covers an in-line print as well as a lower one, but the old code called any yes-price below 45% "lower". An "at least X" strike is read as "above X minus one step". Any other strike type gives no read.
- **How the new read works.** It takes the liquid strikes: open interest at least 10, a quoted ask, and a spread no wider than 0.25. It forces the "above" curve to be non-increasing, the same rule the Tier 1 uses. Then it splits the outcome three ways around the forecast, using one published step of the forecast's precision:
  - P(higher) = P(above forecast)
  - P(lower) = 1 - P(above forecast - one step)
  - P(in line) = the rest
- **When it calls a side.** It calls `higher` or `lower` only above 0.55, the same bar as before. Anything else is `in_line`, which adds nothing to the score.
- **When it gives no read.** Values between strikes are interpolated linearly. If the liquid strikes do not cover both the forecast and one step below it, there is no read.
- **Fed funds** uses a 25 bp band instead of the printed 0.01.
- **The dashboard card and the "why" panel.** A side read still says "likely HIGHER than forecast (67% implied)". An in-line read now says "no clear side vs forecast (31% exactly in line)", not "likely IN LINE". With a 1K band on NFP, "likely in line" at a few percent would mislead.
- **Stored values.** `kalshi_reads` gains three nullable columns, `p_higher`, `p_in_line` and `p_lower`. `strike` now stores the forecast, not the nearest strike, and `implied_probability` stores the probability of the outcome that was chosen.
- **Older rows.** Rows written before the deploy keep their values, with the three new columns empty. A new row is still written when an occurrence's direction changes. It is now also written when the latest row is an old one, even if the direction is the same. So the first post-deploy read of every upcoming event adds exactly one row. An old row that stays the latest, because the event has already passed or the new read finds too few liquid strikes, is shown as "older single-strike read (X% yes at the nearest strike)", with no direction, never in the new wording. `/api/predictions` now passes the three `p_` values through, as nulls on an old row.

One additive migration: the three columns are added to `kalshi_reads` on the first connection after restart. Nothing is backfilled and no existing value changes. No change to Windows tasks, Claude tasks, settings or Telegram.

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
- `python -m pytest -q` on live passes. `npm test` passes, 279 of 279.
- Hard-refresh the dashboard so the browser takes the new `webapp/static/js` files.
- `PRAGMA table_info(kalshi_reads)` lists `p_higher`, `p_in_line` and `p_lower`.
- After the first accumulator run with a Kalshi-mapped event inside its window, the newest `kalshi_reads` row for that event has:
  - `strike` equal to the event's forecast, in the market's unit, so NFP is in jobs (`92000.0`);
  - the three `p_` columns filled, summing to 1;
  - `implied_probability` equal to the `p_` value of its own direction.

  Read it with `mode=ro`.
- A card with a stored three-way `in_line` read says "no clear side vs forecast"; a card whose latest row is from before the deploy says "older single-strike read".

## 7. Rollback

With the engine stopped (step 2), run `git revert -m 1 <merge sha>` on the live branch, then restart as in step 5.

The three added columns stay, which is harmless: the reverted code neither reads nor writes them, and treats the new rows as single-strike reads. The backup is not needed for a code rollback. Restore `.pre_kalshi_<date>` only if the database itself was damaged, with the engine stopped.
