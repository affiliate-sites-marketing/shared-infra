#!/usr/bin/env bash
# =============================================================================
# Helper: Provision a separate Database + User inside shared-postgres
# (with pgvector & pg_trgm extensions enabled) and optionally migrate a dump.
#
# Usage:
#   ./scripts/init-shared-db.sh <db_name> <db_user> <db_password> [dump_file]
# Example:
#   ./scripts/init-shared-db.sh heygoodly_db heygoodly_user 'MyPass' /opt/backups/postgres/heygoodly.dump
# =============================================================================
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "Usage: $0 <db_name> <db_user> <db_password> [optional_dump_file]" >&2
  exit 1
fi

DB_NAME="$1"
DB_USER="$2"
DB_PASS="$3"
DUMP_FILE="${4:-}"
ADMIN_USER="${SHARED_POSTGRES_USER:-postgres}"

echo "=== Provisioning ${DB_NAME} (owner: ${DB_USER}) on shared-postgres ==="
docker exec -i shared-postgres psql -U "${ADMIN_USER}" -d postgres <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${DB_USER}') THEN
    CREATE ROLE "${DB_USER}" LOGIN PASSWORD '${DB_PASS}';
  END IF;
END
\$\$;
SQL

DB_EXISTS=$(docker exec shared-postgres psql -U "${ADMIN_USER}" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}';" | tr -d '\r')
if [[ "${DB_EXISTS}" != "1" ]]; then
  docker exec shared-postgres psql -U "${ADMIN_USER}" -d postgres -c "CREATE DATABASE \"${DB_NAME}\" OWNER \"${DB_USER}\";"
fi

docker exec shared-postgres psql -U "${ADMIN_USER}" -d "${DB_NAME}" -c "CREATE EXTENSION IF NOT EXISTS pg_trgm; CREATE EXTENSION IF NOT EXISTS vector;"

if [[ -n "${DUMP_FILE}" ]]; then
  if [[ ! -f "${DUMP_FILE}" ]]; then
    echo "[ERROR] Dump file not found: ${DUMP_FILE}" >&2
    exit 1
  fi
  echo "=== Restoring ${DUMP_FILE} into shared-postgres:${DB_NAME} ==="
  docker exec -i shared-postgres pg_restore -U "${ADMIN_USER}" -d "${DB_NAME}" --clean --if-exists --no-owner --no-privileges < "${DUMP_FILE}"
  docker exec -i shared-postgres psql -U "${ADMIN_USER}" -d "${DB_NAME}" <<SQL
DO \$\$
DECLARE r RECORD;
BEGIN
  FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER TABLE public.%I OWNER TO %I', r.tablename, '${DB_USER}');
  END LOOP;
  FOR r IN SELECT sequence_name FROM information_schema.sequences WHERE sequence_schema = 'public' LOOP
    EXECUTE format('ALTER SEQUENCE public.%I OWNER TO %I', r.sequence_name, '${DB_USER}');
  END LOOP;
END
\$\$;
GRANT ALL PRIVILEGES ON SCHEMA public TO "${DB_USER}";
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO "${DB_USER}";
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO "${DB_USER}";
SQL
fi

echo "✅ Done: shared-postgres/${DB_NAME} is ready."
