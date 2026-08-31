# Feature-to-signal cron deployment

> **Legacy rollback only.** Prefect now owns the 04:00 and 09:05 deployments;
> see the repository-level `deploy/prefect/README.md`. Do not install this block
> while the Prefect runner is enabled.

This deployment runs the live signal pipeline from the `sunc` user crontab at
the same wall-clock times as the retired systemd timers.

| Cron start | Slot | Behavior |
|---|---|---|
| 04:00 Asia/Shanghai | `0400` | Preliminary live signal run |
| 09:05 Asia/Shanghai | `0910` | Final live signal run after the 09:00 data sync |

Both entries run every calendar day. `run_live_daily_signal.py` applies the XSHG
calendar and returns a successful no-op on non-session dates. The runner keeps
the former systemd service contract: it uses the repository virtualenv, the
pipeline working directory, `PYTHONUNBUFFERED=1`, and a six-hour hard timeout.
The application's existing `.live_pipeline.lock` prevents concurrent model
runs.

`0910` remains the stable internal name of the final slot even though its wall-clock
start is 09:05. It continues to identify output directories, logs, configuration,
and canonical-signal publication priority.

Runtime logs are written to:

```text
model/feature_to_signal_pipeline/logs/cron/YYYYMMDD_0400.log
model/feature_to_signal_pipeline/logs/cron/YYYYMMDD_0910.log
```

## Install

Run as `sunc` from the repository root:

```bash
model/feature_to_signal_pipeline/deploy/cron/install.sh
crontab -l
```

The installer replaces only the block delimited by:

```text
# BEGIN trading_pipeline feature-to-signal
# END trading_pipeline feature-to-signal
```

All unrelated crontab entries are preserved.

## Migrate from systemd

Install and verify the managed cron block first. Then disable both timers so the
same slot cannot be launched twice:

```bash
sudo systemctl disable --now feature-to-signal-0400.timer \
  feature-to-signal-0910.timer

systemctl is-enabled feature-to-signal-0400.timer \
  feature-to-signal-0910.timer
systemctl is-active feature-to-signal-0400.timer \
  feature-to-signal-0910.timer
```

The unit files remain installed only as a rollback option. Never enable these
timers while the managed cron block is present.
