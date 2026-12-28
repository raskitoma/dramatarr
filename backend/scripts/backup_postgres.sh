#!/usr/bin/env bash
# Postgres backup using pg_dump with custom format, verification, and optional retention.
#
# Usage:
#   backup_postgres.sh <pg_url> <dest_dir> [keep_count]
#
# Example:
#   backup_postgres.sh "postgresql://dramatarr:pw@localhost:5432/dramatarr" /data/backups 7
set -euo pipefail

PG_URL="${1:?Usage: backup_postgres.sh <pg_url> <dest_dir> [keep_count]}"
DEST_DIR="${2:?Usage: backup_postgres.sh <pg_url> <dest_dir> [keep_count]}"
KEEP="${3:-7}"

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
TARGET="$DEST_DIR/dramatarr-$STAMP.pgdump"
TMP="$TARGET.tmp"

mkdir -p "$DEST_DIR"

say() { echo "[$(date -u +%H:%M:%S)] $*"; }

say "Starting pg_dump -> $TARGET"
pg_dump "$PG_URL" --format=custom --file="$TMP"

say "Verifying with pg_restore --list"
pg_restore --list "$TMP" > /dev/null

say "Atomic move"
mv "$TMP" "$TARGET"

BYTES=$(stat -f%z "$TARGET" 2>/dev/null || stat --printf=%s "$TARGET" 2>/dev/null || echo "unknown")
say "Backup verified: $TARGET ($BYTES bytes)"

# Retention pruning
if [ "$KEEP" -gt 0 ]; then
    BACKUPS=$(ls -1t "$DEST_DIR"/dramatarr-*.pgdump 2>/dev/null || true)
    COUNT=$(echo "$BACKUPS" | grep -c . || true)
    if [ "$COUNT" -gt "$KEEP" ]; then
        echo "$BACKUPS" | tail -n +"$((KEEP + 1))" | while read -r old; do
            say "Pruning: $(basename "$old")"
            rm -f "$old"
        done
    fi
fi

say "Done. Backups in $DEST_DIR: $(ls -1 "$DEST_DIR"/dramatarr-*.pgdump 2>/dev/null | wc -l | tr -d ' ')"
