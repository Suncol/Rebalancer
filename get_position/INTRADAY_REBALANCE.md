# Intraday multi-stage rebalance

`run_intraday_rebalance.py` advances one immutable stage per invocation. It
does not sleep between stages and it currently assumes every published target
and order set is fully filled. A later simulation/broker adapter can replace
the opening state without changing the planning contract.

## Stage schedule

| Stage | Execution window | Exposure change | Replacement turnover |
|---|---|---:|---:|
| `0930` | 09:30-09:36 | restoration capped at 4% of nominal peak for buys | none |
| `0936` | 09:36-10:35 | at most 60% of the actual morning net change | independently capped at 2% of configured capital |
| `1035` | 10:35-11:30 | the remaining morning net change | independently capped at 2% of configured capital |
| `1310` | 13:10-14:05 | at most 50% of the actual afternoon net change | independently capped at 2% of configured capital |
| `1405` | 14:05-14:55 | the remaining afternoon net change | independently capped at 2% of configured capital |

The four ordinary rebalance stages each have their own 2%-of-configured-capital
replacement-turnover limit. In a net-buy stage this limits the replacement
sells; in a net-sell stage it limits replacement buys. A flat stage limits both
sides. The unmatched buy or sell leg that changes aggregate exposure is not
replacement turnover and does not consume this limit.

`0936` locks the complete morning plan; `1035` only publishes its remaining
orders. `1310` similarly locks the complete afternoon plan and `1405` only
publishes the remainder. Release stages do not reload prices, stock signals, or
timing signals.

The morning portfolio stages use `signals/YYYYMMDD_signal.csv`. The `1310`
portfolio stage independently loads the current session's
`signals/YYYY-MM-DD_signal_noon_type0_basic_risk_control.csv`, using its
`total rank` column as the stock score. Each file identity is recorded
separately in state and audit output.

## 09:30 opening restoration

The opening holdings come from the prior XSHG session in this order:

```text
--previous-position <explicit path>
target_position/zzq_portfolio_<previous_session>_1405_1455.csv
target_position/zzq_portfolio_<previous_session>.csv  # no prior intraday state
```

If a prior intraday `state.json` exists but did not commit all five stages, the
runner fails instead of silently falling back. All prior-day holdings are
sellable at the start of the new session.

The prior committed afternoon timing output contains:

```text
close_target = raw_position * multiplier
```

The normal afternoon multiplier is 0.8. Stage `0930` uses the emitted prior
`raw_position` directly; it never divides by the current `ti_cofig` value. For
an `0930_0936` artifact that must exist before the open, invoke the stage with
`--price-mode reference_close`; it marks the opening holdings at that reference
price and uses the current day's `signals/YYYYMMDD_signal.csv` for ranked
allocation. A positive restoration buy is capped by
`opening_restore_max_buy_peak_rate` times `account_nominal_value_peak`; the
default rate is 4%. Any unfilled amount is recorded for audit only and is not
carried as a separate buy allowance into the morning rebalance. This limit is
independent of the replacement-turnover limit. The stage performs no
replacement turnover. If the marked opening value is above the scaled raw
target, it sells the executable excess worst rank first; it never pairs that
sale with replacement buys.

At `0936`, the optimizer starts from the assumed filled `0930` target, marks it
at the latest prices, and computes a new final portfolio from the committed
morning timing amount. It neither reads nor adds the `0930` unfilled amount.
Price changes and the latest timing result are therefore already reflected in
the one difference between the current marked portfolio and the optimized
`11:30` portfolio. The actual net difference is split at most 60% into `0936`,
with the remainder locked for `1035`.

On the one initial session where prior committed afternoon timing is
unavailable, pass `--previous-raw-exposure` explicitly. This bootstrap cannot
be combined with prior timing artifact overrides.

The `0930` target and sellable files describe the state after the restoration
orders are assumed filled:

```text
holding_after  = overnight_holding + opening_buys
sellable_after = overnight_holding
locked_after   = opening_buys
```

Consequently, opening buys cannot be sold at `0936` or during the afternoon.

## Committed timing contract

The position builder consumes stage-specific files only:

```text
timing_signals/YYYYMMDD_0936_timing.csv
timing_signals/YYYYMMDD_1310_timing.csv
market_timing/state/YYYYMMDD.json
market_timing/output/YYYYMMDD_STAGE_timing.json
```

The CSV must contain exactly one matching date/stage row. Its finite
`target_exposure` must be in `[0, 1]`. CSV, timing state, and timing audit must
agree exactly on target, raw position, multiplier, signal code, combined state,
and mean return. The state must commit the expected audit, and the audit must
reference the exact CSV and state paths. Any mismatch stops the stage.

The compatibility alias `timing_signals/YYYYMMDD_timing.csv`, plain-text
positions, stale stages, and `market_timing/ti_cofig` are not accepted by the
stateful runner.

For controlled replay, override a current set with `--timing-signal`,
`--timing-state`, and `--timing-audit`, or the prior afternoon set with the
corresponding `--previous-timing-*` options. The same cross-file validation is
always applied; an override is not a validation bypass.

## Commands and dependencies

```bash
.venv/bin/python get_position/run_intraday_rebalance.py \
  --trade-date 20260811 --stage 0930 --price-mode reference_close

.venv/bin/python -m market_timing.run_timing_position --trade-date 20260811 --stage 0936
.venv/bin/python get_position/run_intraday_rebalance.py --trade-date 20260811 --stage 0936
.venv/bin/python get_position/run_intraday_rebalance.py --trade-date 20260811 --stage 1035

.venv/bin/python -m market_timing.run_timing_position --trade-date 20260811 --stage 1310
.venv/bin/python get_position/run_intraday_rebalance.py --trade-date 20260811 --stage 1310
.venv/bin/python get_position/run_intraday_rebalance.py --trade-date 20260811 --stage 1405
```

The exact state order is:

```text
0930 -> 0936 -> 1035 -> 1310 -> 1405
```

Published stages are immutable. Repeating a committed stage is an idempotent
no-op. An out-of-order stage, a partial archive without committed state, or a
changed stock-signal file fails closed.

## Target optimization and turnover

Finite stock signals are sorted by `signal DESC, symbol ASC`. With `N` valid
symbols, `rank > N - 2000` is exactly the smallest 2,000 signals. A held symbol
without a finite signal is treated as worse than rank `N`.

For each morning/afternoon planning round:

```text
C       = configured capital
H       = configured account nominal peak
S       = configured timing exposure scale
P       = marked opening portfolio value
q       = committed timing target exposure
T       = H * q * S
epsilon = 0.5% * H
band    = [max(0, T - epsilon), min(H * S, T + epsilon)]
```

If at least one whole-lot, T+1-compliant portfolio can reach this band, every
amount inside the band is equally acceptable for the amount objective. The
integer optimizer then maximizes:

```text
sum(normalized stock signal * final market value / H)
```

It considers both aggregate net directions when the current marked value is
inside the band; the signal-optimal final portfolio decides the actual net
direction. If the band is unreachable, the optimizer first minimizes
`abs(final value - T)` and then maximizes the same signal objective among the
minimum-gap portfolios.

To keep planning latency bounded in the common case, a current value below the
band searches only net-increase-or-flat portfolios, and a current value above
the band searches only net-reduction-or-flat portfolios. The opposite direction
cannot produce a smaller amount gap in either case and is attempted only if the
target-facing direction is infeasible. Both directions are solved only when the
current value is already inside the band, where either direction can improve
the signal objective. The audit records the attempted directions and total
optimization elapsed time.

The final portfolio and both stage targets are integer-optimized subject to
security caps, industry caps, trading units, T+1 sellability, monotone per-name
trading, and the independent 2% replacement limit at each stage. The actual
difference between `P` and the selected final value is then split at most
60%/40% in the morning and 50%/50% in the afternoon. Whole-lot and minimum-order
constraints may conservatively leave slightly less than the configured first
fraction for phase one; all remaining change goes to phase two. A stage never
overshoots and later reverses the aggregate exposure change. In a net-reduction
stage, replacement buys cannot exceed sale proceeds remaining after that
stage's required net reduction.

The final `1035` target is the optimized `11:30` portfolio based on the `0936`
timing result. The final `1405` target is the optimized `14:55` portfolio based
on the `1310` timing result. If no portfolio can reach the 0.5% amount band, the
audit emits `target_value_tolerance_unreachable` with the minimum achievable
gap.

The portfolio intraday state schema remains `version: 3`. No new state version
is used for this planning change. A same-session `0936` still validates the
`0930` opening-restoration contract stored in that state. Across sessions,
`0930` reads the preceding XSHG session's final `1405_1455` target only when its
state commits all five stages; an unrelated plain day-end target does not
replace that committed source.

Residual excluded holdings do not increase the 2% cap and do not fail a stage.
They generate `pending_exit` warnings and detailed audit entries containing
symbol, signal, rank, holding, sellable, locked, value, weight, and reason.

## Portfolio and T+1 rules

- Active buys may bring a security to at most 0.5% of configured capital.
  A holding already above 0.5% at the start of a planning round is retained at
  no more than its opening share count: the excess does not force a sale or
  fail target validation, but that security has no additional buy capacity.
- Shenwan level-1 industry value is at most 10%, inclusive.
- Ordinary non-zero positions and orders require at least 100 shares.
- `688/689*.SH` non-zero positions and orders require at least 200 shares.
- The quantity step is 100 shares, so a 300-share STAR position is valid.
- An excluded symbol is never bought, and a sold symbol is not bought back in
  the same planning round.

Every target transition reconciles as:

```text
holding_after  = holding_before + buys - sells
sellable_after = sellable_before - sells
locked_after   = holding_after - sellable_after
```

## Prices and outputs

The default intraday price mode is the current MDL backup with reference-close
fallback. Cutoffs are 09:30:00.000 for `0930`, 09:36:00.000 for `0936`, and
13:09:10.000 for `1310`. The `1310` reader selects the half-open
`[13:08:10.000, 13:09:10.000)` MDL window and, only for missing securities,
expands back to 13:04:10.000. The other stages retain the full-file reader.
Use `--price-mode reference_close` for deterministic historical tests.

Every public artifact uses the execution-start and target-time window in its
filename. The stage-to-window mapping is `0930_0936`, `0936_1035`,
`1035_1130`, `1310_1405`, and `1405_1455`. Every stage publishes:

```text
target_position/zzq_portfolio_YYYYMMDD_WINDOW.csv
target_position/zzq_portfolio_YYYYMMDD_WINDOW_sellable.csv
rebalance_plan/zzq_portfolio_YYYYMMDD_WINDOW_orders.csv
target_position/zzq_portfolio_YYYYMMDD_WINDOW_audit.json
```

The unsuffixed `target_position/zzq_portfolio_YYYYMMDD.csv` remains a special
initial-session bootstrap artifact and is not renamed.

Target schema:

```text
symbol,weight,holding_number,date
```

Sellable schema:

```text
symbol,holding_number,sellable_number,locked_number,date,stage
```

Internal locked plans and `state.json` live below
`target_position/intraday/YYYYMMDD/`. The next session's `0930` opening source
is the prior session's committed `1405` target.
