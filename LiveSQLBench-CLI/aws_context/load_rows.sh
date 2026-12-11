#!/usr/bin/env bash
# Load the rows of one database from data/postgre_table_dumps_large/<db>_template
# into Aurora, after aws_context/load_schema.sh has created its tables.
#
# Safe to rerun: tables that already have rows are only checked.
#
# Usage (password from ~/.pgpass or PGPASSWORD):
#   PGHOST=<writer-endpoint> aws_context/load_rows.sh solar_panel_large
set -uo pipefail

: "${PGHOST:?Set PGHOST to the writer endpoint}"
db="${1:?Usage: load_rows.sh <db>}"
# Not read from PGPORT, which is often set for a local database.
export PGHOST PGPORT="${AURORA_PORT:-5432}" PGUSER="${PGUSER:-dbadmin}"
export PGSSLMODE="${PGSSLMODE:-require}" PGCONNECT_TIMEOUT=15
dir="$(dirname "$0")/../data/postgre_table_dumps_large/${db}_template"
[ -d "$dir" ] || { echo "No dump at $dir" >&2; exit 1; }

query() { psql -w -v ON_ERROR_STOP=1 -qAt -d "$db" -c "$1"; }
# Each batch is one request. Replica mode skips foreign key checks for this
# session only, so tables can load in any order.
send() { query "SET session_replication_role = replica; $(cat "$1")" >/dev/null; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
failed=0

for f in "$dir"/*.sql; do
  table="$(basename "$f" .sql)"
  # *_full.sql files repeat every table's rows; enum_definitions.sql is empty.
  case "$table" in *_full | enum_definitions) continue ;; esac
  grep '^INSERT INTO ' "$f" > "$tmp/rows.sql"
  want=$(wc -l < "$tmp/rows.sql" | tr -d ' ')
  have=$(query "SELECT count(*) FROM public.\"$table\"") || { failed=1; continue; }

  if [ "$have" = 0 ] && [ "$want" != 0 ]; then
    rm -f "$tmp"/batch.*
    # Batches under macOS's 1 MB argument limit, split on whole rows.
    awk -v out="$tmp/batch." '
      { if (n == 0 || size + length($0) > 900000) { n++; size = 0 }
        size += length($0) + 1; print > sprintf("%s%04d", out, n) }
    ' "$tmp/rows.sql"
    ok=1
    for b in "$tmp"/batch.*; do send "$b" || { ok=0; break; }; done
    if [ "$ok" = 0 ]; then
      # Leave the table empty so a rerun starts it again.
      query "TRUNCATE public.\"$table\" CASCADE" >/dev/null
      echo "$table: FAILED, emptied for a rerun"; failed=1; continue
    fi
    have=$(query "SELECT count(*) FROM public.\"$table\"")
  fi

  if [ "$have" = "$want" ]; then echo "$table: $have rows"
  else echo "$table: $have rows, expected $want"; failed=1; fi
done

query "ANALYZE" >/dev/null
[ "$failed" = 0 ] && echo "All rows loaded into $db." || { echo "Some tables failed."; exit 1; }
