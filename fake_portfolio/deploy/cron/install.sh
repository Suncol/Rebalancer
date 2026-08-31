#!/usr/bin/env bash

set -Eeuo pipefail

readonly script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly template="$script_dir/fake-portfolio-eod.crontab"
readonly runner="$script_dir/run_eod_event.py"
readonly permission_helper_source="$script_dir/level2_permission_helper.py"
readonly permission_helper_dir="/usr/local/libexec/trading-pipeline"
readonly permission_helper="$permission_helper_dir/fake-portfolio-level2-permissions"
readonly begin_marker="# BEGIN trading_pipeline fake portfolio EOD"
readonly end_marker="# END trading_pipeline fake portfolio EOD"

temporary_dir=$(mktemp -d)
cleanup() {
    rm -rf -- "$temporary_dir"
}
trap cleanup EXIT INT TERM

current="$temporary_dir/current.crontab"
error_file="$temporary_dir/crontab.error"
stripped="$temporary_dir/stripped.crontab"
candidate="$temporary_dir/candidate.crontab"

if [[ ! -x /home/sunc/code/Rebalancer/.venv/bin/python ]]; then
    printf 'ERROR: repository virtualenv Python is not executable\n' >&2
    exit 1
fi
if [[ ! -x "$runner" ]]; then
    printf 'ERROR: fake portfolio cron runner is not executable: %s\n' "$runner" >&2
    exit 1
fi
if [[ ! -f "$template" ]]; then
    printf 'ERROR: crontab template is missing: %s\n' "$template" >&2
    exit 1
fi
if [[ ! -f "$permission_helper_source" || -L "$permission_helper_source" ]]; then
    printf 'ERROR: Level 2 permission helper source is missing or is a symlink: %s\n' \
        "$permission_helper_source" >&2
    exit 1
fi

# Never execute the user-writable source as root. Install an immutable runtime copy first.
/usr/bin/sudo -n -- /usr/bin/install -d -o root -g root -m 0755 \
    "$permission_helper_dir"
/usr/bin/sudo -n -- /usr/bin/install -o root -g root -m 0755 \
    "$permission_helper_source" "$permission_helper"
trusted_owner=$(/usr/bin/stat -c '%u:%g' -- /usr/local/libexec)
helper_dir_metadata=$(/usr/bin/stat -c '%u:%g:%a' -- "$permission_helper_dir")
helper_metadata=$(/usr/bin/stat -c '%u:%g:%a:%h' -- "$permission_helper")
if [[ "$helper_dir_metadata" != "$trusted_owner:755" ]]; then
    printf 'ERROR: installed helper directory has unsafe metadata: %s\n' \
        "$helper_dir_metadata" >&2
    exit 1
fi
if [[ "$helper_metadata" != "$trusted_owner:755:1" ]]; then
    printf 'ERROR: installed Level 2 permission helper has unsafe metadata: %s\n' \
        "$helper_metadata" >&2
    exit 1
fi
if [[ -w "$permission_helper_dir" || -w "$permission_helper" ]]; then
    printf 'ERROR: accounting user can modify the privileged helper installation\n' >&2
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
printf 'Installed managed fake portfolio EOD crontab block:\n'
crontab -l | awk -v begin="$begin_marker" -v end="$end_marker" '
    $0 == begin { managed = 1 }
    managed { print }
    $0 == end { managed = 0 }
'
