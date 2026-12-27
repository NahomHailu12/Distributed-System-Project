#!/bin/sh
set -eu
PGPASSWORD="$(cat "/run/secrets/${POSTGRES_DB%_db}_password")"
export PGPASSWORD
MONITOR_PASSWORD="$(cat "/run/secrets/${POSTGRES_DB%_db}_monitor_password")"
export MONITOR_PASSWORD
psql -X -v ON_ERROR_STOP=1 -h "$PGHOST" -U postgres -d "$POSTGRES_DB" -1 -f - <<'SQL'
\getenv monitor_password MONITOR_PASSWORD
SELECT 'CREATE ROLE freight_monitor' WHERE NOT EXISTS (
    SELECT FROM pg_roles WHERE rolname = 'freight_monitor'
) \gexec
ALTER ROLE freight_monitor LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOREPLICATION NOBYPASSRLS PASSWORD :'monitor_password';
GRANT pg_monitor TO freight_monitor;
SQL
