#!/bin/sh
set -e

PUID=${PUID:-1000}
PGID=${PGID:-1000}
BACKEND_PORT=${BACKEND_PORT:-7331}
export BACKEND_PORT PUID PGID

# Timezone
if [ -n "$TZ" ]; then
    # Not fatal: /etc/localtime may be a mounted file (k8tz, -v /etc/localtime:...) that busybox ln cannot replace
    ln -snf /usr/share/zoneinfo/"$TZ" /etc/localtime 2>/dev/null || echo "Could not set /etc/localtime, keeping the existing one"
    echo "$TZ" > /etc/timezone 2>/dev/null || true
fi

# Fix ownership so the scrob user can write to the data directory
chown -R "$PUID:$PGID" /app/backend/data

echo "Running database migrations..."
cd /app/backend
su-exec "$PUID:$PGID" .venv/bin/python -m alembic upgrade head

echo "Starting Scrob (frontend :7330, backend 127.0.0.1:${BACKEND_PORT})..."
# supervisord stays root (it opens the log streams); programs drop to PUID:PGID
exec /usr/local/bin/supervisord -n -c /etc/supervisor/supervisord.conf
