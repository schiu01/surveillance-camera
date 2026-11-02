#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUT="${1:-${SOURCE_ROOT}/installation/watchtower-surveillance-installation.tar.gz}"
OUTPUT_DIR="$(dirname -- "${OUTPUT}")"
mkdir -p "${OUTPUT_DIR}"
OUTPUT="$(realpath -m -- "${OUTPUT}")"

tar -czf "${OUTPUT}" \
    --exclude='./.env' \
    --exclude='./data' \
    --exclude='./venv' \
    --exclude='./.venv' \
    --exclude='./.git' \
    --exclude='./.pytest_cache' \
    --exclude='*/__pycache__' \
    --exclude='*.py[cod]' \
    --exclude='./whatsapp-bridge/node_modules' \
    --exclude='./whatsapp-bridge/session' \
    --exclude='*.pt' \
    --exclude='./installation/watchtower-surveillance-installation.tar.gz' \
    -C "${SOURCE_ROOT}" .

printf 'Created installation archive: %s\n' "${OUTPUT}"
