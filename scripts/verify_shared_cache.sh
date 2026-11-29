#!/usr/bin/env bash
# Prove the bot image and the telegram-bot-api sidecar agree on where tracks live.
#
# The bot does not upload bytes. It hands the sidecar a file:// path into
# CACHE_DIR and the sidecar opens that path itself. If the sidecar cannot read,
# at the same path, a file the bot wrote, every upload fails.
#
# Run it from the compose project directory after `docker compose pull` and
# BEFORE anything running is recreated. Both halves use one-off containers built
# from the configuration about to be deployed: a container of the new bot image
# writes a probe file into CACHE_DIR, and a container of the sidecar, with the
# sidecar's new mounts, must read it. Nothing running is touched, so on failure
# the deploy stops with the current bot and sidecar still serving.
#
# Every docker command gets an explicit stdin. deploy.sh runs its remote steps
# as `bash -s` over ssh, so an inherited stdin is the rest of the deploy script:
# a command that reads it (`docker compose exec/run` without </dev/null do)
# silently swallows every step after this one.
#
# The probe file is left in CACHE_DIR/.uploads; the bot's startup sweep removes
# everything there when it starts, which the deploy does next.
set -euo pipefail

if ! out=$(docker compose run --rm --no-deps -T --entrypoint python3 bot - <<'PY'
import uuid

from src.config import get_settings

uploads = get_settings().CACHE_DIR.resolve() / ".uploads"
uploads.mkdir(parents=True, exist_ok=True)
probe = uploads / f"deploy-probe-{uuid.uuid4().hex}"
probe.write_text("ok")
print(probe)
PY
); then
  {
    echo "Could not run the new bot image to write a probe into CACHE_DIR."
    echo "Usually .env no longer validates, or ./cache is not writable by UID 10001."
    echo "Nothing has been recreated yet."
  } >&2
  exit 1
fi
# The path is the last line; anything the image printed before it is noise.
probe=$(printf '%s\n' "$out" | tail -n 1)

# Read as the server's own user, not root: the image's entrypoint drops to
# telegram-bot-api before starting the server, and root would read anything.
# A failed read exits 3, so it cannot be confused with compose itself failing.
status=0
docker compose run --rm --no-deps -T --user telegram-bot-api --entrypoint sh \
  telegram-bot-api -c 'test -r "$1" || exit 3' _ "$probe" </dev/null || status=$?

case $status in
  0)
    echo "Shared cache OK: the Bot API server can read $probe."
    ;;
  3)
    {
      echo "The Bot API server could not read $probe, which the bot just wrote."
      echo "The bot sends tracks as file:// paths, so both services must mount the"
      echo "cache at the same path (./cache -> /app/cache in docker-compose.yml),"
      echo "CACHE_DIR in .env must be inside it, and the server's group must be able"
      echo "to read it (scripts/grant_sidecar_cache_access.sh). Nothing has been"
      echo "recreated yet."
    } >&2
    exit 1
    ;;
  *)
    echo "Could not start a sidecar container to check the mount (exit $status). Nothing has been recreated yet." >&2
    exit 1
    ;;
esac
