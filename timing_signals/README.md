# Timing position outputs

`market_timing.run_timing_position` publishes immutable stage-specific
positions:

```text
YYYYMMDD_0936_timing.csv
YYYYMMDD_1310_timing.csv
```

The stateful position builder consumes each CSV together with its commit state
and audit:

```text
market_timing/state/YYYYMMDD.json
market_timing/output/YYYYMMDD_STAGE_timing.json
```

The CSV, state, and audit must agree on date, stage, target exposure, raw
position, multiplier, signal code, combined state, and mean return. Missing,
duplicate, uncommitted, mismatched, non-finite, or out-of-range data stops the
portfolio stage before it publishes output.

The producer still writes `YYYYMMDD_timing.csv` as a morning compatibility
alias, but `get_position/run_intraday_rebalance.py` deliberately does not use
it. Stage `0930` reads the prior session's committed `1310` raw position to
restore the afternoon multiplier discount before the current `0936` timing is
available.

`market_timing/ti_cofig` contains thresholds and the afternoon multiplier. It
is configuration, not a final timing position, and must never be passed as a
timing-signal artifact.
