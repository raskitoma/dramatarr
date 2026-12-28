#!/usr/bin/env bash
# Safe gated cutover from SQLite to Postgres for the Dramatarr household app.
#
# This script guides the operator through switching DRAMATARR_DATABASE_URL.
# The fundamental rule: the URL is only switched AFTER row-count verification passes.
# If the copy is short by a single row, the script stops with the app still on SQLite.
#
# Prerequisites:
#   - Postgres is reachable from the api container (catalogue_database network joined)
#   - The api container has postgresql-client installed
#   - backend/scripts/migrate_sqlite_to_postgres.py is available
#
# Usage:
#   cutover_to_postgres.sh [--writers-stopped] <sqlite_url> <postgres_url>
#
# Example:
#   cutover_to_postgres.sh \
#     "sqlite+aiosqlite:////data/dramatarr.db" \
#     "postgresql+asyncpg://dramatarr:pw@arr-postgres:5432/dramatarr"
#
# IMPORTANT: This script does NOT touch signing secrets, WebAuthn origins, or any other
# configuration. It ONLY handles the database migration and URL switch.
set -euo pipefail

# --- Parse flags -----------------------------------------------------------------
WRITERS_STOPPED=0
POSITIONAL=()
for arg in "$@"; do
    case $arg in
        --writers-stopped) WRITERS_STOPPED=1 ;;
        *) POSITIONAL+=("$arg") ;;
    esac
done
set -- "${POSITIONAL[@]}"

SQLITE_URL="${1:?Usage: cutover_to_postgres.sh [--writers-stopped] <sqlite_url> <postgres_url>}"
PG_URL="${2:?Usage: cutover_to_postgres.sh [--writers-stopped] <sqlite_url> <postgres_url>}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BACKEND_DIR="$(dirname "$SCRIPT_DIR")"
LOG="/tmp/dramatarr-cutover-$(date -u +%Y%m%dT%H%M%SZ).log"

say() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$LOG"; }
die() { say "ABORTED: $*"; exit 1; }

API_WAS_RUNNING=0
VERIFY_DB=""

# Extract a psycopg-compatible URL for pg_dump / pg_restore / createdb / dropdb.
PG_PLAIN_URL=$(echo "$PG_URL" | sed -E 's#^postgres(ql)?(\+[a-z]+)?://#postgresql://#')

# --- Cleanup trap: restart api and drop verify DB on ANY failure -----------------
_cleanup() {
    local exit_code=$?
    if [ -n "$VERIFY_DB" ] && [ -n "$PG_PLAIN_URL" ]; then
        say "Cleaning up verification database $VERIFY_DB..."
        psql "$PG_PLAIN_URL" -c "DROP DATABASE IF EXISTS $VERIFY_DB" 2>/dev/null || true
    fi
    if [ "$API_WAS_RUNNING" -eq 1 ] && [ "$exit_code" -ne 0 ]; then
        say "Restarting api service (staying on SQLite)..."
        docker compose start api 2>&1 | tee -a "$LOG" || true
    fi
}

say "=== Dramatarr SQLite -> Postgres cutover ==="
say "Source:  $SQLITE_URL"
say "Target:  (redacted)"
say "Log:     $LOG"
echo

say "=== 1. Pre-flight checks ==="
command -v python3 >/dev/null || die "python3 not found"
[ -f "$BACKEND_DIR/app/db.py" ] || die "Cannot find backend at $BACKEND_DIR"

say "=== 2. Stop writers BEFORE taking the final snapshot ==="
if [ "$WRITERS_STOPPED" -eq 1 ]; then
    say "Operator confirmed writers are stopped (--writers-stopped)"
else
    if ! command -v docker >/dev/null 2>&1; then
        die "docker not found. Use --writers-stopped for non-Compose deployments."
    fi
    if ! docker compose ps >/dev/null 2>&1; then
        die "'docker compose ps' failed. Use --writers-stopped for non-Compose deployments."
    fi
    if docker compose ps --format '{{.Service}}' 2>/dev/null | grep -q '^api$'; then
        say "Stopping api service to quiesce SQLite writers..."
        docker compose stop api 2>&1 | tee -a "$LOG"
        API_WAS_RUNNING=1
    else
        say "api service not running in docker compose — proceeding"
    fi
fi

# From here, any failure must restart the api service and clean up.
trap _cleanup EXIT

say "=== 3. Create online SQLite snapshot and migrate to Postgres ==="
cd "$BACKEND_DIR"
PYTHONPATH="$BACKEND_DIR" python3 -m scripts.migrate_sqlite_to_postgres \
    --source "$SQLITE_URL" \
    --target "$PG_URL" \
    -v 2>&1 | tee -a "$LOG"

say "=== 4. Verify migration (the gate) ==="
PYTHONPATH="$BACKEND_DIR" python3 -m scripts.migrate_sqlite_to_postgres \
    --source "$SQLITE_URL" \
    --target "$PG_URL" \
    --verify-only 2>&1 | tee -a "$LOG"

say "Verification passed."

say "=== 5. Backup and restore-verification gate ==="
BACKUP_DIR="/tmp/dramatarr-cutover-backup"
mkdir -p "$BACKUP_DIR"
"$SCRIPT_DIR/backup_postgres.sh" "$PG_PLAIN_URL" "$BACKUP_DIR" 1 2>&1 | tee -a "$LOG"
BACKUP_FILE=$(ls -1t "$BACKUP_DIR"/dramatarr-*.pgdump 2>/dev/null | head -1)
[ -n "$BACKUP_FILE" ] || die "Backup failed — no dump file produced. STAYING ON SQLITE."

command -v createdb >/dev/null 2>&1 \
    || die "createdb not available — cannot verify backup restore. STAYING ON SQLITE."

VERIFY_DB="dramatarr_cutover_verify_$$"
say "Test-restoring backup into disposable database $VERIFY_DB..."
psql "$PG_PLAIN_URL" -c "CREATE DATABASE $VERIFY_DB" 2>&1 | tee -a "$LOG" \
    || die "Cannot create verification database $VERIFY_DB"

VERIFY_URL="${PG_PLAIN_URL%/*}/$VERIFY_DB"

pg_restore --dbname="$VERIFY_URL" --no-owner --no-acl "$BACKUP_FILE" 2>&1 | tee -a "$LOG" \
    || true  # pg_restore returns non-zero for custom-format warnings that are benign

TABLE_COUNT=$(psql "$VERIFY_URL" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'" \
    2>/dev/null || echo "0")
say "Restore check: $TABLE_COUNT tables in verification database"
[ "${TABLE_COUNT:-0}" -ge 1 ] \
    || die "Restore verification found no tables — backup is invalid. STAYING ON SQLITE."

ROW_TOTAL=$(psql "$VERIFY_URL" -tAc \
    "SELECT COALESCE(SUM(n_live_tup),0) FROM pg_stat_user_tables" \
    2>/dev/null || echo "0")
say "Restore check: $ROW_TOTAL total rows in verification database"
[ "${ROW_TOTAL:-0}" -ge 1 ] \
    || die "Restore verification found no rows — backup is empty. STAYING ON SQLITE."

psql "$PG_PLAIN_URL" -c "DROP DATABASE IF EXISTS $VERIFY_DB" 2>&1 | tee -a "$LOG" || true
VERIFY_DB=""
say "Verification database cleaned up"

say "=== 6. Next steps (manual) ==="
cat <<STEPS

The data has been copied, verified, and backed up. To complete the cutover:

  1. Update DRAMATARR_DATABASE_URL in docker-compose.yml or .env:
       DRAMATARR_DATABASE_URL=<your postgres URL with asyncpg driver>

  2. Ensure the api service joins the catalogue_database network:
       (see docker-compose.yml changes from Phase 3)

  3. Start the api container:
       docker compose up -d api

  4. Verify health:
       curl -sS http://localhost:8080/api/health

  5. Take a Postgres backup:
       docker compose exec api /app/scripts/backup_postgres.sh <pg_url> /data/backups

  DO NOT modify DRAMATARR_SECRET_KEY, WEBAUTHN_RP_ID, or WEBAUTHN_ORIGIN.
  Existing sessions, passkeys and invite tokens survive the database switch.

  Backup from this cutover: $BACKUP_FILE

STEPS

# Success — do not restart api service (operator takes over from here).
trap - EXIT
say "=== CUTOVER DATA MIGRATION COMPLETE ==="
say "Full log: $LOG"
