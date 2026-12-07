#!/usr/bin/env bash
# =============================================================================
# Safe PostgreSQL Restore Helper from .dump file
# Usage: ./scripts/restore-db.sh <postgres_container> <db_name> <path_to_dump>
# Example: ./scripts/restore-db.sh heygoodly-postgres heygoodly_db /opt/backups/postgres/heygoodly-postgres_heygoodly_db_2026-12-07.dump
# =============================================================================
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "Usage: $0 <postgres_container> <db_name> <dump_file>" >&2
  exit 1
fi

CONTAINER="$1"
DB_NAME="$2"
DUMP_FILE="$3"

if [[ ! -f "${DUMP_FILE}" ]]; then
  echo "[ERROR] Dump file not found: ${DUMP_FILE}" >&2
  exit 1
fi

PG_USER=$(docker exec "${CONTAINER}" sh -c 'echo "${POSTGRES_USER:-postgres}"' | tr -d '\r')

echo "[WARN] This will overwrite database '${DB_NAME}' inside container '${CONTAINER}'."
read -r -p "Type RESTORE to continue: " CONFIRM
if [[ "${CONFIRM}" != "RESTORE" ]]; then
  echo "Aborted."
  exit 1
fi

echo "Restoring ${DUMP_FILE} -> ${CONTAINER}:${DB_NAME} (user: ${PG_USER})..."
docker exec -i "${CONTAINER}" pg_restore -U "${PG_USER}" -d "${DB_NAME}" --clean --if-exists --no-owner --no-privileges < "${DUMP_FILE}"
echo "✅ Restore completed for ${CONTAINER}:${DB_NAME}."
