#!/usr/bin/env bash

set -Eeuo pipefail

readonly script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly repo_root="/home/sunc/code/Rebalancer"
readonly template="$script_dir/feature-to-signal.crontab"
readonly runner="$script_dir/run_live_signal_slot.sh"
readonly begin_marker="# BEGIN trading_pipeline feature-to-signal"
readonly end_marker="# END trading_pipeline feature-to-signal"

temporary_dir=$(mktemp -d)
cleanup() {
    rm -rf -- "$temporary_dir"
}
trap cleanup EXIT INT TERM

current="$temporary_dir/current.crontab"
error_file="$temporary_dir/crontab.error"
stripped="$temporary_dir/stripped.crontab"
candidate="$temporary_dir/candidate.crontab"

if [[ ! -x "$repo_root/.venv/bin/python" ]]; then
    printf 'ERROR: repository virtualenv Python is not executable\n' >&2
    exit 1
fi
if [[ ! -f "$repo_root/model/feature_to_signal_pipeline/config.live.ini" ]]; then
    printf 'ERROR: live signal config is missing\n' >&2
    exit 1
fi
if [[ ! -x /usr/bin/timeout ]]; then
    printf 'ERROR: /usr/bin/timeout is not executable\n' >&2
    exit 1
fi
if [[ ! -x "$runner" ]]; then
    printf 'ERROR: feature-to-signal cron runner is not executable: %s\n' "$runner" >&2
    exit 1
fi
if [[ ! -f "$template" ]]; then
    printf 'ERROR: crontab template is missing: %s\n' "$template" >&2
    exit 1
fi

if ! crontab -l >"$current" 2>"$error_file"; then
    if [[ $(<"$error_file") == *"no crontab"* ]]; then
        : >"$current"
    else
        cat "$error_file" >&2
        exit 1
    fi
fi

awk -v begin="$begin_marker" -v end="$end_marker" '
    $0 == begin {
        if (managed) exit 2
        managed = 1
        next
    }
    $0 == end {
        if (!managed) exit 3
        managed = 0
        next
    }
    !managed { print }
    END { if (managed) exit 4 }
' "$current" >"$stripped"

cp -- "$stripped" "$candidate"
if [[ -s "$candidate" ]]; then
    printf '\n' >>"$candidate"
fi
cat "$template" >>"$candidate"

crontab "$candidate"
printf 'Installed managed feature-to-signal crontab block:\n'
crontab -l | awk -v begin="$begin_marker" -v end="$end_marker" '
    $0 == begin { managed = 1 }
    managed { print }
    $0 == end { managed = 0 }
'
