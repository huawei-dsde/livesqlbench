#!/usr/bin/env bash
# Load data/aurora/<db>/{schema,comments}.sql into Postgres or Aurora.
#
# Safe to rerun: each file loads completely or not at all, and finished
# databases are only checked. Nothing is dropped.
#
# Usage (password from ~/.pgpass or PGPASSWORD):
#   PGHOST=<writer-endpoint> aws_context/load_schema.sh            # all databases
#   PGHOST=<writer-endpoint> aws_context/load_schema.sh solar_panel_large
set -uo pipefail

: "${PGHOST:?Set PGHOST to the writer endpoint}"
# Not read from PGPORT, which is often set for a local database.
export PGHOST PGPORT="${AURORA_PORT:-5432}" PGUSER="${PGUSER:-dbadmin}"
export PGSSLMODE="${PGSSLMODE:-require}" PGCONNECT_TIMEOUT=15
cd "$(dirname "$0")/../data/aurora" || exit 1

query() { psql -w -v ON_ERROR_STOP=1 -qAt -F/ -d "$1" -c "$2"; }
# Sent as one request, so it is fast and runs in a single transaction.
load() { query "$1" "$(cat "$2")" >/dev/null; }

COUNTS="SELECT
  (SELECT count(*) FROM pg_tables WHERE schemaname = 'public'),
  (SELECT count(*) FROM pg_constraint
    WHERE contype = 'f' AND connamespace = 'public'::regnamespace),
  (SELECT count(*) FROM pg_description d JOIN pg_class c ON c.oid = d.objoid
    WHERE d.classoid = 'pg_class'::regclass AND d.objsubid > 0
    AND c.relnamespace = 'public'::regnamespace)"

load_db() {
  local db=$1 exists got want
  want="$(grep -c '^CREATE TABLE' "$db/schema.sql")/$(grep -c 'FOREIGN KEY' "$db/schema.sql")/$(grep -c '^COMMENT ON COLUMN' "$db/comments.sql")"
  exists=$(query postgres "SELECT count(*) FROM pg_database WHERE datname = '$db'") || return 1
  if [ "$exists" = 0 ]; then query postgres "CREATE DATABASE $db" || return 1; fi
  got=$(query "$db" "$COUNTS") || return 1
  if [ "$got" != "$want" ]; then
    case $got in 0/*) load "$db" "$db/schema.sql" || return 1 ;; esac
    load "$db" "$db/comments.sql" || return 1
    got=$(query "$db" "$COUNTS") || return 1
  fi
  echo "$db: tables/foreign keys/comments $got (expected $want)"
  [ "$got" = "$want" ]
}

query postgres "SELECT 1" >/dev/null || {
  echo "Cannot connect to $PGHOST:$PGPORT. Some networks block port $PGPORT: try another one."; exit 1; }
[ $# -gt 0 ] || set -- *
failed=()
for db in "$@"; do load_db "$db" || failed+=("$db"); done
if [ ${#failed[@]} -gt 0 ]; then echo "FAILED: ${failed[*]}"; exit 1; fi
echo "All $# databases loaded."
