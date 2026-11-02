#!/bin/sh
set -eu

APP_ROOT="/opt/surveillance_camera"
GUNICORN="${APP_ROOT}/venv/bin/gunicorn"

cd "${APP_ROOT}"

if [ ! -r "${APP_ROOT}/.env" ]; then
    echo "Missing ${APP_ROOT}/.env; configure the application before starting." >&2
    exit 1
fi

if [ ! -x "${GUNICORN}" ]; then
    echo "Gunicorn is missing from ${APP_ROOT}/venv; install requirements first." >&2
    exit 1
fi

exec "${GUNICORN}" \
    --workers 1 \
    --threads 8 \
    --graceful-timeout 2 \
    --bind 127.0.0.1:8000 \
    app:app
