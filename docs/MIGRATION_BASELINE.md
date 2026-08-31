# Migration baseline

## Source snapshot

- Source repository: `/home/sunc/code/trading_pipeline`
- Source branch/HEAD: `master` at `fd60354` (`feat: harden live accounting and market data workflows`)
- Import date: 2026-08-28 Asia/Shanghai
- Destination: `/home/sunc/code/Rebalancer`
- Imported set: all 101 paths returned by source `git ls-files`, using their working-tree contents

The source was not clean. The import intentionally included its current versions of these 13 modified files:

```text
get_position/LIVE_RUNBOOK.md
get_position/deploy/cron/README.md
get_position/deploy/cron/intraday-rebalance.crontab
get_position/deploy/cron/run_intraday_event.py
get_position/run_intraday_rebalance.py
get_position/tests/test_intraday_cron.py
get_position/timing_provider.py
market_timing/README.md
market_timing/mdl_minute_sampler.py
market_timing/run_timing_position.py
market_timing/tests/test_timing_position.py
market_timing/ti_cofig
market_timing/timing_position.py
```

The untracked `recovery_archive/`, signals, targets, rebalance plans, timing outputs, model outputs, logs, virtual
environment and market data were not imported. The source repository was never written or reset during the
migration.

## Baseline validation

Before import, the source `.venv` passed:

```text
python -m unittest discover -v                         146 tests
feature_to_signal_pipeline unittest discovery          24 tests
sync_data unittest discovery                           10 tests
```

The target adds self-contained fixtures where a source test had depended on an untracked historical ranking CSV.
This changes only test data ownership, not the loader behavior.

## Protected equivalence

At import time all `get_position/*.py` files and all `fake_portfolio/*.py` files were byte-identical to the source.
The orchestration refactor later changed only the timing runner boundary needed to extract its manual override; the
timing math (`timing_position.py`) and MDL sampler (`mdl_minute_sampler.py`) remain byte-identical. Protected business
files are recorded in `contracts/protected_logic.sha256`.

