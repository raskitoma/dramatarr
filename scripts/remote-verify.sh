#!/usr/bin/env bash
# Post-scan verification: report orphaned rows, then prove streaming works end to end.
#
#   ./remote-verify.sh [--cleanup] [compose-dir] [local-base] [public-base]
#
# Read-only by default. The orphan cleanup is always shown as a dry run; it is only APPLIED
# (rows deleted from the library database) when asked for explicitly:
#
#   --cleanup, --confirm-cleanup   apply the cleanup after the dry-run report
#   -h, --help                     show this text and exit
#
# Without the flag, an interactive terminal is asked to type "yes"; anything else, and every
# non-interactive run (cron, ssh without a tty, a pipe), skips the apply and carries on with
# the read-only checks. Flags may appear anywhere among the positional arguments.

set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: remote-verify.sh [--cleanup] [compose-dir] [local-base] [public-base]

Post-scan verification. Read-only unless --cleanup is given.

  compose-dir   directory holding docker-compose.yml  (default /mnt/apps/docker_data/dramatarr/src)
  local-base    API base reached from the host        (default http://127.0.0.1:8090)
  public-base   public origin, for the range checks   (default https://dramatarr.raskitoma.com)

  --cleanup, --confirm-cleanup
                APPLY the orphan cleanup after its dry-run report. This deletes rows.
                Without it the dry run is printed and the apply is skipped; an interactive
                terminal is asked to type "yes" first.
  -h, --help    show this help and exit
USAGE
}

APPLY_CLEANUP=0
ARGS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --cleanup|--confirm-cleanup) APPLY_CLEANUP=1 ;;
    -h|--help) usage; exit 0 ;;
    --) shift; while [ $# -gt 0 ]; do ARGS+=("$1"); shift; done; break ;;
    -*) echo "remote-verify.sh: unknown option: $1" >&2; usage >&2; exit 64 ;;
    *) ARGS+=("$1") ;;
  esac
  shift
done
if [ "${#ARGS[@]}" -gt 3 ]; then
  echo "remote-verify.sh: too many arguments" >&2
  usage >&2
  exit 64
fi

DIR="${ARGS[0]:-/mnt/apps/docker_data/dramatarr/src}"
BASE="${ARGS[1]:-http://127.0.0.1:8090}"
PUBLIC="${ARGS[2]:-https://dramatarr.raskitoma.com}"
cd "$DIR"

TOKEN=$(docker compose exec -T api python - <<'PY' | tr -d '\r'
import asyncio, hashlib, secrets
from sqlalchemy import select
from app.db import get_sessionmaker
from app.models import AuthSession, User
from app.utils.time import in_days

async def main():
    async with get_sessionmaker()() as session:
        user = (await session.execute(select(User))).scalars().first()
        raw = secrets.token_urlsafe(32)
        session.add(AuthSession(user_id=user.id,
                                token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                                expires_at=in_days(1)))
        await session.commit()
        print(raw)

asyncio.run(main())
PY
)
C="dramatarr_session=$TOKEN"

cleanup_session() {
  docker compose exec -T api python - "$TOKEN" <<'PY' >/dev/null 2>&1 || true
import asyncio, hashlib, sys
from sqlalchemy import delete
from app.db import get_sessionmaker
from app.models import AuthSession
async def main():
    async with get_sessionmaker()() as s:
        await s.execute(delete(AuthSession).where(
            AuthSession.token_hash == hashlib.sha256(sys.argv[1].encode()).hexdigest()))
        await s.commit()
asyncio.run(main())
PY
}
trap cleanup_session EXIT

echo "=== CLEANUP (dry run) ==="
curl -sS -b "$C" -H 'Content-Type: application/json' -X POST "$BASE/api/library/cleanup" \
  -d '{"dryRun":true}' | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(f\"  would remove: {d['removedEpisodes']} episode(s), {d['removedMediaFiles']} file row(s)\")
print(f\"  series that would disappear: {d['removedSeries'] or 'none'}\")"

# The apply deletes rows, so it never runs on the strength of the script's name alone.
if [ "$APPLY_CLEANUP" -ne 1 ] && [ -t 0 ] && [ -t 1 ]; then
  printf '  Apply this cleanup now? Type "yes" to delete those rows: '
  read -r answer || answer=""
  if [ "$answer" = "yes" ]; then APPLY_CLEANUP=1; fi
fi

if [ "$APPLY_CLEANUP" -eq 1 ]; then
  echo "  applying…"
  curl -sS -b "$C" -H 'Content-Type: application/json' -X POST "$BASE/api/library/cleanup" \
    -d '{"dryRun":false}' | python3 -c "
import sys, json
d = json.load(sys.stdin)
print(f\"  removed: {d['removedEpisodes']} episode(s), {d['removedMediaFiles']} file row(s)\")"
else
  echo "  cleanup skipped: nothing was removed. Re-run with --cleanup to apply it."
fi

echo
echo "=== LIBRARY STATE ==="
curl -sS -b "$C" "$BASE/api/admin/stats" | python3 -c "
import sys, json
d = json.load(sys.stdin)
for k in ('seriesCount','episodeCount','availableEpisodeCount','unmatchedCount'):
    print(f'  {k:24} {d[k]}')"

echo
echo "=== SERIES AS THE UI SEES IT ==="
SLUG=$(curl -sS -b "$C" "$BASE/api/library/series" | python3 -c "
import sys, json
d = json.load(sys.stdin)
for s in d['items']:
    print(f\"  {s['title']!r}  {s['availableEpisodeCount']} available  progress={s['progressPercent']}%\",
          file=sys.stderr)
print(d['items'][0]['slug'] if d['items'] else '')")

EP=$(curl -sS -b "$C" "$BASE/api/library/series/$SLUG" | python3 -c "
import sys, json
d = json.load(sys.stdin)
e = d['seasons'][0]['episodes'][0]
print(f\"  first episode: E{e['episodeNumber']} available={e['available']} directPlay={e['directPlayOk']} runtime={e['runtimeSeconds']}s\", file=sys.stderr)
print(e['id'])")

echo
echo "=== EPISODE DETAIL ==="
curl -sS -b "$C" "$BASE/api/library/episodes/$EP" | python3 -c "
import sys, json
d = json.load(sys.stdin)
for k in ('episodeNumber','durationSeconds','width','height','videoCodec','audioCodec','container','directPlayOk','streamUrl'):
    print(f'  {k:18} {d.get(k)}')"

echo
echo "=== RANGE REQUESTS ON A REAL EPISODE, THROUGH THE PUBLIC DOMAIN ==="
for r in "bytes=0-1023" "bytes=-500" "bytes=999999999-"; do
  printf '  %-20s ' "$r"
  curl -sS --max-time 25 -b "$C" -o /dev/null -D- -H "Range: $r" "$PUBLIC/api/stream/$EP" 2>/dev/null \
    | grep -iE '^(HTTP|content-range)' | tr -d '\r' | tr '\n' ' '
  echo
done
printf '  %-20s ' "no range"
curl -sS --max-time 25 -b "$C" -o /dev/null -w 'HTTP %{http_code}  %{content_type}  %{size_download} bytes\n' "$PUBLIC/api/stream/$EP" 2>/dev/null || echo "failed"
