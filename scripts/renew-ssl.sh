#!/usr/bin/env bash
# =============================================================================
# Zero-RAM Weekly SSL Renewal (replaces always-on shared-certbot container)
# Runs ephemeral `docker run --rm certbot/certbot renew` via host cron:
#   0 4 * * 1 root /opt/shared-infra/scripts/renew-ssl.sh >> /var/log/ssl-renew.log 2>&1
# Reloads shared-nginx ONLY when a certificate is actually renewed.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
STAMP_FILE="${INFRA_DIR}/nginx/certbot/www/.ssl-renewed"

PREV_STAMP="$(cat "${STAMP_FILE}" 2>/dev/null || true)"

echo "[$(date -Iseconds)] Checking Let's Encrypt certificate renewals..."
docker run --rm \
  -v "${INFRA_DIR}/nginx/certbot/www:/var/www/certbot" \
  -v "${INFRA_DIR}/nginx/certbot/conf:/etc/letsencrypt" \
  certbot/certbot:latest renew \
  --webroot -w /var/www/certbot \
  --deploy-hook "date +%s > /var/www/certbot/.ssl-renewed" \
  --quiet

NEW_STAMP="$(cat "${STAMP_FILE}" 2>/dev/null || true)"

if [[ -n "${NEW_STAMP}" && "${NEW_STAMP}" != "${PREV_STAMP}" ]]; then
  echo "[$(date -Iseconds)] Certificate renewed! Reloading shared-nginx..."
  docker exec shared-nginx nginx -t
  docker exec shared-nginx nginx -s reload
  echo "[$(date -Iseconds)] shared-nginx reloaded successfully."
else
  echo "[$(date -Iseconds)] No certificates due for renewal."
fi
