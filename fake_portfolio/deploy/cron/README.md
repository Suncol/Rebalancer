# Fake portfolio EOD cron deployment

> **Legacy rollback only.** The primary 20:30 schedule is now the Prefect
> `fake-portfolio-eod-2030` deployment. See `deploy/prefect/README.md` and never
> enable both schedulers.

This directory installs the post-close fake portfolio accounting job under the
`sunc` user crontab. It estimates execution from theoretical target holdings
and canonical Level 2 trades. It never reads `_orders.csv` as fills and does
not send an order to a broker.

## Schedule

Cron triggers at `20:30 Asia/Shanghai` from Monday through Friday. The runner
then checks the XSHG session calendar, so exchange holidays are skipped even
when they fall on a weekday.

Before changing Level 2 permissions, the runner requires a complete bootstrap
or five-stage target chain. For an intraday accounting session it also validates
that the prior cost-basis state can be loaded directly from accounting schema 2
or reconstructed exactly from the immutable schema 1 history. This preflight
does not read Level 2 data. Accounting reads each required
`SYMBOL/events.parquet` directly. If one is absent, it consults
`_events_manifest.json`: a symbol also absent from the manifest is treated as
suspended, its target changes are skipped, and an existing position is carried
at the prior reference price for zero daily return. A manifest-listed missing
parquet, or any missing parquet when the manifest itself is absent, remains a
hard input failure. The manifest is included in the input fingerprint whenever
the suspension rule is used. The task uses a nonblocking lock per trade date
and never publishes a partial date directory. There is no automatic retry after
20:30.

Before any unprivileged Level 2 readiness check or accounting read, the runner
validates the canonical `YYYYMMDD` argument and the exact configured root, then
invokes this fixed command noninteractively:

```text
/usr/bin/sudo -n -- /usr/local/libexec/trading-pipeline/fake-portfolio-level2-permissions YYYYMMDD
```

The helper is installed as a privileged-system-owned `0755` file under the
fixed `/usr/local/libexec` ownership boundary. On an ordinary host that owner
is numeric root; a user-namespace or root-squashed filesystem can expose the
same immutable system owner under a mapped UID. The runner requires that
system owner, rejects a symlink or group/world-writable component anywhere in
the path, checks that the accounting user cannot write any component, and
requires a single-linked regular helper file with exact mode `0755`. It never
runs the repository copy as root and passes only the calendar-derived trade
date; there is no shell, wildcard, configurable root, or user-supplied pathname
in the privileged invocation.

The helper performs both preflight and permission change inside the same sudo
process, so preflight still works when `sunc` cannot stat or traverse the Level
2 directory. It opens `/home`, the literal `level2_his` child, and the literal
date child one component at a time with `O_DIRECTORY|O_NOFOLLOW`. It pins every
real file and directory by descriptor before changing any mode, rejects hard
links and unsupported special files, refuses separate filesystems and bind
mounts using both device and Linux mount IDs, and skips internal symbolic links.
It then sets `0777` through pinned descriptors and verifies each inode, mount,
mode, named path, and directory member snapshot. Any validation, sudo, timeout,
permission, race-detection, or verification failure aborts before accounting.

The runner and privileged helper both require an `RLIMIT_NOFILE` soft limit of
`100256`: up to 100,000 pinned entries plus 256 descriptors reserved for the
interpreter, trusted ancestor directories, recursive traversal, scanners, and
mount-identity reads. Each process raises its own soft limit up to the inherited
hard limit before traversing Level 2. If the hard limit is insufficient, the job
fails before any permission change and logs the current soft, hard, and required
values. Wrapped operating-system failures include their numeric errno, symbolic
name, and strerror (for example, `errno=24 (EMFILE)`).

Mode `0777` is persistent and intentionally grants every local user read, write,
and execute access to all entries for that date; the runner does not restore
the previous modes after accounting. The helper has a 100,000-entry and
32-directory-level limit. The cron user must have a narrowly understood
noninteractive sudo policy for this exact helper command.

## Install

```bash
cd /home/sunc/code/Rebalancer
fake_portfolio/deploy/cron/install.sh
crontab -l
```

Installation replaces only the block delimited by:

```text
# BEGIN trading_pipeline fake portfolio EOD
# END trading_pipeline fake portfolio EOD
```

All unrelated crontab entries are preserved. Runtime logs are written to:

```text
fake_portfolio/data/logs/YYYYMMDD.log
```

The accounting output remains under `fake_portfolio/data/YYYYMMDD/`, with the
cross-session account series at `fake_portfolio/data/daily_account.csv`.
The runner requires accounting schema 2 and verifies the realized/unrealized
PnL, cumulative PnL, cost-basis quantity, and full-liquidation reconciliation
flags before accepting the run. It logs the single fee-inclusive daily realized
PnL, closing unrealized PnL, and cumulative PnL reported by the account.
After local publication, the accounting command copies and verifies the complete
date output under `/home/zhengzq/record_20260811/YYYYMMDD/` and refreshes the
record root's `daily_account.csv` and `account_equity_nav.png`. A missing,
modified, or incomplete record copy
fails the scheduled event; rerunning the event safely retries an identical copy.

If the scheduled run fails because the Level 2 producer is late, inspect the
date log and rerun the same runner after the required parquet files are ready:

```bash
.venv/bin/python fake_portfolio/deploy/cron/run_eod_event.py
```

The runner intentionally refuses execution before 20:30. Historical backfills
should use `python -m fake_portfolio.run_eod --trade-date YYYYMMDD` directly.
