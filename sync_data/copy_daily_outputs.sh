#!/usr/bin/env bash

set -Eeuo pipefail

usage() {
    cat <<'EOF'
Usage:
  sync_data/copy_daily_outputs.sh [YYYYMMDD]
  sync_data/copy_daily_outputs.sh signal [YYYYMMDD]
  sync_data/copy_daily_outputs.sh timing-stage STAGE [YYYYMMDD]
  sync_data/copy_daily_outputs.sh position-stage STAGE [YYYYMMDD]

Copy canonical signal and target-position CSVs to their downstream directories.
The date defaults to the current Asia/Shanghai date.

Modes:
  no mode                 Copy the signal and unsuffixed initial position.
                          This preserves the original script behavior.
  signal                  Copy signals/YYYYMMDD_signal.csv.
  timing-stage STAGE      Validate the timing stage, but do not publish its CSV.
                          Timing CSVs stay in timing_signals/ and are never copied
                          to /home/daily_check/.
  position-stage STAGE    Copy the public target CSV for one intraday stage.

Supported position stages and source windows:
  0930  -> 0930_0936
  0936  -> 0936_1035
  1035  -> 1035_1130
  1310  -> 1310_1405
  1405  -> 1405_1455

Legacy sources:
  signals/YYYYMMDD_signal.csv
  target_position/zzq_portfolio_YYYYMMDD.csv

Destinations:
  /home/zhengzq/daily_sig_test/
  /home/daily_check/

Test-only destination overrides:
  TRADING_PIPELINE_FACTOR_COPY_DIR
  TRADING_PIPELINE_POSITION_COPY_DIR
  TRADING_PIPELINE_DAILY_COPY_SOURCE_ROOT
EOF
}

if (($# > 0)) && [[ "$1" == "-h" || "$1" == "--help" ]]; then
    usage
    exit 0
fi

mode=legacy
stage=
copy_date=
case $# in
    0)
        ;;
    1)
        if [[ "$1" == "signal" ]]; then
            mode=signal
        else
            copy_date=$1
        fi
        ;;
    2)
        if [[ "$1" == "signal" ]]; then
            mode=signal
            copy_date=$2
        elif [[ "$1" == "position-stage" || "$1" == "timing-stage" ]]; then
            mode=$1
            stage=$2
        else
            usage >&2
            exit 2
        fi
        ;;
    3)
        if [[ "$1" != "position-stage" && "$1" != "timing-stage" ]]; then
            usage >&2
            exit 2
        fi
        mode=$1
        stage=$2
        copy_date=$3
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

if [[ -z "$copy_date" ]]; then
    copy_date=$(TZ=Asia/Shanghai date '+%Y%m%d')
fi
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
readonly copy_date script_dir repo_root mode stage
readonly source_root="${TRADING_PIPELINE_DAILY_COPY_SOURCE_ROOT:-$repo_root}"
readonly factor_target_dir="${TRADING_PIPELINE_FACTOR_COPY_DIR:-/home/zhengzq/daily_sig_test}"
readonly position_target_dir="${TRADING_PIPELINE_POSITION_COPY_DIR:-/home/daily_check}"
readonly lock_file="${TRADING_PIPELINE_DAILY_COPY_LOCK:-/tmp/trading_pipeline_copy_daily_outputs.lock}"
declare -a sources=()
declare -a target_dirs=()
declare -a destinations=()
declare -a temporary_files=()

append_signal() {
    sources+=("$source_root/signals/${copy_date}_signal.csv")
    target_dirs+=("$factor_target_dir")
}

append_position() {
    local suffix=$1
    sources+=("$source_root/target_position/zzq_portfolio_${copy_date}_${suffix}.csv")
    target_dirs+=("$position_target_dir")
}

case "$mode" in
    legacy)
        append_signal
        sources+=("$source_root/target_position/zzq_portfolio_${copy_date}.csv")
        target_dirs+=("$position_target_dir")
        ;;
    signal)
        append_signal
        ;;
    timing-stage)
        case "$stage" in
            0936|1310) ;;
            *)
                printf 'ERROR: unsupported timing stage: %s\n' "$stage" >&2
                exit 2
                ;;
        esac
        ;;
    position-stage)
        case "$stage" in
            0930) append_position "0930_0936" ;;
            0936) append_position "0936_1035" ;;
            1035) append_position "1035_1130" ;;
            1310) append_position "1310_1405" ;;
            1405) append_position "1405_1455" ;;
            *)
                printf 'ERROR: unsupported position stage: %s\n' "$stage" >&2
                exit 2
                ;;
        esac
        ;;
esac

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
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

exec 9>"$lock_file"
if ! flock -n 9; then
    log "ERROR: another daily output copy is still running: $lock_file"
    exit 1
fi

for index in "${!sources[@]}"; do
    source=${sources[$index]}
    target_dir=${target_dirs[$index]}
    if [[ ! -f "$source" || ! -r "$source" || ! -s "$source" ]]; then
        log "ERROR: source file is missing, unreadable, or empty: $source"
        exit 1
    fi
    if [[ ! -d "$target_dir" || ! -w "$target_dir" || ! -x "$target_dir" ]]; then
        log "ERROR: target directory must exist and be writable: $target_dir"
        exit 1
    fi
    filename=$(basename -- "$source")
    if [[ "$target_dir" == "$position_target_dir" && "$filename" == *_timing.csv ]]; then
        log "ERROR: timing CSVs must not be published to the position target directory: $filename"
        exit 1
    fi
    destination="$target_dir/$filename"
    if [[ -d "$destination" ]]; then
        log "ERROR: destination is a directory: $destination"
        exit 1
    fi
    destinations[$index]=$destination
done

log "Copy job started for date $copy_date (mode=$mode${stage:+ stage=$stage})."
if [[ "$mode" == "timing-stage" ]]; then
    log "Timing CSV publishing is disabled; no *_timing.csv file will be copied to $position_target_dir."
fi
for index in "${!sources[@]}"; do
    source=${sources[$index]}
    target_dir=${target_dirs[$index]}
    filename=$(basename -- "$source")
    temporary=$(mktemp --tmpdir="$target_dir" ".${filename}.tmp.XXXXXX")
    temporary_files[$index]=$temporary
    source_before=$(stat -Lc '%d:%i:%s:%y' -- "$source")

    log "Staging $source for ${destinations[$index]}"
    cp --reflink=auto --preserve=timestamps -- "$source" "$temporary"
    chmod 0664 "$temporary"

    source_after=$(stat -Lc '%d:%i:%s:%y' -- "$source")
    if [[ "$source_before" != "$source_after" ]]; then
        log "ERROR: source changed during copy; no destination was published: $source"
        exit 1
    fi
    if ! cmp -s -- "$source" "$temporary"; then
        log "ERROR: staged copy differs from source: $source"
        exit 1
    fi
done

for index in "${!sources[@]}"; do
    mv -fT -- "${temporary_files[$index]}" "${destinations[$index]}"
    checksum=$(sha256sum -- "${destinations[$index]}")
    log "Published ${destinations[$index]} (${checksum%% *})"
done
log "Copy job completed successfully."
