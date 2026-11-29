#!/usr/bin/env bash
# Let the telegram-bot-api server read the shared cache, by group.
#
# The sidecar container starts as root, but its entrypoint runs the server as
# the image's own telegram-bot-api user (uid/gid 101 in 10.2), not as root. The
# cache belongs to the bot (UID 10001) and is not readable by "other", so the
# server reads it as a member of the cache's group: the cache is group-owned by
# the server's group, every directory is group-readable and setgid, so files
# and directories the bot creates later inherit that group, and files are
# group-readable. "Other" stays shut out.
#
# The group id comes from the sidecar image itself rather than a hardcoded 101,
# so a new image tag cannot silently break it. Idempotent and cheap: only
# entries that are not already right are touched. Runs as root in a one-off
# container of the bot image, which mounts the cache read-write. The bot service
# drops every capability, and root without them can neither enter a directory
# it does not own nor change one, so this one container gets back exactly the
# four it needs: DAC_READ_SEARCH to walk the tree, CHOWN to set the group,
# FOWNER to change the mode of entries owned by the bot, and FSETID because the
# kernel silently drops the setgid bit when the process changing the mode is not
# in the file's group (root here is not in the server's group) and lacks it.
# Without setgid, files the bot writes later would not inherit the group.
#
# Every docker command gets an explicit stdin: deploy.sh runs its remote steps
# as `bash -s` over ssh, and an inherited stdin is the rest of the deploy.
set -euo pipefail

gid=$(docker compose run --rm --no-deps -T --entrypoint id telegram-bot-api \
  -g telegram-bot-api </dev/null)
gid=$(printf '%s\n' "$gid" | tail -n 1)
case $gid in
  '' | *[!0-9]*)
    echo "Could not read the Bot API server's group id from its image (got '$gid')." >&2
    exit 1
    ;;
esac

docker compose run --rm --no-deps -T --user root \
  --cap-add DAC_READ_SEARCH --cap-add CHOWN --cap-add FOWNER --cap-add FSETID \
  --entrypoint sh bot -c '
  set -eu
  cd /app/cache
  # The cookie jar (COOKIES_FILE, from the bot'"'"'s .env) holds a logged-in
  # session and the server never sends it, so it stays the bot'"'"'s alone: the
  # bot keeps it 0600 and this leaves it be. "-path" never matches an empty
  # pattern, so with no jar in the cache nothing is skipped.
  case ${COOKIES_FILE:-} in
    /app/cache/*) skip="./${COOKIES_FILE#/app/cache/}" ;;
    *) skip="" ;;
  esac
  # The running bot keeps creating and deleting entries while this walks the
  # tree (an upload link per send, a .dl-* dir per download, temp files for
  # atomic writes). An entry that vanishes mid-walk is not an error here, so
  # the fixing pass tolerates it; the checking pass afterwards is what decides.
  fix() {
    find . -ignore_readdir_race ! -path "$skip" ! -group "$1" -exec chgrp -h "$1" {} + 2>/dev/null || :
    find . -ignore_readdir_race -type d ! -perm -g=rxs -exec chmod g+rxs {} + 2>/dev/null || :
    find . -ignore_readdir_race -type f ! -path "$skip" ! -perm -g=r -exec chmod g+r {} + 2>/dev/null || :
  }
  wrong() {
    find . -ignore_readdir_race ! -path "$skip" \( ! -group "$1" \
      -o -type d ! -perm -g=rxs -o -type f ! -perm -g=r \) -print 2>/dev/null \
      | head -n 5
  }
  fix "$1"
  # A second pass catches anything created in a directory before it got its
  # setgid bit. What is still wrong after that is a real failure.
  [ -z "$(wrong "$1")" ] || fix "$1"
  left=$(wrong "$1")
  if [ -n "$left" ]; then
    echo "Could not give group $1 read access to, among others:" >&2
    echo "$left" >&2
    exit 1
  fi
' _ "$gid" </dev/null
echo "Shared cache: the Bot API server's group ($gid) can read it."
