# Initial target-position generator

`generate_initial_position.py` converts the canonical wide signal produced by
`model/feature_to_signal_pipeline` into the four-column target-position format:

```text
symbol,weight,holding_number,date
```

All production parameters are declared in `config.json`. The default portfolio
contract is:

- capital: CNY 10,000,000;
- investment target: 70% of capital;
- maximum security weight: 0.5% of total capital, inclusive;
- maximum Shenwan level-1 industry weight: 10% of total capital, inclusive;
- board lot: 100 shares;
- non-zero position minimum: 100 shares normally and 200 shares for
  `688/689*.SH` STAR Market securities;
- market snapshot: `/home/daily_his/<last feature date>/tonglian.parquet`;
- signal: latest `signals/YYYYMMDD_signal.csv`;
- output: `target_position/zzq_portfolio_<signal date>.csv`.

The two percentage limits requested for risk control are these JSON keys:

```json
{
  "portfolio": {
    "max_security_weight": 0.005,
    "max_industry_weight": 0.1
  }
}
```

The security and industry limits are inclusive (`<= 0.5%` and `<= 10%`),
matching the allocation validator and audit report.

Run from the repository root:

```bash
.venv/bin/python get_position/generate_initial_position.py \
  --config get_position/config.json
```

Existing outputs are protected by default. To regenerate them:

```bash
.venv/bin/python get_position/generate_initial_position.py --overwrite
```

For a historical or explicit input:

```bash
.venv/bin/python get_position/generate_initial_position.py \
  --signal signals/20260810_signal.csv \
  --market-date 20260807 \
  --output target_position/zzq_portfolio_20260810.csv \
  --overwrite
```

## Price providers

Set `price.mode` in `config.json`, or override it with `--price-mode`:

- `reference_close`: use `mkt_equd.CLOSE_PRICE` from the feature-date
  `tonglian.parquet`. This is the default for a pre-open initialization.
- `current`: scan only the Shanghai 4.4 and Shenzhen 6.28 stock snapshot streams
  under `/home/sunc/L2Flow/MDL/msg_backup/<signal date>`, retain the latest
  business-time record per requested stock, and use `LastPrice`.
- `realtime_placeholder`: the direct realtime API integration point. It raises
  `NotImplementedError` until a quote client implements
  `PriceProvider.load_prices(symbols, price_date)`.

Run against the current MDL backup snapshot with:

```bash
.venv/bin/python get_position/generate_initial_position.py \
  --price-mode current \
  --overwrite
```

The MDL files are multi-GB append-only CSVs. The provider reads selected
columns in bounded chunks and does not load order/trade streams. When a stock
does not yet have a positive last price, the default current-price config falls
back to the reference close for that stock. Set
`price.current.fallback_to_reference_close` to `false` to reject such stocks
instead.

For intraday planning, the same selected `4.4`/`6.28` row also supplies the
dynamic trading status. Shanghai daily limits come from the same-day `4.23`
static file; Shenzhen limits come from that `6.28` row. A status older than
300 seconds at the fixed planning cutoff, a missing market/file/symbol/field,
or an unsupported exchange skips only that market-state constraint and is
audited as `tradability_data_partial`. Missing whole `4.4`/`6.28` files still
fail a required `current` price load; only an optional state read accompanying
`reference_close` fails open.

`weight` is the actual selected-price market value divided by total capital.
The generator ranks stocks by signal descending, buys whole board lots, and
fills each stock up to the applicable security, industry, and remaining-cash
limits. The adjacent `.audit.json` records sources, rejected-input counts,
actual investment, remaining cash, selected signal range, selected price-source
counts, and every industry allocation.

## Intraday multi-stage rebalance

`run_intraday_rebalance.py` is the stateful daily entry point. The same script
is invoked at five intraday boundaries with `--stage 0930`, `0936`, `1035`,
`1310`, and `1405`. Stage `0930` starts restoring the prior afternoon raw
exposure with a buy cap equal to 4% of the configured nominal peak; any
unfilled amount is audit-only and is not carried into later stages. `0936`
optimizes the final `11:30` portfolio and splits its actual net difference from
the current marked portfolio at most 60/40 across `0936` and `1035`. `1310`
optimizes the final `14:55` portfolio and applies a 50/50 split across `1310`
and `1405`. Each of those four ordinary rebalance stages has its own
replacement-turnover cap equal to 2% of configured capital. Final value may be
within 0.5% of nominal peak from the theoretical timing amount; inside that
band the optimizer maximizes the stock signal while preserving security,
industry, whole-lot, and T+1 constraints.
At `0936` and `1310`, halted and limit-up holdings are frozen across both
locked phases. Limit-down securities cannot be bought, but an existing holding
may be sold normally if the optimizer chooses to reduce it; the status never
forces liquidation and never changes `sellable_number`. `1035` and `1405`
publish those locked decisions without reloading market state.

The intraday state schema is version 4 for newly started trading days. `0930`
commits the tradability policy/source contract and both planning stages reject
same-day contract changes. An in-progress version-3 day is not migrated; its
already locked release plan can still be published. The next session's `0930`
continues from the preceding session's committed final `1405` target. See
[INTRADAY_REBALANCE.md](INTRADAY_REBALANCE.md) for the committed timing
contract, formulas, T+1 state, output files, warnings, and scheduling commands.
For the production clock, preflight checks, first-day bootstrap, operational
warnings, and failure handling, see [LIVE_RUNBOOK.md](LIVE_RUNBOOK.md).
