#!/usr/bin/env bash
# Uso na VM backend (Linux). Ajuste variáveis conforme o laboratório.
set -euo pipefail
cd "$(dirname "$0")"

export GOOGLE_CLOUD_PROJECT="${GOOGLE_CLOUD_PROJECT:?defina GOOGLE_CLOUD_PROJECT}"
export GCS_BUCKET="${GCS_BUCKET:?defina GCS_BUCKET}"
export VERTEX_LOCATION="${VERTEX_LOCATION:-us-central1}"

exec gunicorn --bind 0.0.0.0:5000 --workers 2 --threads 4 --timeout 120 app:app
