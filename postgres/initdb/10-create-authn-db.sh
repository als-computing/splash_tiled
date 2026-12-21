#!/bin/bash
# Runs once, when the postgres-data volume is first initialized.
# tiled's authentication database must be separate from the catalog: both
# keep their migrations in an 'alembic_version' table.
set -euo pipefail
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -c "CREATE DATABASE ${TILED_AUTHN_DB:-authn} OWNER \"$POSTGRES_USER\";"
