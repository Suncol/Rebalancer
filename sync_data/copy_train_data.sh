#!/usr/bin/env bash

set -Eeuo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$script_dir/.." && pwd -P)
readonly script_dir repo_root
readonly TARGET_DIR="${TRADING_PIPELINE_TRAIN_TARGET_DIR:-$repo_root/train_data}"
readonly LOCK_FILE="${TARGET_DIR}/.copy_train_data.lock"
readonly SOURCES=(
    "/home/zhengzq/data_label/return_y.parquet"
    "/home/zhengzq/data_all/feature_pipeline/features/features_use_industry_true.parquet"
)

declare -a temporary_files=()

log() {
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" "$*"
}

cleanup() {
    if ((${#temporary_files[@]} > 0)); then
        rm -f -- "${temporary_files[@]}"
    fi
}
trap cleanup EXIT INT TERM

mkdir -p -- "$TARGET_DIR"
exec 9>"$LOCK_FILE"

if ! flock -n 9; then
    log "Another copy is still running; skipping this invocation."
    exit 0
fi

copy_atomically() {
    local source=$1
    local filename destination temporary source_before source_after

    if [[ ! -f "$source" || ! -r "$source" ]]; then
        log "ERROR: Source file is missing or unreadable: $source"
        return 1
    fi

    filename=$(basename -- "$source")
    destination="${TARGET_DIR}/${filename}"
    temporary="${TARGET_DIR}/.${filename}.tmp.$$"
    temporary_files+=("$temporary")
    source_before=$(stat -c '%s:%y' -- "$source")

    log "Copying $source to $destination"
    cp --reflink=auto --preserve=timestamps -- "$source" "$temporary"
    chmod 0664 "$temporary"

    source_after=$(stat -c '%s:%y' -- "$source")
    if [[ "$source_before" != "$source_after" ]]; then
        log "ERROR: Source changed during copy; keeping the existing destination: $source"
        return 1
    fi

    mv -fT -- "$temporary" "$destination"
    log "Updated $destination ($(stat -c '%s bytes' -- "$destination"))"
}

log "Copy job started."
for source in "${SOURCES[@]}"; do
    copy_atomically "$source"
done
log "Copy job completed successfully."
