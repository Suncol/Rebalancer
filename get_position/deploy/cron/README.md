# Intraday cron deployment

> **Legacy rollback only.** Production scheduling in the refactored repository is
> owned by Prefect; see `deploy/prefect/README.md`. Do not install this crontab
> while `rebalancer-prefect-runner.service` is enabled.

This directory installs the five-stage intraday planner under the `sunc` user
crontab. The runner creates plans and publishes CSV files; it does not send
orders to a broker.

## Schedule

All times use `Asia/Shanghai`. Weekday cron filtering is followed by an XSHG
session-calendar check in the runner.

| Cron start | Command start | Event |
|---|---|---|
| 09:20 | 09:20:00 | Copy `signals/YYYYMMDD_signal.csv` to `/home/zhengzq/daily_sig_test/` |
| 09:25 | 09:25:00 | Run and commit portfolio stage `0930` locally |
| 09:29 | 09:29:00 | Validate committed `0930` artifacts, then copy its target to `/home/daily_check/` |
| 09:34 | 09:34:30 | Start timing `0936`; sample 09:34:30-09:35:30, then run portfolio `0936` and copy its target |
| 10:35 | 10:35:00 | Release portfolio `1035`, then copy its target |
| 13:08 | 13:08:13 | Start timing `1310`; sample 13:08:13-13:09:13, then run portfolio `1310` and copy its target |
| 14:04 | 14:04:00 | Publish locked portfolio stage `1405`, then copy its target; execution remains 14:05-14:55 |

The `0930` buy plan is capped at 4% of `account_nominal_value_peak`. The
unfilled opening amount is audit-only and is not carried into `0936`. The
morning planner computes the final `11:30` portfolio from the latest timing
target and splits its actual net difference from the marked opening portfolio
at most 60/40. The afternoon planner does the same for the final `14:55`
portfolio with a 50/50 split. Each of `0936`, `1035`, `1310`, and `1405` has an
independent replacement-turnover cap equal to 2% of configured capital. Final
value may be within 0.5% of nominal peak from the theoretical timing amount;
inside that band the optimizer maximizes the stock signal. The state schema
remains version 3. Same-session planning parameters are
checked through the committed `morning_plan_contract`; after all five stages
are committed, the next session's `0930` still reads the preceding final
`1405_1455` target.

The `1405` event is published one minute before its execution window. It only
validates and publishes the second-phase plan already locked by `1310`; it does
not reload prices or recalculate the portfolio. Downstream executors must still
wait until 14:05 before consuming the `1405_1455` orders.

Standard cron has no seconds field, so timing events start on the preceding whole
minute and the runner aligns each timing command to its configured launch second.
Once that command starts, its fixed one-minute sampling interval begins
immediately. At the interval end it allows six seconds for the append-only MDL
files to flush, reads that exact interval, and calculates the timing result.
The timing command requires at least 80% of the reference universe to have the
configured minimum number of valid positive-price samples; lower coverage
blocks publication.
The runner refuses stages whose
portfolio dependencies are not committed and uses one nonblocking lock per
trade date.

The `0930` planning event commits locally at 09:25 and its dedicated 09:29
event validates the committed stage before synchronizing the canonical public
target CSV. Other successful portfolio events synchronize that target
immediately. Sellable, audit, internal plan, and orders files stay in their
repository paths. A previously committed stage is not recalculated; a sync
event validates its artifacts and retries the downstream target copy. Timing
CSVs stay under `timing_signals/` and are not copied to `/home/daily_check/`.

## Install

```bash
cd /home/sunc/code/Rebalancer
get_position/deploy/cron/install.sh
crontab -l
```

Installation replaces only the block delimited by:

```text
# BEGIN trading_pipeline intraday rebalance
# END trading_pipeline intraday rebalance
```

Other crontab entries are preserved. Runtime logs are written to:

```text
logs/intraday_cron/YYYYMMDD.log
```

The first continuous live day still requires verified prior-session portfolio
and timing state, or explicitly verified bootstrap values supplied through a
separate authorized run. The cron runner never guesses bootstrap values and
never backfills a missed `0930` event after 09:30.
