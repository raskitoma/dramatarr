#!/usr/bin/env bash
# One-time Google sign-in for the FreeDrama (freedrama.ai) Chrome profile, and a check of it.
#
# FreeDrama locks most episodes of a BlinkDrama or Melolo title behind a signed-in account.
# The downloader keeps that sign-in in its own Docker volume, separate from the Dramafren
# profile (which holds Dramafren's cf_clearance). This script never types a password and never
# signs in by itself: it opens a real Chrome on that volume, which YOU drive over VNC.
#
# Usage (on the Docker host, from the repository root):
#   docker compose stop downloader                  # nothing else may hold the profile
#   downloader/scripts/freedrama-login.sh login     # then follow the printed steps
#   downloader/scripts/freedrama-login.sh verify    # prints {"signedIn":true,...}, exit 0
#   docker compose start downloader
#
# Safety:
#   - The VNC port is published on 127.0.0.1 only; reach it through an SSH tunnel.
#   - A one-time VNC password is generated for each run and printed once.
#   - Only the FreeDrama profile volume is mounted. No staging, library or Dramafren profile.
#   - The container is removed when Chrome exits (--rm). Close Chrome from its menu so the
#     profile is flushed cleanly; killing the container can lose the fresh sign-in.
#
# Settings (environment):
#   FREEDRAMA_VOLUME   profile volume    (default: dramatarr_downloader_freedrama_profile)
#   DOWNLOADER_IMAGE   downloader image  (default: dramatarr-downloader)
#   DRAMATARR_UID/GID  owner of profile  (default: 1000/1000, as in docker-compose.yml)
#   VNC_PORT           host port, bound to 127.0.0.1 (default: 5900)
set -euo pipefail

VOLUME="${FREEDRAMA_VOLUME:-dramatarr_downloader_freedrama_profile}"
IMAGE="${DOWNLOADER_IMAGE:-dramatarr-downloader}"
OWNER_UID="${DRAMATARR_UID:-1000}"
OWNER_GID="${DRAMATARR_GID:-1000}"
VNC_PORT="${VNC_PORT:-5900}"
PROFILE=/app/.chrome-profile-freedrama
NAME=dramatarr-freedrama-login

die() { echo "freedrama-login: $*" >&2; exit 1; }

preflight() {
  command -v docker >/dev/null || die "docker is not installed"
  command -v openssl >/dev/null || die "openssl is not installed (needed for the VNC password)"
  [[ "$OWNER_UID" =~ ^[0-9]+$ && "$OWNER_GID" =~ ^[0-9]+$ ]] || die "DRAMATARR_UID/GID must be numeric"
  [[ "$VNC_PORT" =~ ^[0-9]+$ ]] || die "VNC_PORT must be numeric"
  docker image inspect "$IMAGE" >/dev/null 2>&1 \
    || die "image $IMAGE not found; build/deploy the stack first (docker compose build downloader)"
  # Compose creates the volume on `up`. Creating it here would leave it without Compose's
  # labels, and Compose would then warn about (and refuse to adopt) a foreign volume.
  docker volume inspect "$VOLUME" >/dev/null 2>&1 \
    || die "volume $VOLUME not found; run 'docker compose up -d downloader' once, then stop it"
  local users
  users="$(docker ps -q --filter "volume=$VOLUME")"
  [[ -z "$users" ]] || die "the profile is in use by a running container ($(docker ps --filter "volume=$VOLUME" --format '{{.Names}}' | tr '\n' ' ')); run 'docker compose stop downloader' first"
}

login() {
  preflight
  local password
  # No `tr </dev/urandom | head` pipeline: head closing the pipe kills tr with SIGPIPE, and
  # under `set -o pipefail` that 141 aborts the script before anything is printed.
  password="$(openssl rand -hex 6)"
  cat <<EOF

FreeDrama sign-in
-----------------
1. From your own computer, open a tunnel to this host:
       ssh -N -L ${VNC_PORT}:127.0.0.1:${VNC_PORT} <this-host>
2. Connect a VNC client to localhost:${VNC_PORT}   (macOS: open vnc://localhost:${VNC_PORT})
   One-time VNC password: ${password}
3. In that Chrome, on https://freedrama.ai, choose Sign in -> Google and finish the sign-in.
4. Close Chrome from its menu (or Ctrl+Shift+Q). The container then exits by itself.
5. Run: $0 verify

Starting (installing the VNC server into this throwaway container takes a minute)...
EOF
  docker run --rm -it --name "$NAME" \
    --user 0:0 --shm-size 2g \
    -p "127.0.0.1:${VNC_PORT}:5900" \
    -e VNC_PASSWORD="$password" -e OWNER="${OWNER_UID}:${OWNER_GID}" \
    -e OWNER_UID="$OWNER_UID" -e OWNER_GID="$OWNER_GID" -e PROFILE="$PROFILE" \
    --mount "type=volume,source=${VOLUME},target=${PROFILE}" \
    --entrypoint bash "$IMAGE" -c '
      set -euo pipefail
      apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends x11vnc >/dev/null
      Xvfb :99 -screen 0 1280x900x24 -nolisten tcp >/dev/null 2>&1 &
      sleep 1
      x11vnc -storepasswd "$VNC_PASSWORD" /tmp/vncpass >/dev/null 2>&1
      unset VNC_PASSWORD
      x11vnc -display :99 -rfbport 5900 -rfbauth /tmp/vncpass -forever -shared -quiet -bg -o /tmp/x11vnc.log
      # Clear a stale lock left by a killed run, then hand the profile to the runtime user.
      rm -f "$PROFILE"/SingletonLock "$PROFILE"/SingletonSocket "$PROFILE"/SingletonCookie
      chown -R "$OWNER" "$PROFILE"
      echo "VNC is up. Waiting for Chrome to be closed..."
      # A plain, unautomated Chrome: no DevTools protocol attached while Google is signing in.
      setpriv --reuid "$OWNER_UID" --regid "$OWNER_GID" --clear-groups \
        env HOME=/app/.home DISPLAY=:99 /usr/local/bin/dramadown-browser \
          --user-data-dir="$PROFILE" --no-first-run --no-default-browser-check \
          --no-sandbox --disable-dev-shm-usage --window-size=1280,900 \
          https://freedrama.ai/en || true
      chown -R "$OWNER" "$PROFILE"
      echo "Chrome closed; profile saved."
    '
}

verify() {
  preflight
  # Runs the downloader image as the runtime user, opens freedrama.ai on the profile and reads
  # its own ssr-state. Prints only signedIn and the sign-in providers, never account details.
  docker run --rm --user "${OWNER_UID}:${OWNER_GID}" --shm-size 2g \
    -e FREEDRAMA_CHROME_USER_DATA_DIR="$PROFILE" \
    --mount "type=volume,source=${VOLUME},target=${PROFILE}" \
    "$IMAGE" node -e '
      require("./src/freedrama").checkFreedramaSession()
        .then(r => { console.log(JSON.stringify({ signedIn: r.signedIn, providers: r.providers })); process.exit(r.signedIn ? 0 : 1); })
        .catch(e => { console.error("check failed:", e.message); process.exit(2); });
    '
}

case "${1:-}" in
  login) login ;;
  verify) verify ;;
  *) sed -n '2,20p' "$0"; exit 64 ;;
esac
