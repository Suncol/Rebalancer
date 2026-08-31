# Legacy systemd deployment

Production scheduling has moved to the repository-level Prefect runner at the
same `04:00` and `09:05` Asia/Shanghai wall-clock times. These unit templates
and `../cron/` are retained only for a controlled rollback. Do not enable any
of them while `rebalancer-prefect-runner.service` is active, because that would
launch duplicate slot processes.
