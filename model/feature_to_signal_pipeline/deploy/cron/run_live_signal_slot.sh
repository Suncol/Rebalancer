#!/usr/bin/env bash

set -Eeuo pipefail

usage() {
    printf 'Usage: %s {0400|0910}\n' "${0##*/}"
}

if (($# != 1)); then
    usage >&2
    exit 2
fi

slot=$1
case "$slot" in
    0400|0910) ;;
    *)
        usage >&2
        exit 2
        ;;
esac

readonly slot
readonly repo_root="/home/sunc/code/Rebalancer"
readonly pipeline_root="$repo_root/model/feature_to_signal_pipeline"
readonly python_bin="$repo_root/.venv/bin/python"
readonly entrypoint="$pipeline_root/run_live_daily_signal.py"
readonly config="$pipeline_root/config.live.ini"
readonly timeout_bin="/usr/bin/timeout"
readonly timeout_duration="6h"
readonly log_root="$pipeline_root/logs/cron"

for required_file in "$python_bin" "$entrypoint" "$config" "$timeout_bin"; do
    if [[ ! -f "$required_file" ]]; then
        printf 'ERROR: required cron runtime file is missing: %s\n' "$required_file" >&2
        exit 1
    fi
done
if [[ ! -x "$python_bin" || ! -x "$timeout_bin" ]]; then
    printf 'ERROR: cron Python or timeout command is not executable\n' >&2
    exit 1
fi

export PYTHONUNBUFFERED=1
export TZ=Asia/Shanghai
umask 022

mkdir -p -- "$log_root"
trade_date=$(date '+%Y%m%d')
readonly trade_date
readonly log_path="$log_root/${trade_date}_${slot}.log"

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" "$*" >>"$log_path"
}

cd -- "$pipeline_root"
log "run_start slot=$slot timeout=$timeout_duration"

status=0
"$timeout_bin" --signal=TERM --kill-after=60s "$timeout_duration" \
    "$python_bin" "$entrypoint" \
    --config "$config" \
    --slot "$slot" >>"$log_path" 2>&1 || status=$?

if ((status == 124 || status == 137)); then
    log "run_timeout slot=$slot exit_code=$status"
else
    log "run_end slot=$slot exit_code=$status"
fi
exit "$status"
