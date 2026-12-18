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

# Jetson PyTorch wheels (pypi.jetson-ai-lab.io) link against CUDA libraries that
# are installed into the venv as nvidia-*-cu12 pip packages instead of system-wide,
# so put those library folders on the loader path.
NVIDIA_LIB_DIRS="$(find "${APP_ROOT}"/venv/lib/python3*/site-packages/nvidia \
    -mindepth 2 -maxdepth 2 -type d -name lib 2>/dev/null | sort | paste -sd: -)"
if [ -n "${NVIDIA_LIB_DIRS}" ]; then
    LD_LIBRARY_PATH="${NVIDIA_LIB_DIRS}${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
    export LD_LIBRARY_PATH
fi

exec "${GUNICORN}" \
    --workers 1 \
    --threads 8 \
    --graceful-timeout 2 \
    --bind 127.0.0.1:8000 \
    app:app
