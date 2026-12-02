#!/bin/sh
# Stop app and backup service first. Restore a named dump into an existing DB.
set -eu
if [ "$#" -ne 2 ] || [ "$2" != '--confirm-restore' ]; then
    echo 'Usage: restore.sh zaychik-YYYY-MM-DD.dump --confirm-restore' >&2
    exit 2
fi
case "$1" in zaychik-????-??-??.dump) ;; *) echo 'Invalid backup filename' >&2; exit 2;; esac
case "$1" in */*) exit 2;; esac
file="${BACKUP_DIR:-/backups}/$1"
test -s "$file"
pg_restore --list "$file" >/dev/null
pg_restore --clean --if-exists --no-owner --no-acl --exit-on-error --single-transaction --dbname="$PGDATABASE" "$file"
echo 'restore.completed'
