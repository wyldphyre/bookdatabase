#!/bin/sh
# Start the app as the unprivileged "app" user rather than root, so a bug in
# the app can't reach beyond its own files.
#
# The container starts as root only to hand the data folders to that user:
# they're mounted from the host and hold files written when the app ran as
# root (before v1.23.0). On a host whose mounts don't support changing owners
# (a Windows folder under Docker Desktop, for instance) the chown is refused,
# which is fine: those mounts are writable by any user anyway.
set -e
chown -R app:app /app/instance /app/static/uploads 2>/dev/null \
    || echo "docker-entrypoint: could not change the owner of the data folders; continuing" >&2
exec setpriv --reuid=app --regid=app --init-groups "$@"
