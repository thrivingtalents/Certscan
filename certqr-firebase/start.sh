#!/bin/sh
# Container entry point on Cloud Run.
set -e

PORT="${PORT:-8080}"
APP="gunicorn -w 2 --threads 4 --timeout 120 --graceful-timeout 8 -b 0.0.0.0:${PORT} wsgi:app"

mkdir -p "$(dirname "$DB_PATH")"

if [ -n "$LITESTREAM_BUCKET" ]; then
    # get the latest copy of the database from Cloud Storage (does nothing on the very first start)
    litestream restore -if-db-not-exists -if-replica-exists -config /etc/litestream.yml "$DB_PATH"
    # run the app and keep copying every change back to Cloud Storage; on shutdown it does a last sync
    exec litestream replicate -config /etc/litestream.yml -exec "$APP"
else
    echo "LITESTREAM_BUCKET is not set: the database will be lost when this container stops." >&2
    exec $APP
fi
