#!/bin/sh
# Start the sync as the user Overseer runs as, so each can write what the other wrote.
set -eu

# Started as root, as most hosts start a container: drop to PUID:PGID (Unraid's nobody:users is
# 99:100), else to the image's own user. Unlike Overseer's, this changes no file's owner: the
# documents are Overseer's, and a sync started before it must not take them from it.
if [ "$(id -u)" = "0" ] && [ -n "${RUN_AS:-}" ]; then
    if [ -n "${PUID:-}" ]; then
        [ "$PUID" = "0" ] && { echo "PUID=0 would run the sync as root; give another id" >&2; exit 1; }
        OWNER="$PUID:${PGID:-$PUID}"
    else
        OWNER="$RUN_AS"
    fi
    # Git needs a home for its own settings, and the id may have no entry of its own.
    export HOME=/tmp
    exec gosu "$OWNER" "$0" "$@"
fi

exec python -m overseer_git_sync "$@"
