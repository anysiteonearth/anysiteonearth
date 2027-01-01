#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
work=$(mktemp -d /tmp/dbcheck.XXXXXXXX)
export PGHOST="$work" PGUSER=postgres PGDATABASE=postgres PGPORT=5432
unset PGSERVICE PGSERVICEFILE PGOPTIONS
cleanup() {
  if [[ -n ${pid:-} ]]; then kill "$pid" || true; wait "$pid" || true; fi
  pg_ctl -D "$work/db" -m immediate stop >/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT
initdb -U postgres -D "$work/db" -E UTF8 --auth-local=trust --auth-host=reject >/dev/null
pg_ctl -D "$work/db" -l "$work/log" -o "-k $work -c listen_addresses=''" -w start
psql -X -v ON_ERROR_STOP=1 -f scripts/db-roles.sql
export PGOPTIONS="-c client_min_messages=warning -c lock_timeout=5s"
export PGRST_DB_URI="postgresql://dbcheck_login@/postgres?host=$work"
export PGRST_DB_SCHEMAS=scale PGRST_SERVER_HOST=127.0.0.1 PGRST_SERVER_PORT=39001
PGRST_JWT_SECRET=$(openssl rand -hex 32)
export PGRST_JWT_SECRET
for f in services/scale/scale/migrations/*.sql; do
  if [[ "$f" == services/scale/scale/migrations/008_site_scenes.sql ]]; then
    psql -Xq -v ON_ERROR_STOP=1 <<'SQL'
GRANT USAGE ON SCHEMA scale TO anysite_app_rw;
CREATE OR REPLACE FUNCTION scale.ci_ping() RETURNS integer LANGUAGE sql AS $$ SELECT 1 $$;
GRANT EXECUTE ON FUNCTION scale.ci_ping() TO anysite_app_rw;
SQL
    postgrest &
    pid=$!
    python3 scripts/db-probes.py before
  fi
  sha256sum "$f"
  psql -Xq -v ON_ERROR_STOP=1 -f "$f" >/dev/null
done
psql -Xq -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO scale.site_scenes(id,request,status,stage,progress,view_token_hash,edit_token_hash)
VALUES(gen_random_uuid(),'{}','queued','queued',0,'test-read','test-edit');
NOTIFY pgrst, 'reload schema';
SQL
kill -0 "$pid"
python3 scripts/db-probes.py after
kill -0 "$pid"
