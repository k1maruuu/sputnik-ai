#!/bin/sh
# One validated, atomic dump per UTC day. No secrets in command output.
set -eu
umask 077
dir=${BACKUP_DIR:-/backups}
mkdir -p "$dir"
backup() (
    day=$(date -u +%F)
    target="$dir/zaychik-$day.dump"
    [ ! -s "$target" ] || return 0
    tmp=$(mktemp "$dir/.zaychik-XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    trap 'exit 1' HUP INT TERM
    pg_dump --format=custom --no-owner --no-acl --file="$tmp" &&
        pg_restore --list "$tmp" >/dev/null && mv -f "$tmp" "$target" || return 1
    echo "backup.completed date=$day"
    find "$dir" -maxdepth 1 -type f -name 'zaychik-????-??-??.dump' -mtime +6 -delete
)
if [ "${1:-}" = once ]; then backup; exit; fi
while :; do
    if ! backup; then echo 'backup.failed' >&2; fi
    # Retry failures and recover missed days on startup; skip existing daily dump.
    sleep 3600 &
    wait $!
done
