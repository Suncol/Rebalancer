#!/usr/bin/env bash

set -Eeuo pipefail

usage() {
    cat <<'EOF'
Usage: sync_data/copy_market_timing_data.sh [YYYYMMDD]

Copy all available close timing references and the daily timing config. The
second-previous-XSHG-session close reference required by morning timing must be
present. The date defaults to the current Asia/Shanghai date; non-XSHG sessions
are skipped.
EOF
}

if (($# > 0)) && [[ "$1" == "-h" || "$1" == "--help" ]]; then
    usage
    exit 0
fi
if (($# > 1)); then
    usage >&2
    exit 2
fi

copy_date=${1:-$(TZ=Asia/Shanghai date '+%Y%m%d')}
if [[ ! "$copy_date" =~ ^[0-9]{8}$ ]]; then
    printf 'ERROR: date must be YYYYMMDD: %s\n' "$copy_date" >&2
    exit 2
fi
date_text="${copy_date:0:4}-${copy_date:4:2}-${copy_date:6:2}"
normalized_date=$(TZ=Asia/Shanghai date -d "$date_text" '+%Y%m%d' 2>/dev/null || true)
if [[ "$normalized_date" != "$copy_date" ]]; then
    printf 'ERROR: invalid calendar date: %s\n' "$copy_date" >&2
    exit 2
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/.." && pwd -P)
readonly copy_date script_dir repo_root
readonly source_dir="${TRADING_PIPELINE_TIMING_COPY_SOURCE_DIR:-/home/zhengzq/data_ti}"
readonly target_dir="${TRADING_PIPELINE_TIMING_COPY_TARGET_DIR:-$repo_root/market_timing}"
readonly python_bin="${TRADING_PIPELINE_TIMING_COPY_PYTHON:-$repo_root/.venv/bin/python}"
readonly lock_file="${TRADING_PIPELINE_TIMING_COPY_LOCK:-/tmp/trading_pipeline_copy_market_timing_data.lock}"
readonly deadline_time="${TRADING_PIPELINE_TIMING_COPY_DEADLINE_TIME:-09:34:00}"
readonly wait_seconds="${TRADING_PIPELINE_TIMING_COPY_WAIT_SECONDS:-}"
readonly poll_seconds="${TRADING_PIPELINE_TIMING_COPY_POLL_SECONDS:-30}"
readonly config_filename="ti_cofig"
readonly close_signal_pattern="*_signal_close_t5_remove_tui.csv"

declare -a sources=()
declare -a destinations=()
declare -a temporary_files=()

log() {
    printf '%s %s\n' "$(TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M:%S %z')" "$*"
}

cleanup() {
    local temporary
    for temporary in "${temporary_files[@]:-}"; do
        if [[ -n "$temporary" && -e "$temporary" ]]; then
            rm -f -- "$temporary"
        fi
    done
    temporary_files=()
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ ! -x "$python_bin" ]]; then
    log "ERROR: calendar Python is not executable: $python_bin"
    exit 1
fi
if [[ ! -d "$target_dir" || ! -w "$target_dir" || ! -x "$target_dir" ]]; then
    log "ERROR: target directory must exist and be writable: $target_dir"
    exit 1
fi
if [[ -n "$wait_seconds" && ! "$wait_seconds" =~ ^[0-9]+$ ]]; then
    log "ERROR: wait seconds must be a non-negative integer: $wait_seconds"
    exit 2
fi
if [[ ! "$poll_seconds" =~ ^[1-9][0-9]*$ ]]; then
    log "ERROR: poll seconds must be a positive integer: $poll_seconds"
    exit 2
fi
if [[ ! "$deadline_time" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$ ]]; then
    log "ERROR: deadline time must be HH:MM:SS: $deadline_time"
    exit 2
fi

resolved_dates=$("$python_bin" - "$copy_date" <<'PY'
import sys

import exchange_calendars as xcals
import pandas as pd

trade_date = pd.Timestamp(sys.argv[1])
calendar = xcals.get_calendar("XSHG")
if not calendar.is_session(trade_date):
    print("NON_SESSION")
else:
    print(trade_date.strftime("%Y-%m-%d"))
    previous_session = calendar.previous_session(trade_date)
    print(previous_session.strftime("%Y-%m-%d"))
    print(calendar.previous_session(previous_session).strftime("%Y-%m-%d"))
PY
)
if [[ "$resolved_dates" == "NON_SESSION" ]]; then
    log "Date $copy_date is not an XSHG session; nothing to copy."
    exit 0
fi
mapfile -t session_dates <<< "$resolved_dates"
if ((${#session_dates[@]} != 3)); then
    log "ERROR: calendar returned an unexpected result for $copy_date"
    exit 1
fi
readonly trade_date_iso="${session_dates[0]}"
readonly previous_session_iso="${session_dates[1]}"
readonly second_previous_session_iso="${session_dates[2]}"
readonly required_close_source="$source_dir/${second_previous_session_iso}_signal_close_t5_remove_tui.csv"

start_epoch=$(TZ=Asia/Shanghai date '+%s')
if [[ -n "$wait_seconds" ]]; then
    deadline_epoch=$((start_epoch + wait_seconds))
    deadline_description="${wait_seconds}s after invocation"
else
    shanghai_date=$(TZ=Asia/Shanghai date '+%Y-%m-%d')
    deadline_epoch=$(TZ=Asia/Shanghai date -d "$shanghai_date $deadline_time" '+%s')
    deadline_description="$deadline_time Asia/Shanghai"
fi
readonly deadline_epoch deadline_description

exec 9>"$lock_file"
if ! flock -n 9; then
    log "ERROR: another market-timing copy is still running: $lock_file"
    exit 1
fi

while true; do
    if [[ "$wait_seconds" != "0" ]] && (( $(TZ=Asia/Shanghai date '+%s') >= deadline_epoch )); then
        log "ERROR: market-timing copy deadline reached before a complete attempt: $deadline_description"
        exit 1
    fi

    sources=()
    missing=()
    if [[ ! -d "$source_dir" || ! -r "$source_dir" || ! -x "$source_dir" ]]; then
        missing+=("source directory must exist and be readable: $source_dir")
    else
        while IFS= read -r -d '' source; do
            sources+=("$source")
        done < <(
            find "$source_dir" -maxdepth 1 -type f -name "$close_signal_pattern" -print0 \
                | sort -z
        )
        if ((${#sources[@]} == 0)); then
            missing+=("no morning timing signal matches $source_dir/$close_signal_pattern")
        fi

        # Thresholds are recalculated daily and must be ready in the same attempt.
        sources+=("$source_dir/$config_filename")
        if [[ ! -f "$required_close_source" || ! -r "$required_close_source" || ! -s "$required_close_source" ]]; then
            missing+=("required second-previous-session close source is missing, unreadable, or empty: $required_close_source")
        fi
        for source in "${sources[@]}"; do
            if [[ ! -f "$source" || ! -r "$source" || ! -s "$source" ]]; then
                missing+=("source file is missing, unreadable, or empty: $source")
            fi
        done
    fi

    if ((${#missing[@]} > 0)); then
        now_epoch=$(TZ=Asia/Shanghai date '+%s')
        if ((now_epoch >= deadline_epoch)); then
            for problem in "${missing[@]}"; do
                log "ERROR: $problem"
            done
            log "ERROR: market-timing copy deadline reached: $deadline_description"
            exit 1
        fi

        remaining_seconds=$((deadline_epoch - now_epoch))
        sleep_seconds=$poll_seconds
        if ((sleep_seconds > remaining_seconds)); then
            sleep_seconds=$remaining_seconds
        fi
        log "Waiting for ${#missing[@]} market-timing source condition(s); next attempt in ${sleep_seconds}s (deadline: $deadline_description)."
        sleep "$sleep_seconds"
        continue
    fi

    destinations=()
    attempt_problem=""
    log "Market-timing copy attempt started for $trade_date_iso (previous XSHG session: $previous_session_iso; morning reference session: $second_previous_session_iso)."
    for index in "${!sources[@]}"; do
        source=${sources[$index]}
        destination="$target_dir/$(basename -- "$source")"
        if [[ -d "$destination" ]]; then
            log "ERROR: destination is a directory: $destination"
            exit 1
        fi
        destinations[$index]=$destination

        filename=$(basename -- "$source")
        if ! temporary=$(mktemp --tmpdir="$target_dir" ".${filename}.tmp.XXXXXX"); then
            attempt_problem="could not create a temporary file for $source"
            break
        fi
        temporary_files[$index]=$temporary
        if ! source_before=$(stat -Lc '%d:%i:%s:%y' -- "$source"); then
            attempt_problem="could not stat source before copy: $source"
            break
        fi

        log "Staging $source for ${destinations[$index]}"
        if ! cp --reflink=auto --preserve=timestamps -- "$source" "$temporary"; then
            attempt_problem="could not copy source: $source"
            break
        fi
        if ! chmod 0664 "$temporary"; then
            attempt_problem="could not set staged-file permissions for $source"
            break
        fi
        if ! source_after=$(stat -Lc '%d:%i:%s:%y' -- "$source"); then
            attempt_problem="could not stat source after copy: $source"
            break
        fi
        if [[ "$source_before" != "$source_after" ]]; then
            attempt_problem="source changed during copy: $source"
            break
        fi
        if ! cmp -s -- "$source" "$temporary"; then
            attempt_problem="staged copy differs from source: $source"
            break
        fi
    done

    if [[ -z "$attempt_problem" && "$wait_seconds" != "0" ]] && (( $(TZ=Asia/Shanghai date '+%s') >= deadline_epoch )); then
        attempt_problem="deadline reached before publication: $deadline_description"
    fi
    if [[ -z "$attempt_problem" ]]; then
        break
    fi

    cleanup
    now_epoch=$(TZ=Asia/Shanghai date '+%s')
    if ((now_epoch >= deadline_epoch)); then
        log "ERROR: $attempt_problem"
        log "ERROR: market-timing copy deadline reached: $deadline_description"
        exit 1
    fi
    remaining_seconds=$((deadline_epoch - now_epoch))
    sleep_seconds=$poll_seconds
    if ((sleep_seconds > remaining_seconds)); then
        sleep_seconds=$remaining_seconds
    fi
    log "Attempt failed: $attempt_problem; next attempt in ${sleep_seconds}s (deadline: $deadline_description)."
    sleep "$sleep_seconds"
done

for index in "${!sources[@]}"; do
    mv -fT -- "${temporary_files[$index]}" "${destinations[$index]}"
    checksum=$(sha256sum -- "${destinations[$index]}")
    log "Published ${destinations[$index]} (${checksum%% *})"
done
log "Market-timing copy job completed successfully."
