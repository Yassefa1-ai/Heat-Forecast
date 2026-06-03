#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DATA_DIR="$PROJECT_DIR/data"
ENV_FILE="$PROJECT_DIR/.env"
SERVICE_NAME="${SERVICE_NAME:-heat-forecast}"
REFRESH_URL="${REFRESH_URL:-http://127.0.0.1:8000/api/refresh}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing $ENV_FILE. Copy .env.example to .env and set REFRESH_TOKEN first." >&2
  exit 1
fi

# shellcheck source=/dev/null
source "$ENV_FILE"
: "${REFRESH_TOKEN:?REFRESH_TOKEN is required in .env}"

if [[ "$#" -lt 1 ]]; then
  cat >&2 <<'USAGE'
Usage:
  ./scripts/update_data.sh /path/to/new-data-file.xlsx [/path/to/another.csv ...]

Copies files into ./data, triggers POST /api/refresh, then tails Docker logs for 60 seconds.
USAGE
  exit 1
fi

mkdir -p "$DATA_DIR"
for src in "$@"; do
  if [[ ! -f "$src" ]]; then
    echo "Skipping missing file: $src" >&2
    continue
  fi
  cp -v "$src" "$DATA_DIR/"
done

echo "Triggering immediate forecast refresh..."
curl -fsS -X POST "$REFRESH_URL" \
  -H "Authorization: Bearer $REFRESH_TOKEN" \
  -H "Content-Type: application/json" \
  | python3 -m json.tool || true

echo "Tailing Docker logs for 60 seconds..."
cd "$PROJECT_DIR"
timeout 60s docker compose logs -f --tail=100 "$SERVICE_NAME" || true
