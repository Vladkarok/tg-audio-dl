#!/usr/bin/env bash
# Prove the bot image and the telegram-bot-api sidecar agree on where tracks live.
#
# The bot does not upload bytes. It hands the sidecar a file:// path into
# CACHE_DIR and the sidecar opens that path itself. If the sidecar cannot read,
# at the same path, a file the bot wrote, every upload fails.
#
# Run it from the compose project directory after the sidecar has been
# (re)created and BEFORE the bot is switched to the new image: a one-off
# container of the new image writes a probe file into CACHE_DIR, and the running
# sidecar must be able to read it. On failure it says what is wrong and exits
# non-zero, so the deploy stops while the old bot is still serving.
#
# The probe file is left in CACHE_DIR/.uploads; the bot's startup sweep removes
# everything there when it starts, which the deploy does next.
set -euo pipefail

out=$(docker compose run --rm --no-deps -T --entrypoint python3 bot - <<'PY'
import uuid

from src.config import get_settings

uploads = get_settings().CACHE_DIR.resolve() / ".uploads"
uploads.mkdir(parents=True, exist_ok=True)
probe = uploads / f"deploy-probe-{uuid.uuid4().hex}"
probe.write_text("ok")
print(probe)
PY
)
# The path is the last line; anything the image printed before it is noise.
probe=$(printf '%s\n' "$out" | tail -n 1)

if ! docker compose exec -T telegram-bot-api sh -c 'test -r "$1"' _ "$probe"; then
  {
    echo "The Bot API server cannot read $probe, which the bot just wrote."
    echo "The bot sends tracks as file:// paths, so both services must mount the"
    echo "cache at the same path (./cache -> /app/cache in docker-compose.yml) and"
    echo "CACHE_DIR in .env must be inside it. Not switching the bot."
  } >&2
  exit 1
fi
echo "Shared cache OK: the Bot API server can read $probe."
