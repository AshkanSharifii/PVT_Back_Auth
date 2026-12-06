#!/bin/bash
set -euo pipefail
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
SELECT 'CREATE DATABASE pvt_clinical'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'pvt_clinical')\gexec
SQL
