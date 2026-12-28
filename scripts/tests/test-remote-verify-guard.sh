#!/usr/bin/env bash
# Proves scripts/remote-verify.sh never applies the library cleanup unless asked to.
#
#   bash scripts/tests/test-remote-verify-guard.sh
#
# Nothing here reaches a server or a container. Stub `docker` and `curl` executables are put
# first on PATH; the curl stub records every invocation to a log and answers with canned JSON,
# and the assertions read that log. Runs with the stock bash on macOS.

set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$HERE/../remote-verify.sh"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/remote-verify-guard.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

STUBS="$WORK/bin"
COMPOSE="$WORK/compose"
LOG="$WORK/curl.log"
OUT="$WORK/out.txt"
mkdir -p "$STUBS" "$COMPOSE"

cat > "$STUBS/docker" <<'STUB'
#!/usr/bin/env bash
# Swallow the heredoc program; the first call is expected to print a session token.
cat >/dev/null
echo "stub-session-token"
STUB

cat > "$STUBS/curl" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CURL_LOG"
url=""
for arg in "$@"; do
  case "$arg" in
    http://*|https://*) url="$arg" ;;
    -D-) printf 'HTTP/1.1 206 Partial Content\r\ncontent-range: bytes 0-1023/4096\r\n\r\n'; exit 0 ;;
    -w) echo "HTTP 200  video/mp4  4096 bytes"; exit 0 ;;
  esac
done
case "$url" in
  */api/library/cleanup)
    echo '{"removedEpisodes":2,"removedMediaFiles":3,"removedSeries":["Gone"]}' ;;
  */api/admin/stats)
    echo '{"seriesCount":1,"episodeCount":1,"availableEpisodeCount":1,"unmatchedCount":0}' ;;
  */api/library/series)
    echo '{"items":[{"title":"A Show","slug":"a-show","availableEpisodeCount":1,"progressPercent":0}]}' ;;
  */api/library/series/*)
    echo '{"seasons":[{"episodes":[{"id":"ep1","episodeNumber":1,"available":true,"directPlayOk":true,"runtimeSeconds":72}]}]}' ;;
  */api/library/episodes/*)
    echo '{"episodeNumber":1,"durationSeconds":72,"streamUrl":"/api/stream/ep1"}' ;;
  *) echo '{}' ;;
esac
STUB
chmod +x "$STUBS/docker" "$STUBS/curl"

failures=0
fail() { echo "  FAIL: $*"; failures=$((failures + 1)); }
pass() { echo "  ok:   $*"; }

# run <args...> — non-interactive (stdin is not a terminal), stubs first on PATH.
run() {
  : > "$LOG"
  PATH="$STUBS:$PATH" CURL_LOG="$LOG" bash "$SCRIPT" "$@" > "$OUT" 2>&1 < /dev/null
  STATUS=$?
}

count() { grep -c -- "$1" "$LOG" 2>/dev/null || true; }

expect_status() {
  if [ "$STATUS" -eq "$1" ]; then pass "$2 exits $1"; else fail "$2: exit $STATUS, wanted $1"; cat "$OUT"; fi
}
expect_count() { # pattern wanted label
  local got; got="$(count "$1")"
  if [ "$got" -eq "$2" ]; then pass "$3"; else fail "$3 (saw $got, wanted $2)"; cat "$LOG"; fi
}
expect_output() { # pattern label
  if grep -q -- "$1" "$OUT"; then pass "$2"; else fail "$2"; cat "$OUT"; fi
}

echo "default invocation is read-only"
run "$COMPOSE" "http://stub.local:1" "https://public.stub"
expect_status 0 "default run"
expect_count '"dryRun":true' 1 "sends the dry run once"
expect_count '"dryRun":false' 0 "never sends dryRun:false"
expect_output "cleanup skipped" "says the cleanup was skipped"
expect_count 'http://stub.local:1/api/admin/stats' 1 "still runs the read-only checks against local-base"
expect_count 'https://public.stub/api/stream/ep1' 4 "still runs the range checks against public-base"

echo "--cleanup applies"
run --cleanup "$COMPOSE" "http://stub.local:1" "https://public.stub"
expect_status 0 "--cleanup run"
expect_count '"dryRun":true' 1 "still reports the dry run first"
expect_count '"dryRun":false' 1 "sends dryRun:false exactly once"

echo "--confirm-cleanup is the same switch, and flags may follow the positionals"
run "$COMPOSE" "http://stub.local:1" --confirm-cleanup "https://public.stub"
expect_status 0 "--confirm-cleanup run"
expect_count '"dryRun":false' 1 "sends dryRun:false exactly once"
expect_count 'https://public.stub/api/stream/ep1' 4 "positionals keep their order around a flag"

echo "--help and a mistyped flag touch nothing"
run --help
expect_status 0 "--help"
expect_output "Usage: remote-verify.sh" "prints usage"
expect_count '.' 0 "makes no request"
run --clean-up "$COMPOSE"
expect_status 64 "unknown flag"
expect_count '.' 0 "makes no request"

if [ "$failures" -gt 0 ]; then
  echo "FAILED: $failures assertion(s)"
  exit 1
fi
echo "PASSED"
