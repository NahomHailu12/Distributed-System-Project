#!/bin/sh
set -eu
export PGPASSWORD="$(cat "/run/secrets/${POSTGRES_DB%_db}_password")"
# T03 has no domain schemas. Later services replace this preflight with their migration command.
psql -X -v ON_ERROR_STOP=1 -h "$PGHOST" -U postgres -d "$POSTGRES_DB" -c 'SELECT 1'
