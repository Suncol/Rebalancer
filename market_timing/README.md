# Market timing position calculator

This directory calculates the timing exposure that is consumed immediately by
the target-position builder. It reads the physical top 391 rows of the
stage-specific ranked signal, averages quotes over one minute, classifies the
market return, and publishes one position row atomically.

## One-minute return

The windows are half-open and exactly one minute long:

- `0936`: `[09:34:30.000, 09:35:30.000)`
- `1310`: `[13:08:13.000, 13:09:13.000)`

For security `i`, a quote row whose `LastPrice` is blank, malformed, `NaN`,
infinite, or otherwise not convertible to a finite `Decimal` is rejected without
stopping the stage. Valid rows for the same security remain usable. Observations
with the same `UpdateTime` are then deduplicated by keeping the greatest `SeqNo`.
The remaining positive `LastPrice` values are averaged first:

```text
average_price_i = mean(LastPrice_i within the minute)
0936 prior_close_i = MDL.PreCloPrice_i
1310 prior_close_i = reference_signal.close_price_i
return_i        = average_price_i / prior_close_i - 1
timing_return   = mean(return_i for securities observed within the window)
```

This is deliberately a two-level average. A security with more quote messages
does not receive more weight in the final cross-sectional return. A reference
security with no observations in the window, or with matched observations but no
usable positive `LastPrice`, is excluded from that calculation; the audit records
each excluded count and symbol list separately. Each MDL source also records
`rejected_last_price_rows` and `rejected_last_price_symbols` for malformed or
non-finite prices. Finite zero and negative prices are parsed successfully but
rejected later as non-positive samples. `--min-samples-per-symbol` defines
how many positive samples a security needs before it is valid; securities below
that per-symbol minimum are excluded as a third audited category. The timing
calculation proceeds only when valid securities cover at least
`--min-valid-symbol-ratio=0.8` of the reference universe. Exactly 80% passes;
anything below 80% fails without publishing timing artifacts.

The return denominator has a strict stage-specific source. There is no
cross-source fallback:

- `0936` reads the second previous XSHG session's
  `YYYY-MM-DD_signal_close_t5_remove_tui.csv` only to select and rank the top
  391 securities. Every usable security's denominator must be the single
  consistent positive `PreCloPrice` in the current trade date's MDL snapshots.
  The CSV `close_price` is not used in the return calculation. Missing,
  non-positive, or conflicting MDL previous-close values stop the stage.
- `1310` reads the prior XSHG session's
  `YYYY-MM-DD_signal_noon_type0_basic_risk_control.csv`. Its `close_price`
  represents that reference session's morning-close price and is required for
  every top-391 security. MDL `PreCloPrice` is not read as a fallback when this
  CSV value is missing or invalid.

The top 391 universe is loaded independently at each stage, so the afternoon
universe may differ from the morning universe. The timing audit records the
stage's `return_reference_price_policy`, each security's resolved
`close_price_source`, and aggregate source counts.

## State and position rules

`ti_cofig` has four threshold/position rules followed by the afternoon
conservative multiplier:

```text
00 -0.04169 0.44
01 -0.02209 0.55
10 -0.01422 0.25
11 -0.01145 0.45
0.9
```

Rules are evaluated in fixed code order: `00` then `01` for the morning, and
`10` then `11` for the afternoon. The loader does not compare the two threshold
values in either pair. A return below the first threshold selects `NONE` with a
zero component; a return at or above the first but below the second selects the
first code; all other returns select the second code. If the first threshold is
greater than or equal to the second, the middle branch is empty and the first
code is unreachable.

```text
morning_target_t   = prior_afternoon_component + morning_component_t
afternoon_raw_t    = morning_component_t + afternoon_component_t
afternoon_target_t = afternoon_raw_t * 0.9
```

The raw `10/11` afternoon component, before multiplication by `0.9`, is carried
to the next XSHG session. For example, prior `10` plus current `01` produces
`0.25 + 0.55 = 0.80` in the morning. Current `01` plus current `11` produces
`(0.55 + 0.45) * 0.9 = 0.90` in the afternoon, while `0.45` is carried forward.

## Running

The timing process is not tied to an exact launch instant. The morning result
always reads `[09:34:30, 09:35:30)` from the trade date's append-only MDL file;
a later invocation reads that historical slice immediately. If invoked shortly
before the fixed slice completes, add `--wait-for-window`. On the first
deployment only, bootstrap the unavailable prior-afternoon state explicitly:

```bash
.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260810 \
  --stage 0936 \
  --min-valid-symbol-ratio 0.8 \
  --previous-afternoon-code 10
```

Once a prior-session state exists, omit the bootstrap option. The afternoon
command likewise always reads `[13:08:13, 13:09:13)` and can be run later:

```bash
.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260810 \
  --stage 1310 \
  --min-valid-symbol-ratio 0.8
```

If the first deployment starts only after both timing windows have completed,
`--initialize-afternoon` can seed the next session's carry without inventing a
current-session `0936` commit. It recalculates the observed morning decision,
combines it with the afternoon decision, publishes the canonical `1310`
position/audit/state triplet, and records `published_morning_stage=false` in
the initialization metadata. It is accepted only when no current-session
timing state exists.

Use `--signal` to override the stage-specific ranked CSV. The filename date and
stage-specific suffix are still validated: morning uses the second-prior-session
`signal_close_t5_remove_tui` file, while afternoon uses the prior-session
`signal_noon_type0_basic_risk_control` file. Use `--backup-root` to override
the MDL root from `get_position/config.json`.

Automatic and operator execution are separate. Prefect calls the automatic
runner through `orchestration.automatic`; a delayed operator run uses:

```bash
uv run rebalancer-manual timing --trade-date 20260810 --stage 0936
```

Read-only code combinations such as `00+10` use the same position functions:

```bash
uv run timing-position-code '00+10' --json
```

An explicitly approved morning signal-code override has its own command and is
not an option on the automatic MDL CLI:

```bash
uv run timing-manual-override \
  --trade-date 20260810 \
  --signal-code 01 \
  --reason 'operator-reviewed MDL anomaly'
```

## Outputs

Successful runs publish:

- `market_timing/state/YYYYMMDD.json`: committed morning/afternoon state and
  raw afternoon carry-forward component.
- `market_timing/output/YYYYMMDD_STAGE_timing.json`: full audit, including all
  calculated average prices, returns, sample counts, valid coverage ratio,
  ignored no-observation/no-valid-price/insufficient-sample symbols, thresholds,
  and source metadata.
- `timing_signals/YYYYMMDD_STAGE_timing.csv`: canonical one-row downstream
  position consumed together with the state and audit.
- `timing_signals/YYYYMMDD_timing.csv`: retained morning compatibility alias;
  the stateful intraday position builder does not consume this alias.

The position CSV starts with `date`, `stage`, and `target_exposure`, followed by
the selected signal, combined state, mean return, component positions,
multiplier, and sampling coverage. The `1310` row also exposes `m_t`, `a_t`, and
`position_formula`; for example `m_t=0.55`, `a_t=0.30`, and
`target_exposure=0.9*(0.55+0.25)=0.72`. A component with no usable observation
is excluded and audited; a configured sample minimum shortfall, no usable
components, or invalid state prevents every output from being committed.

The next session's `get_position` stage `0930` uses the prior committed
afternoon `raw_position` to restore the closing multiplier discount. It
uses the emitted historical value directly and does not divide by the current
configuration value.
