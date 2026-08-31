# Fake portfolio post-close accounting

This package estimates a cash-and-position account from theoretical target
positions and canonical Level 2 events. It does not use an order file as an
account position and it does not claim to reproduce broker fills.

## Accounting modes

`bootstrap` is the initial trading session. It starts with configured capital
as cash and zero shares, reads only the unsuffixed target
`target_position/zzq_portfolio_YYYYMMDD.csv`, and assumes that target is fully
reached at the configured bootstrap target time. All acquired shares are T+1
locked. No five-stage files or intraday state are required in this mode.

`intraday` is a continuous session. It starts from the previous XSHG session's
`fake_portfolio/data/YYYYMMDD/final_positions.csv` and cash balance. It requires
all five committed target/sellable pairs and reaches them in this order:

```text
0930_0936 -> 0936_1035 -> 1035_1130 -> 1310_1405 -> 1405_1455
```

For each transition, the difference between consecutive **target holdings** is
the estimated traded quantity. The `_orders.csv` files are intentionally not
used. The target's `_sellable.csv` is independently reconciled against the T+1
ledger after every transition.

## Price and PnL contract

Only `RecordType=2` rows from
`/home/level2_his/YYYYMMDD/SYMBOL/events.parquet` enter VWAP. `EventTime` uses
half-open execution windows; `Amount` and `Price` use the schema's p4 scale.
Market volume is a diagnostic and never caps the target-reaching quantity.

When a window has no trade, pricing falls back to the last trade before the
target time and then to the reference price implied by target weight. Every
fallback is reported in `audit.json` and `estimated_fills.csv`.

`_events_manifest.json` is the canonical completeness index for the Level 2
date. If a required symbol has no `events.parquet` and is also absent from that
manifest, accounting treats it as suspended for the session: it skips every
theoretical target change, carries the existing holding and sellable quantity,
and marks the position at the previous session's reference price so its daily
return is zero. The skipped transition and assumption are recorded in
`audit.json`. A symbol listed by the manifest whose parquet file is missing is
still a hard data-integrity failure; when no manifest is available, a missing
parquet file also remains a hard failure.

The configured commission rate is 0.01% on both buys and sells, with no minimum
commission. Sell trades additionally incur 0.05% stamp duty; the transfer fee
rate is zero. Existing gross and net daily marked-PnL fields remain available,
and these rates are configured in `fake_portfolio/config.json`.

Realized and unrealized PnL use a moving weighted-average cost basis. All state
and reconciliation arithmetic uses the integer p4 money scale; decimal columns
are display values only. The engine tracks buy-notional basis and fee-inclusive
basis separately for internal reconciliation. A sale releases both internal
bases in proportion to the quantity sold and releases the exact remainder on a
full liquidation. The published `cost_basis`, `realized_pnl`, and
`unrealized_pnl` fields use only the fee-inclusive basis: buy-side fees are
capitalized, sell-side fees are deducted when the sale is realized, and no
hypothetical future selling fee is reserved in unrealized PnL.

For every symbol and for the account as a whole, the engine validates both
internal accounting identities:

```text
daily gross PnL = realized gross PnL + change in unrealized gross PnL
daily net PnL   = realized net PnL   + change in unrealized net PnL
```

The reports do not expose separate gross and net realized/unrealized variants.
`estimated_fills.csv` records fee-inclusive basis added or released and realized
PnL for each estimated fill. `final_positions.csv` reports fee-inclusive basis
and unrealized PnL. `symbol_pnl.csv` reports the opening and closing unrealized
PnL and daily realized component. `daily_summary.json` and `daily_account.csv`
provide the same account-level values and cumulative realized PnL.
`cost_basis_state.json` retains both internal contracts solely for exact restart
and reconciliation; it is not an alternative reporting contract.

Accounting schema 2 can continue from schema 1 outputs without modifying an
already published date directory. On the first schema 2 intraday session, it
replays the immutable historical `estimated_fills.csv` files from the bootstrap
session, uses the fee stored on each historical fill, and validates every day's
holdings and existing gross/net daily PnL. The first new
`cost_basis_state.json` then becomes the direct internal state for later
sessions, cross-checked against the single fee-inclusive basis in
`final_positions.csv`. A missing session, quantity mismatch, or PnL mismatch
stops accounting instead of guessing a cost.

This package does not model cash dividends, splits, allotments, withholding-tax
holding periods, financing interest, or other corporate actions. Realized and
unrealized fields therefore describe the package's estimated-trade account and
are not a broker or tax statement.

## Run after the Level 2 parquet files are ready

```bash
.venv/bin/python -m fake_portfolio.run_eod \
  --config fake_portfolio/config.json \
  --trade-date 20260811
```

The unsuffixed bootstrap target does not encode an execution time. The default
configuration explicitly uses `09:30-11:30` for the one-time initialization
purchase. This setting applies only to bootstrap mode; subsequent sessions keep
using the five configured intraday rebalance windows. Override it when the
initial purchase used a different window:

```bash
.venv/bin/python -m fake_portfolio.run_eod \
  --trade-date 20260811 \
  --mode bootstrap \
  --bootstrap-window-start 09:30:00.000 \
  --bootstrap-target-time 09:35:00.000
```

All generated artifacts are written below `fake_portfolio/data/YYYYMMDD/`.
`daily_account.csv` contains the cross-session account series, while
`symbol_pnl.csv` contains every held or traded symbol's daily PnL.

After the local result is published, the same command atomically copies the
complete date directory to `/home/zhengzq/record_20260811/YYYYMMDD/` and refreshes
`daily_account.csv` and `account_equity_nav.png` in
`/home/zhengzq/record_20260811/`. Existing date copies are
immutable: an identical retry is a no-op, while different content is rejected.
To backfill or retry only the record copy without recalculating accounting, run:

```bash
.venv/bin/python -m fake_portfolio.copy_record \
  --config fake_portfolio/config.json \
  --trade-date 20260811
```

## Scheduled post-close run

The production Prefect deployment runs at `20:30 Asia/Shanghai` on weekdays and
applies an additional XSHG session-calendar check before accounting. Start it
through the repository-level Prefect runner documented in
`deploy/prefect/README.md`; the files under `fake_portfolio/deploy/cron/` are
legacy rollback material only.

The managed task uses a per-date nonblocking lock, verifies that the target
chain and Level 2 date directory are ready, and writes its log to
`fake_portfolio/data/logs/YYYYMMDD.log`. See
`deploy/prefect/README.md` for installation and recovery details.
The runner and privileged Level 2 helper raise their inherited
`RLIMIT_NOFILE` soft limit to the documented pinned-tree requirement before
traversal, and stop with explicit soft/hard/required values when that is not
possible.

Accounting reads `/home/level2_his/YYYYMMDD/SYMBOL/events.parquet` directly and
consults `_events_manifest.json` only when a required per-symbol parquet file is
absent, to distinguish a suspended symbol from an incomplete Level 2 tree. The
manifest becomes a fingerprinted accounting input whenever this rule is used.
The production accounting user must have read access to the manifest and every
required per-symbol parquet file. The job deliberately refuses to recommend
running as root when the Level 2 permissions are insufficient.
