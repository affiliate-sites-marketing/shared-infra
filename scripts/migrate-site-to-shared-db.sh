#!/usr/bin/env bash
# =============================================================================
# Zero-Data-Loss VPS Migration: Per-Site Postgres -> shared-postgres
#
# Guarantees:
#   1. NEVER drops or modifies the source Postgres container or its volume.
#   2. Saves a timestamped pg_dump (-Fc) backup to /opt/backups/pre-migration/.
#   3. Creates target DB + user + extensions (pg_trgm, vector) on shared-postgres.
#   4. Restores dump and fixes ownership on all tables/sequences (Liquibase-safe).
#   5. Verifies exact table count & row counts between source and target DB.
#      Exits non-zero if ANY table row count mismatches.
#
# Usage:
#   ./scripts/migrate-site-to-shared-db.sh \
#     <src_container> <src_db> <src_user> <dst_db> <dst_user> <dst_password>
#
# Example (VPS):
#   # Step A: Stop only the site's backend briefly (avoid writes during dump)
#   docker stop heygoodly-backend
#   # Step B: Run migration + automatic verification
#   ./scripts/migrate-site-to-shared-db.sh \
#     heygoodly-postgres heygoodly_db heygoodly_user \
#     heygoodly_db heygoodly_user 'YOUR_DB_PASSWORD'
#   # Step C: Switch backend env to DB_HOST=shared-postgres, start backend, test!
#   # Keep old heygoodly-postgres volume intact for 7 days for instant rollback.
# =============================================================================
set -euo pipefail

if [[ $# -ne 6 ]]; then
  echo "Usage: $0 <src_container> <src_db> <src_user> <dst_db> <dst_user> <dst_password>" >&2
  exit 1
fi

SRC_CONTAINER="$1"
SRC_DB="$2"
SRC_USER="$3"
DST_DB="$4"
DST_USER="$5"
DST_PASS="$6"

ADMIN_USER="${SHARED_POSTGRES_USER:-postgres}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP_DIR="${PRE_MIGRATION_DIR:-/opt/backups/pre-migration}"
STAMP="$(date +%Y%m%d_%H%M%S)"
DUMP_FILE="${BACKUP_DIR}/${SRC_CONTAINER}_${SRC_DB}_${STAMP}.dump"

mkdir -p "${BACKUP_DIR}"

echo "=== [1/5] Pre-flight checks ==="
for C in "${SRC_CONTAINER}" "shared-postgres"; do
  if ! docker ps --format '{{.Names}}' | grep -qx "${C}"; then
    echo "[ERROR] Container '${C}' is not running." >&2
    exit 1
  fi
done

# Safety check: refuse to overwrite a non-empty target DB unless FORCE_OVERWRITE=1
EXISTING_TABLES=$(docker exec shared-postgres psql -U "${ADMIN_USER}" -d postgres -tAc \
  "SELECT 1 FROM pg_database WHERE datname='${DST_DB}';" | tr -d '\r')
if [[ "${EXISTING_TABLES}" == "1" ]]; then
  TBL_COUNT=$(docker exec shared-postgres psql -U "${ADMIN_USER}" -d "${DST_DB}" -tAc \
    "SELECT count(*) FROM pg_tables WHERE schemaname = 'public';" | tr -d '\r')
  if [[ "${TBL_COUNT:-0}" -gt 0 && "${FORCE_OVERWRITE:-0}" != "1" ]]; then
    echo "[ERROR] Target DB 'shared-postgres:${DST_DB}' already has ${TBL_COUNT} table(s)." >&2
    echo "        Refusing to overwrite. Set FORCE_OVERWRITE=1 only if you explicitly intend to replace it." >&2
    exit 1
  fi
fi

echo "=== [2/5] Taking full snapshot of ${SRC_CONTAINER}:${SRC_DB} ==="
docker exec "${SRC_CONTAINER}" pg_dump -U "${SRC_USER}" -Fc "${SRC_DB}" > "${DUMP_FILE}"
if [[ ! -s "${DUMP_FILE}" ]]; then
  echo "[ERROR] Dump file is empty: ${DUMP_FILE}" >&2
  rm -f "${DUMP_FILE}"
  exit 1
fi
DUMP_SIZE=$(du -h "${DUMP_FILE}" | cut -f1)
echo "  -> Saved snapshot: ${DUMP_FILE} (${DUMP_SIZE})"

echo "=== [3/5] Provisioning & restoring into shared-postgres:${DST_DB} ==="
"${SCRIPT_DIR}/init-shared-db.sh" "${DST_DB}" "${DST_USER}" "${DST_PASS}" "${DUMP_FILE}"

echo "=== [4/5] Verifying exact row counts (source vs target) ==="
ROW_COUNT_SQL="
SELECT format('%s=%s', t.tablename,
  (xpath('/row/cnt/text()', query_to_xml(
    format('SELECT count(*) AS cnt FROM public.%I', t.tablename), false, true, ''
  )))[1]::text)
FROM pg_tables t
WHERE t.schemaname = 'public'
ORDER BY t.tablename;
"

SRC_COUNTS=$(docker exec "${SRC_CONTAINER}" psql -U "${SRC_USER}" -d "${SRC_DB}" -tAc "${ROW_COUNT_SQL}" | tr -d '\r')
DST_COUNTS=$(docker exec shared-postgres psql -U "${ADMIN_USER}" -d "${DST_DB}" -tAc "${ROW_COUNT_SQL}" | tr -d '\r')

if [[ "${SRC_COUNTS}" != "${DST_COUNTS}" ]]; then
  echo "[ERROR] Row count mismatch detected between ${SRC_CONTAINER}:${SRC_DB} and shared-postgres:${DST_DB}!" >&2
  diff -u <(printf '%s\n' "${SRC_COUNTS}") <(printf '%s\n' "${DST_COUNTS}") || true
  echo "Source container '${SRC_CONTAINER}' was NOT modified. Aborting cutover." >&2
  exit 1
fi

TOTAL_TABLES=$(printf '%s\n' "${DST_COUNTS}" | grep -c '=' || true)
echo "  -> Verified ${TOTAL_TABLES} tables: 100% identical row counts!"

echo "=== [5/5] Migration verified — Next steps ==="
echo "  1. Backup kept at: ${DUMP_FILE}"
echo "  2. Update site .env / docker-compose to use DB_HOST=shared-postgres & shared-data-net."
echo "  3. Start backend & verify /actuator/health + admin/public pages."
echo "  4. Keep old '${SRC_CONTAINER}' stopped (DO NOT delete its volume) for 7 days for instant rollback."
