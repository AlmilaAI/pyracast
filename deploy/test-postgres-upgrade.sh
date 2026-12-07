#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $# == 2 ]] || { echo 'Usage: test-postgres-upgrade.sh BACKEND_IMAGE POSTGRES_IMAGE' >&2; exit 2; }
previous=postgres:18.7-alpine3.24@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71
built=$2
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
temporary=$(mktemp -d)
sandbox="$temporary/data"
release="$temporary/release"
export BACKEND_IMAGE=$1 WEB_IMAGE=unused GATEWAY_IMAGE=unused RABBITMQ_IMAGE=unused
export POSTGRES_IMAGE=$previous DATA_ROOT=$sandbox COMPOSE_PROJECT_NAME="pyracast-pg-upgrade-$$"
export SITE_ADDRESS=localhost ACME_EMAIL=upgrade-test@example.com
export RUNTIME_ENV_FILE="$temporary/runtime.env" MIGRATION_ENV_FILE="$temporary/migration.env"
export DATABASE_ENV_FILE="$temporary/database.env" BROKER_ENV_FILE=/dev/null
export PG19_REHEARSAL_HBA="$root/deploy/postgres/pg_hba.conf"

cat > "$RUNTIME_ENV_FILE" <<'ENV'
PYRACAST_SECRET_KEY=postgres-ci-upgrade-only-8e699217578a4db8b034a1d71ccaf61f
PGUSER=pyracast_app
PGPASSWORD=upgrade-fixture-app
PYRACAST_RABBITMQ_URL=amqp://pyracast:upgrade-fixture-unused@rabbitmq/%2F
PYRACAST_EMAIL_HOST=smtp.example.com
PYRACAST_FROM_EMAIL=upgrade-test@example.com
PYRACAST_OPENMETEO_API_KEY=upgrade-test-key-not-real
ENV
printf 'PGUSER=pyracast_owner\nPGPASSWORD=upgrade-fixture-owner\n' > "$MIGRATION_ENV_FILE"
printf 'POSTGRES_PASSWORD=upgrade-fixture-postgres\n' > "$DATABASE_ENV_FILE"
cat > "$temporary/logging.yaml" <<'YAML'
services:
  postgres:
    logging: &local {driver: local, options: !override {max-size: 10m, max-file: "3"}}
  migrate:
    logging: *local
  api:
    logging: *local
YAML
cat > "$temporary/old.yaml" <<'YAML'
services:
  postgres:
    volumes:
      - ${PG19_REHEARSAL_HBA}:/etc/postgresql/pg_hba.conf:ro
YAML
compose=(docker compose -f "$root/deploy/compose.yaml" -f "$temporary/logging.yaml")
old=("${compose[@]}" -f "$temporary/old.yaml")
cleanup() {
  result=$?
  if (( result != 0 )); then "${compose[@]}" logs --tail 60 postgres || true; fi
  "${compose[@]}" down --volumes --remove-orphans --timeout 30 || true
  sudo rm -rf -- "$temporary"
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

sudo install -d -o 70 -g 70 -m 0750 "$sandbox/postgres"
mkdir -p "$release/deploy"
cp "$root/deploy/bootstrap.sql" "$release/deploy/bootstrap.sql"
: > "$release/deploy/release.env"
bootstrap=(uv run --no-project --python 3.15.2 python "$root/deploy/bootstrap_database.py")
psql=("${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d pyracast -At)
app=("${compose[@]}" run --rm -T --no-deps api python -)

configure_roles() {
  "$@" config > "$release/deploy/compose.yaml"
  "${bootstrap[@]}" converge "$release" "$temporary"
  "${bootstrap[@]}" switch-runtime "$release" "$temporary"
}

start_old() {
  export POSTGRES_IMAGE=$previous
  "${old[@]}" up -d --wait --wait-timeout 90 postgres
  [[ $("${psql[@]}" -c 'SHOW server_version_num') == 180007 ]]
  [[ $("${psql[@]}" -c 'SHOW data_directory') == /var/lib/postgresql/18/docker ]]
}

start_new() {
  export POSTGRES_IMAGE=$built
  "${compose[@]}" up -d --wait --wait-timeout 90 postgres
  [[ $("${psql[@]}" -c 'SHOW server_version_num') == 190000 ]]
  [[ $("${psql[@]}" -c 'SHOW data_directory') == /var/lib/postgresql/19/docker ]]
}

workspace_rows() {
  "${psql[@]}" -c "SELECT t.id, t.name, r.name, u.username, m.role
    FROM accounts_tenant t
    LEFT JOIN regions_region r ON r.tenant_id = t.id
    LEFT JOIN accounts_membership m ON m.tenant_id = t.id
    LEFT JOIN auth_user u ON u.id = m.user_id ORDER BY t.id, r.id, m.id"
}

source_data_digest() {
  sudo find "$sandbox/postgres/18/docker" -type f -print0 | sort -z \
    | sudo xargs -0 sha256sum | sha256sum
}

database_fingerprint() {
  "${psql[@]}" <<'SQL' | sha256sum
SET TIME ZONE 'UTC';
SET DateStyle TO 'ISO, YMD';
SET extra_float_digits TO 3;
SELECT format($query$
  SELECT %L, count(*), encode(sha256(convert_to(
    coalesce(string_agg(to_jsonb(fixture)::text, chr(10)
      ORDER BY to_jsonb(fixture)::text COLLATE "C"), ''),
    'UTF8')), 'hex')
    FROM %I.%I AS fixture
$query$, c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
ORDER BY c.relname COLLATE "C"
\gexec
SQL
}

start_old
configure_roles "${old[@]}"
"${compose[@]}" run --rm -T --no-deps migrate
configure_roles "${old[@]}"
"${app[@]}" <<'PY'
import django

django.setup()
from django.contrib.auth import get_user_model

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.plants.models import Plant
from pyracast.regions.models import Region

tenant = Tenant.objects.create(name="Original upgrade workspace")
actor = get_user_model().objects.create_user(username="upgrade-fixture-admin")
Membership.objects.create(tenant=tenant, user=actor, role=WorkspaceRole.ADMIN)
region = Region.objects.create(
    tenant=tenant, name="Original site", latitude=39, longitude=35, timezone="Europe/Istanbul"
)
Plant.objects.create(region=region, name="Original plant")
PY
source_rows=$(workspace_rows)
source_fingerprint=$(database_fingerprint)
[[ $source_rows == *'Original upgrade workspace|Original site|upgrade-fixture-admin|admin'* ]]
[[ $("${psql[@]}" -c "SELECT extversion FROM pg_extension WHERE extname = 'btree_gist'") == 1.8 ]]
uv run --no-project --python 3.15.2 python - "$release" "$temporary" <<'PY'
import json
import sys
from pathlib import Path

from deploy.backup import dump_database

release, directory = map(Path, sys.argv[1:])
archive = directory / "source.dump"
counts = dump_database(release, archive)
assert counts["accounts_tenant"] == counts["plants_plant"] == 1
assert counts["django_migrations"] > 0
(directory / "counts.json").write_text(json.dumps(counts), encoding="utf-8")
data = archive.read_bytes()
(directory / "truncated.dump").write_bytes(data[: len(data) // 2])
PY
"${old[@]}" stop --timeout 30 postgres
sudo test -f "$sandbox/postgres/18/docker/PG_VERSION"
sudo test ! -e "$sandbox/postgres/19"
source_data_before_failure=$(source_data_digest)

python=$(uv python find 3.15.2)
upgrade() {
  sudo "$python" - "$sandbox/postgres" "$built" "$root/deploy/bootstrap.sql" "$temporary" "$1" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

from deploy.postgres_upgrade import stage_cluster

postgres_root, image, bootstrap, directory, archive = sys.argv[1:]
directory = Path(directory)
counts = json.loads((directory / "counts.json").read_text(encoding="utf-8"))
try:
    stage_cluster(Path(postgres_root), image, Path(bootstrap), directory / archive, counts)
except subprocess.CalledProcessError as error:
    if archive != "truncated.dump" or "pg_restore" not in error.cmd:
        raise
    print("PostgreSQL 19 rejected the truncated archive during restore.")
else:
    if archive == "truncated.dump":
        raise AssertionError("A truncated source archive must not publish PostgreSQL 19")
PY
}
upgrade truncated.dump
sudo test ! -e "$sandbox/postgres/19"
[[ $(source_data_digest) == "$source_data_before_failure" ]]
start_old
[[ $(workspace_rows) == "$source_rows" ]]
[[ $(database_fingerprint) == "$source_fingerprint" ]]
"${old[@]}" stop --timeout 30 postgres

source_data_before_upgrade=$(source_data_digest)
upgrade source.dump
sudo test -f "$sandbox/postgres/19/docker/PG_VERSION"
sudo test -f "$sandbox/postgres/18/docker/PG_VERSION"
[[ $(source_data_digest) == "$source_data_before_upgrade" ]]
start_new
[[ $(workspace_rows) == "$source_rows" ]]
[[ $(database_fingerprint) == "$source_fingerprint" ]]
[[ $("${psql[@]}" -c "SELECT extversion FROM pg_extension WHERE extname = 'btree_gist'") == 1.9 ]]
[[ $("${psql[@]}" -c "SELECT extversion FROM pg_extension WHERE extname = 'pg_stat_statements'") == 1.13 ]]
[[ $("${psql[@]}" -c 'SELECT count(*) FROM pg_stat_statements') =~ ^[0-9]+$ ]]
[[ $("${psql[@]}" -c "SELECT count(*)
    FROM pg_constraint c JOIN pg_index i ON i.indexrelid = c.conindid
    JOIN pg_class r ON r.oid = i.indexrelid JOIN pg_am a ON a.oid = r.relam
    WHERE c.conname IN ('plantincident_plant_interval_excl', 'productionobservation_plant_interval_excl')
      AND c.contype = 'x' AND c.convalidated AND i.indisvalid AND a.amname = 'gist'") == 2 ]]
configure_roles "${compose[@]}"
"${compose[@]}" run --rm -T --no-deps migrate pyracast migrate --check
"${app[@]}" <<'PY'
import django

django.setup()
from django.db import IntegrityError, connection, transaction

from pyracast.accounts.models import Tenant
from pyracast.plants.models import Plant
from pyracast.regions.models import Region

with connection.cursor() as cursor:
    cursor.execute(
        "SELECT current_user, has_table_privilege(current_user, 'django_migrations', 'INSERT')"
    )
    assert cursor.fetchone() == ("pyracast_app", False)
plant = Plant.objects.get(name="Original plant")
assert plant.region.tenant.name == "Original upgrade workspace"
tenant = Tenant.objects.create(name="Written on PostgreSQL 19")
assert tenant.pk == plant.region.tenant_id + 1
try:
    with transaction.atomic():
        Region.objects.create(
            tenant_id=-1, name="Orphan", latitude=40, longitude=36, timezone="Europe/Istanbul"
        )
except IntegrityError as error:
    assert error.__cause__.sqlstate == "23503"
else:
    raise AssertionError("The restored region foreign key allowed an orphan")
PY
target_rows=$(workspace_rows)
[[ $target_rows == *'Written on PostgreSQL 19'* ]]
target_fingerprint=$(database_fingerprint)
[[ $target_fingerprint != "$source_fingerprint" ]]
"${compose[@]}" stop --timeout 30 postgres

# Reopen both disposable clusters separately. New writes belong to the 19 data directory.
start_old
[[ $(workspace_rows) == "$source_rows" ]]
[[ $(database_fingerprint) == "$source_fingerprint" ]]
"${old[@]}" stop --timeout 30 postgres
start_new
[[ $(workspace_rows) == "$target_rows" ]]
[[ $(database_fingerprint) == "$target_fingerprint" ]]
echo 'PostgreSQL 18 remained readable after a failed restore and the successful PostgreSQL 19 upgrade.'
