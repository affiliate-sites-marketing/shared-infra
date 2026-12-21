#!/usr/bin/env bash
# =============================================================================
# Automated VPS Off-Site Backup (PostgreSQL + MinIO -> Backblaze B2 via rclone)
# - Zero always-on RAM (runs via host cron, e.g. 0 3 * * * /root/shared-infra/scripts/backup-vps.sh)
# - Auto-detects per-site Postgres containers AND future shared-postgres
# - Mirrors important MinIO buckets (skips .minio.sys & temp postiz-media)
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${BACKUP_ENV_FILE:-${INFRA_DIR}/.env.backup}"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "[ERROR] Missing ${ENV_FILE}. Copy .env.backup.example to .env.backup and set B2_KEY_ID / B2_APP_KEY." >&2
  exit 1
fi

# shellcheck disable=SC1090
source "${ENV_FILE}"

: "${B2_BUCKET:?B2_BUCKET is required}"
: "${B2_KEY_ID:?B2_KEY_ID is required}"
: "${B2_APP_KEY:?B2_APP_KEY is required}"

LOCAL_BACKUP_DIR="${LOCAL_BACKUP_DIR:-/opt/backups}"
LOCAL_RETENTION_DAYS="${LOCAL_RETENTION_DAYS:-7}"
MINIO_VOLUME_NAME="${MINIO_VOLUME_NAME:-shared_minio_data}"
MINIO_BACKUP_BUCKETS="${MINIO_BACKUP_BUCKETS:-heygoodly-media heyworthly-media sagemelo-media meripick-media core-hub-media}"

DATE_TAG="$(date +%Y-%m-%d)"
PG_OUT_DIR="${LOCAL_BACKUP_DIR}/postgres"
mkdir -p "${PG_OUT_DIR}"

# Configure rclone dynamically via env (no ~/.config/rclone/rclone.conf needed)
export RCLONE_CONFIG_B2BACKUP_TYPE="b2"
export RCLONE_CONFIG_B2BACKUP_ACCOUNT="${B2_KEY_ID}"
export RCLONE_CONFIG_B2BACKUP_KEY="${B2_APP_KEY}"

SUMMARY_LINES=()
FAILURES=0

notify_telegram() {
  local msg="$1"
  if [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]; then
    curl -fsS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -d "chat_id=${TELEGRAM_CHAT_ID}" \
      --data-urlencode "text=${msg}" >/dev/null || true
  fi
}

echo "=== [1/3] PostgreSQL Backup (${DATE_TAG}) ==="
PG_CONTAINERS=$(docker ps --format '{{.Names}}' | grep -E '(^shared-postgres$|-postgres$)' || true)

if [[ -z "${PG_CONTAINERS}" ]]; then
  echo "[WARN] No running PostgreSQL containers found."
else
  for CONTAINER in ${PG_CONTAINERS}; do
    PG_USER=$(docker exec "${CONTAINER}" sh -c 'echo "${POSTGRES_USER:-postgres}"' | tr -d '\r')
    DBS=$(docker exec "${CONTAINER}" psql -U "${PG_USER}" -d postgres -tAc \
      "SELECT datname FROM pg_database WHERE datistemplate = false AND datname NOT IN ('postgres');" | tr -d '\r')

    for DB in ${DBS}; do
      [[ -z "${DB}" ]] && continue
      OUT_FILE="${PG_OUT_DIR}/${CONTAINER}_${DB}_${DATE_TAG}.dump"
      echo "  -> Dumping ${CONTAINER}:${DB} -> ${OUT_FILE}"
      if docker exec "${CONTAINER}" pg_dump -U "${PG_USER}" -Fc "${DB}" > "${OUT_FILE}" && [[ -s "${OUT_FILE}" ]]; then
        SIZE=$(du -h "${OUT_FILE}" | cut -f1)
        SUMMARY_LINES+=("DB ${DB}: ${SIZE}")
      else
        echo "  [ERROR] Failed or empty dump for ${CONTAINER}:${DB}" >&2
        rm -f "${OUT_FILE}"
        SUMMARY_LINES+=("DB ${DB}: FAILED")
        FAILURES=$((FAILURES + 1))
      fi
    done
  done
fi

# Prune local backups older than LOCAL_RETENTION_DAYS
find "${PG_OUT_DIR}" -type f -name '*.dump' -mtime "+${LOCAL_RETENTION_DAYS}" -delete

echo "=== [2/3] Upload PostgreSQL dumps to b2backup:${B2_BUCKET}/postgres/ ==="
if ! command -v rclone >/dev/null 2>&1; then
  echo "[ERROR] rclone is not installed. Install via: curl https://rclone.org/install.sh | sudo bash" >&2
  exit 1
fi

if rclone copy "${PG_OUT_DIR}" "b2backup:${B2_BUCKET}/postgres" --include "*_${DATE_TAG}.dump" --transfers 2; then
  echo "  -> Uploaded PostgreSQL dumps to Backblaze B2."
else
  echo "  [ERROR] Failed uploading PostgreSQL dumps to Backblaze B2." >&2
  FAILURES=$((FAILURES + 1))
fi

echo "=== [3/3] Sync MinIO buckets to b2backup:${B2_BUCKET}/minio/ ==="
MINIO_MOUNT=$(docker volume inspect "${MINIO_VOLUME_NAME}" --format '{{.Mountpoint}}' 2>/dev/null || true)
if [[ -n "${MINIO_MOUNT}" && -d "${MINIO_MOUNT}" ]]; then
  for BUCKET in ${MINIO_BACKUP_BUCKETS}; do
    BUCKET_PATH="${MINIO_MOUNT}/${BUCKET}"
    if [[ -d "${BUCKET_PATH}" ]]; then
      echo "  -> Syncing bucket ${BUCKET}..."
      if rclone sync "${BUCKET_PATH}" "b2backup:${B2_BUCKET}/minio/${BUCKET}" --exclude ".minio.sys/**" --transfers 4; then
        BSIZE=$(du -sh "${BUCKET_PATH}" | cut -f1)
        SUMMARY_LINES+=("MinIO ${BUCKET}: ${BSIZE}")
      else
        echo "  [ERROR] Failed syncing MinIO bucket ${BUCKET}" >&2
        SUMMARY_LINES+=("MinIO ${BUCKET}: FAILED")
        FAILURES=$((FAILURES + 1))
      fi
    fi
  done
else
  echo "[WARN] MinIO volume ${MINIO_VOLUME_NAME} not found; skipping MinIO sync."
fi

SUMMARY_TEXT=$(IFS=$'\n'; echo "${SUMMARY_LINES[*]}")
if [[ ${FAILURES} -eq 0 ]]; then
  MSG="✅ VPS Backup OK (${DATE_TAG}) -> b2://${B2_BUCKET}"$'\n'"${SUMMARY_TEXT}"
  echo "${MSG}"
  notify_telegram "${MSG}"
else
  MSG="❌ VPS Backup had ${FAILURES} error(s) (${DATE_TAG})"$'\n'"${SUMMARY_TEXT}"
  echo "${MSG}" >&2
  notify_telegram "${MSG}"
  exit 1
fi
