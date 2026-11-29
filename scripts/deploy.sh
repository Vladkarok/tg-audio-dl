#!/usr/bin/env bash
set -euo pipefail

target_alias="${DEPLOY_SSH_ALIAS:-tg-audio-dl-vprojects}"
app_dir="${DEPLOY_APP_DIR:-/home/vladkarok/youtube-download-bot}"

if [[ -z "${REPO_OWNER:-}" ]]; then
  echo "REPO_OWNER is required" >&2
  exit 1
fi

if [[ -z "${GHCR_IMAGE:-}" ]]; then
  echo "GHCR_IMAGE is required" >&2
  exit 1
fi

quote() {
  printf "%q" "$1"
}

ssh "$target_alias" "mkdir -p $(quote "$app_dir")/scripts $(quote "$app_dir")/cache"
scp docker-compose.yml "$target_alias:$(quote "$app_dir")/docker-compose.yml"
scp .env.example "$target_alias:$(quote "$app_dir")/.env.example"
scp scripts/smoke_test.py "$target_alias:$(quote "$app_dir")/scripts/smoke_test.py"
scp scripts/verify_shared_cache.sh "$target_alias:$(quote "$app_dir")/scripts/verify_shared_cache.sh"
scp scripts/grant_sidecar_cache_access.sh "$target_alias:$(quote "$app_dir")/scripts/grant_sidecar_cache_access.sh"

if [[ -n "${GHCR_TOKEN:-}" ]]; then
  printf "%s" "$GHCR_TOKEN" | ssh "$target_alias" \
    "umask 077; cat > $(quote "$app_dir")/.ghcr-token"
fi

ssh "$target_alias" \
  "APP_DIR=$(quote "$app_dir") REPO_OWNER=$(quote "$REPO_OWNER") GHCR_IMAGE=$(quote "$GHCR_IMAGE") bash -s" <<'REMOTE'
set -euo pipefail

cd "$APP_DIR"
trap 'rm -f .ghcr-token' EXIT

if [[ -s .ghcr-token ]]; then
  docker login ghcr.io -u "$REPO_OWNER" --password-stdin < .ghcr-token
fi

sed -i "s|^GHCR_IMAGE=.*|GHCR_IMAGE=${GHCR_IMAGE}|" .env
grep -q '^GHCR_IMAGE=' .env || echo "GHCR_IMAGE=${GHCR_IMAGE}" >> .env

# docker-compose.yml used to hardcode where host.docker.internal points; it
# now reads HOST_DOCKER_INTERNAL from .env and falls back to the Docker host,
# which is not the same address when the proxy listens on the LAN IP. Carry an
# existing deployment's mapping over once, read from the running container, so
# the upgrade does not quietly move the proxy.
if ! grep -q '^HOST_DOCKER_INTERNAL=' .env; then
  mapped=$( (docker inspect youtube-download-bot-bot-1 \
    --format '{{range .HostConfig.ExtraHosts}}{{println .}}{{end}}' </dev/null 2>/dev/null || true) \
    | sed -nE '/^host\.docker\.internal[:=]/{s///p;q;}')
  if [[ -n $mapped ]]; then
    echo "HOST_DOCKER_INTERNAL=${mapped}" >> .env
    echo "Kept host.docker.internal -> ${mapped} in .env"
  fi
fi

docker compose pull bot
# Prove the new bot image and the sidecar's new mounts agree on where tracks
# live, before anything running is recreated: on failure the current bot and
# sidecar are untouched and still serving. stdin is /dev/null on purpose: this
# whole block is read by `bash -s` from the ssh pipe, and a docker command that
# inherits that stdin swallows every step after it.
bash scripts/grant_sidecar_cache_access.sh </dev/null
bash scripts/verify_shared_cache.sh </dev/null
# Apply docker-compose.yml to the sidecar before the bot starts against it:
# the bot hands the Bot API server a path into the shared cache mount, and a
# sidecar still running with an older mount set cannot open the file it is
# given, so every upload fails. Compose only recreates a service whose config
# actually changed, so this is a no-op on a deploy that touches nothing else.
# Named explicitly, so the bot is started exactly once, by the line below:
# each start drops pending updates, and two starts drop twice as many.
docker compose up -d --remove-orphans telegram-bot-api
docker compose up -d --force-recreate bot
docker image prune -af

docker exec -i youtube-download-bot-bot-1 python3 - < "$APP_DIR/scripts/smoke_test.py"
REMOTE
