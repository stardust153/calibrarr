#!/bin/sh
# Starts as root only to fix ownership of /data (older versions created it as
# root), then drops to PUID:PGID.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
DIR="${CALIBRARR_DATA_DIR:-/data}"
as_user() { setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"; }

if [ "$(id -u)" != "0" ] || [ "$PUID" = "0" ]; then
    exec "$@"
fi
mkdir -p "$DIR"
chown -R "$PUID:$PGID" "$DIR" || echo "warning: could not change ownership of $DIR"
if as_user sh -c 'test -w "$1" && for f in "$1"/*.db; do [ ! -e "$f" ] || test -w "$f" || exit 1; done' sh "$DIR"; then
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
echo "warning: $DIR is not writable by $PUID:$PGID, staying root"
exec "$@"
