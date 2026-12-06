#!/usr/bin/env bash
# Run scripts/bench.py with this checkout's code on the production host.
#
# The bench runs as a one-off `docker compose run` of the bot service, so it
# gets exactly the bot's .env, network, memory and CPU limits, and talks to the
# same local Bot API server. The live bot keeps running alongside it.
#
# By default the checkout's src/ and scripts/ are mounted over the image the
# bot runs now, which takes seconds. When the dependencies differ from that
# image (uv.lock, pyproject.toml, Dockerfile), pass --build to build an image
# from this checkout and ship it to the host instead.
#
#   scripts/bench_prod.sh [--runs N] [--label NAME] [--build] [--chat ID] [URL...]
#
# URLs default to bench/corpus.local.txt, else bench/corpus.txt. The chat
# defaults to the first TIMESTAMP_EDITOR_IDS entry in the host's .env (the
# owner). The result is written to bench/results/ and its path printed last.
set -euo pipefail

host="${BENCH_SSH_ALIAS:-kc-vprojects}"
app_dir="${BENCH_APP_DIR:-/home/vladkarok/youtube-download-bot}"
runs=3
label=""
build=0
chat=""
urls=()

while (($#)); do
  case "$1" in
    --runs) runs="$2"; shift 2 ;;
    --label) label="$2"; shift 2 ;;
    --chat) chat="$2"; shift 2 ;;
    --build) build=1; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) urls+=("$1"); shift ;;
  esac
done

cd "$(git rev-parse --show-toplevel)"

if ((${#urls[@]} == 0)); then
  corpus=bench/corpus.local.txt
  [[ -f $corpus ]] || corpus=bench/corpus.txt
  mapfile -t urls < <(grep -vE '^\s*(#|$)' "$corpus")
fi

sha=$(git rev-parse --short HEAD)
git diff --quiet HEAD -- src scripts uv.lock pyproject.toml Dockerfile || sha="${sha}-dirty"
label="${label:-$(git rev-parse --abbrev-ref HEAD)}"
ssh_() { ssh -o BatchMode=yes "$host" "$@" </dev/null; }

remote_src="$app_dir/.bench-src/$sha-$$"
mkdir -p bench/results
out="bench/results/$(date -u +%Y%m%dT%H%M%SZ)-${label//\//_}-${sha}.json"
image=""
cleanup() {
  rm -f "$out.part"
  ssh_ "rm -rf ${remote_src@Q}; rmdir ${app_dir@Q}/.bench-src 2>/dev/null" || true
  if ((build)) && [[ -n $image ]]; then
    ssh_ "docker rmi -f ${image@Q} >/dev/null 2>&1" || true
  fi
}
trap cleanup EXIT

prod_image=$(ssh_ "docker inspect -f '{{.Config.Image}}' youtube-download-bot-bot-1")
prod_tag="${prod_image##*:}"
image="$prod_image"

if ((build)); then
  image="youtube-download-bot-bench:${sha}"
  echo "Building $image and shipping it to $host…" >&2
  docker build -q -t "$image" . >&2
  docker save "$image" | gzip -1 | ssh -o BatchMode=yes "$host" 'gunzip | docker load -q' >&2
elif ! git rev-parse -q --verify "refs/tags/$prod_tag" >/dev/null; then
  echo "The running image's tag ($prod_tag) is not a git tag here, so its" \
    "dependencies cannot be compared; rerun with --build." >&2
  exit 1
elif ! git diff --quiet "$prod_tag" -- uv.lock pyproject.toml Dockerfile; then
  echo "Dependencies differ from the running image ($prod_tag); rerun with --build." >&2
  exit 1
fi

# The checkout's code, shipped next to the app. Mounted read-only; the image's
# own src/ and scripts/ are hidden under it.
tar -c src scripts | ssh -o BatchMode=yes "$host" \
  "mkdir -p ${remote_src@Q} && tar -x -C ${remote_src@Q} && chmod -R a+rX ${remote_src@Q}"
echo "Benchmarking ${#urls[@]} URL(s) x $runs run(s) on $host ($image)…" >&2
# Every value crosses to the remote shell as a quoted argument, never as text
# spliced into the script.
remote_args=("$app_dir" "$remote_src" "$image" "$sha" "$chat" "$runs" "$label" "${urls[@]}")
ssh -o BatchMode=yes "$host" "bash -s -- ${remote_args[*]@Q}" >"$out.part" <<'REMOTE'
set -euo pipefail
app_dir=$1 remote_src=$2 image=$3 sha=$4 chat=$5 runs=$6 label=$7
shift 7
cd "$app_dir"
if [[ -z $chat ]]; then
  # The value only, without an inline comment that might hold an old ID.
  chat=$(sed -n 's/^TIMESTAMP_EDITOR_IDS=//p' .env | sed 's/[[:space:]]#.*//; s/^#.*//' \
    | grep -oE '[0-9]+' | head -1 || true)
fi
[[ -n $chat ]] || { echo "No --chat and no TIMESTAMP_EDITOR_IDS in .env" >&2; exit 1; }
# stdin is this script: keep docker from reading the rest of it.
GHCR_IMAGE=$image docker compose run --rm --no-deps -T \
  -v "$remote_src/src:/app/src:ro" -v "$remote_src/scripts:/app/scripts:ro" \
  -e BENCH_GIT_SHA="$sha" --entrypoint python bot \
  -m scripts.bench --chat "$chat" --runs "$runs" --label "$label" "$@" </dev/null
REMOTE
mv "$out.part" "$out"
echo "$out"
