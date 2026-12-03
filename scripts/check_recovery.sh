#!/bin/sh
# Destructive ONLY to the dedicated, disposable acceptance project.
set -eu
compose() { docker compose -p zaychik-acceptance -f compose.test.yaml "$@"; }
redis() { compose exec -T redis redis-cli --raw "$@"; }
psql() { compose exec -T -e PGPASSWORD=localtest_only db psql -h localhost -U zaychik_test -v ON_ERROR_STOP=1 -At "$@"; }

# Redis must retain a synthetic key across a restart with AOF enabled.
key="stage11:recovery:$$"
redis SET "$key" acceptance >/dev/null
sleep 2
compose restart redis
compose up -d --wait redis
test "$(redis GET "$key")" = acceptance
redis DEL "$key" >/dev/null

# Back up synthetic acceptance DB and restore into a DIFFERENT disposable DB.
backup_dir=$(compose exec -T db mktemp -d /tmp/stage11-backup-XXXXXX)
trap 'compose exec -T db rm -rf "$backup_dir"' EXIT
filename="zaychik-$(compose exec -T db date -u +%F).dump"
compose exec -T -e PGHOST=localhost -e PGUSER=zaychik_test -e PGPASSWORD=localtest_only \
    -e PGDATABASE=zaychik_test -e BACKUP_DIR="$backup_dir" db sh -s -- once < scripts/backup.sh
psql -d zaychik_test -c 'DROP DATABASE IF EXISTS zaychik_restore_test'
psql -d zaychik_test -c 'CREATE DATABASE zaychik_restore_test'
compose exec -T -e PGHOST=localhost -e PGUSER=zaychik_test -e PGPASSWORD=localtest_only \
    -e PGDATABASE=zaychik_restore_test -e BACKUP_DIR="$backup_dir" \
    db sh -s -- "$filename" --confirm-restore < scripts/restore.sh
for query in 'SELECT version_num FROM alembic_version' 'SELECT count(*) FROM users' \
    'SELECT count(*) FROM task_occurrences' 'SELECT count(*) FROM agent_operations' \
    "SELECT extversion FROM pg_extension WHERE extname='vector'"; do
    expected=$(psql -d zaychik_test -c "$query")
    test -n "$expected"
    test "$(psql -d zaychik_restore_test -c "$query")" = "$expected"
done
psql -d zaychik_test -c 'DROP DATABASE zaychik_restore_test'
echo 'Redis restart and PostgreSQL backup/restore: PASS'
