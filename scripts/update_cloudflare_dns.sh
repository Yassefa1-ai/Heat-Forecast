#!/usr/bin/env bash
set -euo pipefail

CONFIG_FILE="${CONFIG_FILE:-/etc/cloudflare-dns.env}"
LOG_FILE="/var/log/cf_dns_update.log"
CACHE_FILE="/tmp/last_known_ip.txt"
LOCK_FILE="/tmp/cf_dns_update.lock"

if [[ -f "$CONFIG_FILE" ]]; then
  # shellcheck source=/dev/null
  source "$CONFIG_FILE"
fi

: "${CF_API_TOKEN:?CF_API_TOKEN is required}"
: "${CF_ZONE_ID:?CF_ZONE_ID is required}"
: "${CF_RECORD_ID:?CF_RECORD_ID is required}"
: "${DOMAIN:?DOMAIN is required, for example heatforecast.example.com}"

log() {
  local msg="$(date -Is) $*"
  if [[ -w "$(dirname "$LOG_FILE")" ]]; then
    echo "$msg" >> "$LOG_FILE"
  else
    echo "$msg" >&2
  fi
}

json_value() {
  python3 - "$1" "$2" <<'PY'
import json, sys
payload = json.loads(sys.argv[1])
path = sys.argv[2].split('.')
value = payload
for item in path:
    value = value.get(item, {}) if isinstance(value, dict) else {}
print(value if not isinstance(value, (dict, list)) else json.dumps(value))
PY
}

(
  flock -n 9 || exit 0

  current_ip="$(curl -fsS --max-time 10 https://api.ipify.org)"
  if [[ -z "$current_ip" ]]; then
    log "Could not determine current public IP."
    exit 1
  fi

  last_ip=""
  if [[ -f "$CACHE_FILE" ]]; then
    last_ip="$(cat "$CACHE_FILE" || true)"
  fi

  if [[ "$current_ip" == "$last_ip" ]]; then
    log "No change. Public IP remains $current_ip."
    exit 0
  fi

  record_json="$(curl -fsS --max-time 20 \
    -H "Authorization: Bearer $CF_API_TOKEN" \
    -H "Content-Type: application/json" \
    "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records/$CF_RECORD_ID")"

  cf_success="$(json_value "$record_json" success)"
  if [[ "$cf_success" != "True" && "$cf_success" != "true" ]]; then
    log "Failed to read Cloudflare DNS record: $record_json"
    exit 1
  fi

  cf_ip="$(json_value "$record_json" result.content)"
  if [[ "$current_ip" == "$cf_ip" ]]; then
    echo "$current_ip" > "$CACHE_FILE"
    log "Cloudflare already has $current_ip. Cache updated."
    exit 0
  fi

  update_payload="$(python3 - "$DOMAIN" "$current_ip" <<'PY'
import json, sys
print(json.dumps({
    "type": "A",
    "name": sys.argv[1],
    "content": sys.argv[2],
    "ttl": 1,
    "proxied": True,
}))
PY
)"

  update_json="$(curl -fsS --max-time 20 -X PATCH \
    -H "Authorization: Bearer $CF_API_TOKEN" \
    -H "Content-Type: application/json" \
    --data "$update_payload" \
    "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records/$CF_RECORD_ID")"

  update_success="$(json_value "$update_json" success)"
  if [[ "$update_success" != "True" && "$update_success" != "true" ]]; then
    log "Cloudflare DNS update failed: $update_json"
    exit 1
  fi

  echo "$current_ip" > "$CACHE_FILE"
  log "Updated $DOMAIN A record from ${cf_ip:-unknown} to $current_ip."
) 9>"$LOCK_FILE"
