#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $# == 6 && $6 =~ ^(service|reset|restore)$ ]] || {
  echo 'Usage: smoke.sh BACKEND_IMAGE WEB_IMAGE GATEWAY_IMAGE POSTGRES_IMAGE RABBITMQ_IMAGE service|reset|restore' >&2
  exit 2
}
export BACKEND_IMAGE=$1 WEB_IMAGE=$2 GATEWAY_IMAGE=$3 POSTGRES_IMAGE=$4 RABBITMQ_IMAGE=$5
# Each part starts the stack for itself; together they check everything the images must do.
readonly part=$6
root=$(cd "$(dirname "$0")/.." && pwd)
temporary=$(mktemp -d)
cleanup() {
  result=$?
  if (( result != 0 )); then "${compose[@]}" logs --tail 60; fi
  "${compose[@]}" down --volumes --remove-orphans --timeout 30
  rm -rf -- "$temporary"
  exit "$result"
}
export DATA_ROOT=$temporary
mkdir -m 0755 "$temporary/gateway-maintenance"
touch "$temporary/gateway-maintenance/"{routes,tls}.yml
export SITE_ADDRESS=localhost ACME_EMAIL=smoke@example.com
export HTTP_BIND=127.0.0.1:18080 HTTPS_BIND=127.0.0.1:18443 LOCAL_HTTPS_BIND=127.0.0.1:18444
export LINKS_ENV_FILE="$temporary/links.env"
export RUNTIME_ENV_FILE="$temporary/runtime.env" BROKER_ENV_FILE="$temporary/broker.env"
export MIGRATION_ENV_FILE="$temporary/migration.env" DATABASE_ENV_FILE="$temporary/database.env"
links_password=$(uv run --no-project --python 3.15.2 python -c 'import secrets; print(secrets.token_urlsafe(32))')
printf 'PGPASSWORD=%s\n' "$links_password" > "$LINKS_ENV_FILE"
cat >> "$LINKS_ENV_FILE" <<'ENV'
PYRACAST_SECRET_KEY=container-smoke-only-93e4628185e354a7b06c9d1202375a543cf34c69e8e3233c
PGUSER=pyracast_links
PYRACAST_RABBITMQ_URL=amqp://pyracast:smoke-broker@rabbitmq:5672/%2F
ENV
cat > "$RUNTIME_ENV_FILE" <<'ENV'
PYRACAST_SECRET_KEY=container-smoke-only-93e4628185e354a7b06c9d1202375a543cf34c69e8e3233c
PGUSER=pyracast_app
PGPASSWORD=smoke-app
PYRACAST_RABBITMQ_URL=amqp://pyracast:smoke-broker@rabbitmq:5672/%2F
PYRACAST_EMAIL_HOST=smtp.example.com
PYRACAST_FROM_EMAIL=smoke@example.com
PYRACAST_OPENMETEO_API_KEY=smoke-openmeteo-key-not-real
ENV
printf 'RABBITMQ_DEFAULT_USER=pyracast\nRABBITMQ_DEFAULT_PASS=smoke-broker\n' > "$BROKER_ENV_FILE"
printf 'POSTGRES_PASSWORD=smoke-bootstrap-only\n' > "$DATABASE_ENV_FILE"
printf 'PGUSER=pyracast_owner\nPGPASSWORD=smoke-owner\n' > "$MIGRATION_ENV_FILE"
if command -v cygpath >/dev/null; then
  DATA_ROOT=$(cygpath -m "$temporary")
  LINKS_ENV_FILE=$(cygpath -m "$LINKS_ENV_FILE")
  RUNTIME_ENV_FILE=$(cygpath -m "$RUNTIME_ENV_FILE")
  BROKER_ENV_FILE=$(cygpath -m "$BROKER_ENV_FILE")
  MIGRATION_ENV_FILE=$(cygpath -m "$MIGRATION_ENV_FILE")
  DATABASE_ENV_FILE=$(cygpath -m "$DATABASE_ENV_FILE")
fi
# The gateway's files as release_environment.py stores them for the release directory given.
gateway_files() {
  uv run --no-project --python 3.15.2 python - "$root" "$1" "$temporary/gateway-files" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deploy import release_environment
files = release_environment.gateway_files(Path(sys.argv[2]), '')
folder = release_environment.gateway_folder(Path(sys.argv[3]), files)
release_environment.store_gateway_files(folder, files)
print(folder.as_posix())
PY
}
gateway_folder=$(gateway_files "$root/deploy")
export GATEWAY_ROUTES="$gateway_folder/routes.yml" ORIGIN_PULL_CA="$gateway_folder/origin-pull-ca.pem"
export SMOKE_TLS="$root/deploy/tls.smoke.yml"
compose=(docker compose -p pyracast-smoke -f "$root/deploy/compose.yaml" -f "$root/deploy/compose.smoke.yaml")
trap cleanup EXIT
"${compose[@]}" --profile release config --quiet
for volume in smoke-certificates smoke-gateway; do
  docker volume create --label com.docker.compose.project=pyracast-smoke \
    --label "com.docker.compose.volume=$volume" "pyracast-smoke_$volume" >/dev/null
done
"${compose[@]}" run --rm -T --no-deps --user 0 --cap-add CHOWN --entrypoint python \
  --volume pyracast-smoke_smoke-certificates:/certificates \
  --volume pyracast-smoke_smoke-gateway:/data api - > "$temporary/ca.pem" <<'PY'
import datetime
import ipaddress
import os
from pathlib import Path
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

now = datetime.datetime.now(datetime.UTC)
ca_key = ec.generate_private_key(ec.SECP256R1())
ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Pyracast ephemeral smoke CA')])
ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
      .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
      .not_valid_before(now - datetime.timedelta(minutes=1))
      .not_valid_after(now + datetime.timedelta(days=1))
      .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
      .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
          key_encipherment=False, data_encipherment=False, key_agreement=False,
          key_cert_sign=True, crl_sign=True, encipher_only=None, decipher_only=None), critical=True)
      .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
      .sign(ca_key, hashes.SHA256()))
key = ec.generate_private_key(ec.SECP256R1())
certificate = (x509.CertificateBuilder()
      .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')]))
      .issuer_name(ca.subject).public_key(key.public_key())
      .serial_number(x509.random_serial_number())
      .not_valid_before(now - datetime.timedelta(minutes=1))
      .not_valid_after(now + datetime.timedelta(days=1))
      .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
      .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
          key_encipherment=False, data_encipherment=False, key_agreement=False,
          key_cert_sign=False, crl_sign=False, encipher_only=None, decipher_only=None), critical=True)
      .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
      .add_extension(x509.SubjectAlternativeName([
          x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
      .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
      .sign(ca_key, hashes.SHA256()))
for name, content in (
    ('localhost.pem', certificate.public_bytes(serialization.Encoding.PEM)),
    ('localhost-key.pem', key.private_bytes(serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
):
    path = Path('/certificates') / name
    path.write_bytes(content)
    path.chmod(0o400)
    os.chown(path, 10001, 10001)
os.chown('/data', 10001, 10001)
print(ca.public_bytes(serialization.Encoding.PEM).decode(), end='')
PY
"${compose[@]}" run --rm --no-deps --user 0 --cap-add CHOWN --entrypoint sh rabbitmq -c 'chown -R 999:999 /var/lib/rabbitmq'
"${compose[@]}" run --rm --no-deps --user 0 --cap-add CHOWN --entrypoint sh postgres -c 'chown -R 70:70 /var/lib/postgresql'
"${compose[@]}" up -d --wait --wait-timeout 120 postgres rabbitmq
mkdir -p "$temporary/deploy"
"${compose[@]}" config > "$temporary/deploy/compose.yaml"
: > "$temporary/deploy/release.env"
cp "$root/deploy/bootstrap.sql" "$temporary/deploy/bootstrap.sql"
bootstrap=(uv run --no-project --python 3.15.2 python "$root/deploy/bootstrap_database.py")
"${bootstrap[@]}" converge "$temporary" "$temporary"
"${bootstrap[@]}" converge "$temporary" "$temporary"
"${bootstrap[@]}" switch-runtime "$temporary" "$temporary"
runtime_connects() {
  "${compose[@]}" run --rm --no-deps api python -c \
    'import django; django.setup(); from django.db import connection; connection.ensure_connection()'
}
runtime_connects
if [[ $part == service ]]; then
# Password changes log nothing even while the server logs, samples and parses every statement.
superuser=("${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d pyracast)
logging=(log_statement log_min_duration_statement log_transaction_sample_rate debug_print_parse)
"${superuser[@]}" -c "ALTER SYSTEM SET log_statement = 'all'" \
  -c 'ALTER SYSTEM SET log_min_duration_statement = 0' \
  -c 'ALTER SYSTEM SET log_transaction_sample_rate = 1' \
  -c 'ALTER SYSTEM SET debug_print_parse = on' -c 'SELECT pg_reload_conf()'
for attempt in {1..10}; do
  if [[ $("${superuser[@]}" -Atc 'SHOW log_statement') == all ]]; then break; fi
  (( attempt < 10 )) && sleep 1
done
"${superuser[@]}" -Atc "SELECT 'smoke-logged-probe'"
"${superuser[@]}" -Atc 'SELECT count(*) FROM pg_stat_statements' >/dev/null
mkdir "$temporary/rotated"
printf 'PGUSER=pyracast_links\nPGPASSWORD=smoke-links-rotated\n' > "$temporary/rotated/links.env"
printf 'PGUSER=pyracast_app\nPGPASSWORD=smoke-rotated\n' > "$temporary/rotated/runtime.env"
printf 'PGUSER=pyracast_owner\nPGPASSWORD=smoke-owner-rotated\n' > "$temporary/rotated/migration.env"
"${bootstrap[@]}" converge "$temporary" "$temporary/rotated"
"${bootstrap[@]}" converge "$temporary" "$temporary"
"${bootstrap[@]}" switch-runtime "$temporary" "$temporary/rotated"
if runtime_connects; then exit 1; fi
"${bootstrap[@]}" switch-runtime "$temporary" "$temporary"
for name in "${logging[@]}"; do "${superuser[@]}" -c "ALTER SYSTEM RESET $name"; done
"${superuser[@]}" -c 'SELECT pg_reload_conf()'
runtime_connects
database_log=$("${compose[@]}" logs --no-log-prefix postgres)
[[ $database_log == *smoke-logged-probe* ]]
[[ $database_log != *SCRAM-SHA-256* && $database_log != *smoke-rotated* ]]
[[ $database_log != *smoke-links-rotated* && $database_log != *smoke-owner-rotated* && $database_log != *'ALTER ROLE pyracast_'* ]]
# The installer reads exit 3 as a due migration and any other failure as a refusal.
due=0
"${compose[@]}" run --rm --no-deps migrate pyracast check_release || due=$?
[[ $due == 3 ]]
fi
"${compose[@]}" run --rm --no-deps migrate
"${compose[@]}" run --rm --no-deps --user 0 --cap-add CHOWN dispatcher python -c "import os; os.chown('/market-rules', 65532, 65532)"
"${bootstrap[@]}" converge "$temporary" "$temporary"
"${compose[@]}" run --rm --no-deps dispatcher pyracast publish_market_rules
check_links() {
  "${compose[@]}" run --rm -T --no-deps links python - <<'PY'
import django
django.setup()
from django.db import connection
with connection.cursor() as cursor:
    cursor.execute("SELECT current_user, current_setting('transaction_read_only'), "
                   "has_any_column_privilege('auth_user', 'SELECT'), "
                   "has_column_privilege('links_sourcegrant', 'progress', 'UPDATE')")
    assert cursor.fetchone() == ('pyracast_links', 'off', False, True)
PY
}
check_links
if [[ $part == restore && $(uname) == Linux ]]; then
uv run --no-project --python 3.15.2 python - "$temporary" "$root" <<'PY'
import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[2])
from deploy import backup, frozen, reset_database as db

directory = Path(sys.argv[1]) / "freeze"
def release(letter):
    path = directory / (letter * 40 + "-" + letter * 12)
    shutil.copytree(directory.parent / "deploy", path / "deploy")
    return path

old, new = release("a"), release("b")
host = db.Host(directory / "config", old, "smoke", "", marker=directory / "marker", state=directory)
host.marker.write_text(json.dumps({"revision": new.name[:40], "started_at": "smoke"}))
def oid(name):
    return db.psql(host, "postgres", "-Atc", f"SELECT oid FROM pg_database WHERE datname='{name}'").strip()

original = oid("pyracast")
counts = db.table_counts(host)
frozen.create(host, new.name)
assert oid("pyracast_before") == original != oid("pyracast")
db.psql(host, "pyracast", "-c", "DELETE FROM django_migrations")
compose = db.compose(host)
container = db.capture([*compose, "ps", "-q", "postgres"]).strip()
db.capture(["docker", "kill", container])
# The kill returns before the exit; Compose would take the dying container for a running one.
db.capture(["docker", "wait", container])
db.capture([*compose, "up", "-d", "--wait", "--no-deps", "postgres"])
point = frozen.read(host, host.marker.read_bytes())
def reject_wrong_oid(script):
    try:
        db.psql(host, "postgres", "-v", "original=0", script=script)
    except subprocess.CalledProcessError:
        assert oid("pyracast_before") == original
    else:
        raise AssertionError("A different database was accepted")

reject_wrong_oid(frozen.ROLLBACK)
(host.state / "frozen.reserve").unlink()
frozen.rollback(host)
point.save(host.frozen)
frozen.rollback(host)
assert oid("pyracast") == original and db.table_counts(host) == counts
db.check_roles(host)
frozen.create(host, new.name)
for role in ("pyracast_app", "pyracast_links"):
    db.psql(host, "postgres", "-c", f"ALTER ROLE {role} IN DATABASE pyracast SET default_transaction_read_only = on")
host = dataclasses.replace(host, release=new)
frozen.enable_writes(host)
db.check_roles(host)
assert not db.psql(host, "postgres", "-Atc", "SELECT 1 FROM pg_db_role_setting WHERE "
                   "setrole IN ('pyracast_app'::regrole, 'pyracast_links'::regrole) AND 'default_transaction_read_only=on'=ANY(setconfig)")
host.marker.unlink()
db.psql(host, "pyracast", "-c", "CREATE TABLE after_open AS SELECT 1 AS id")
reject_wrong_oid(frozen.RETIRE)
backup.upload_backup = lambda bucket, name, archive: shutil.copyfile(archive, directory / "upload")
assert frozen.finish_backup(host) == 0
assert (directory / "upload").stat().st_size
assert not host.frozen_backup.exists() and not oid("pyracast_before")
assert db.psql(host, "pyracast", "-Atc", "SELECT id FROM after_open").strip() == "1"
db.psql(host, "pyracast", "-c", "DROP TABLE after_open")
PY
fi
if [[ $part == service ]]; then
"${compose[@]}" run --rm --no-deps migrate pyracast check_release
no_broker=("${compose[@]}" run --rm -T --no-deps --env PYRACAST_RABBITMQ_URL=)
refused=0
deploy_check=$("${no_broker[@]}" migrate pyracast check --deploy --fail-level WARNING 2>&1) || refused=$?
[[ $refused != 0 && $deploy_check == *background.E001* ]]
no_weather_key=("${compose[@]}" run --rm -T --no-deps --env PYRACAST_OPENMETEO_API_KEY=)
"${no_weather_key[@]}" migrate pyracast check --deploy --fail-level WARNING
bad_weather_key=("${compose[@]}" run --rm -T --no-deps --env "PYRACAST_OPENMETEO_API_KEY=bad key")
refused=0
deploy_check=$("${bad_weather_key[@]}" migrate pyracast check --deploy --fail-level WARNING 2>&1) || refused=$?
[[ $refused != 0 && $deploy_check == *hosted_weather.E001* ]]
refused=0
missing_broker=$("${no_broker[@]}" worker 2>&1) || refused=$?
[[ $refused != 0 && $missing_broker == *PYRACAST_RABBITMQ_URL* ]]
fi
"${compose[@]}" up -d --wait --wait-timeout 180
# The ephemeral CA has no revocation service; Schannel still verifies its chain and hostname.
tls_curl=(curl --silent --show-error --ssl-revoke-best-effort --cacert "$temporary/ca.pem")
secure_curl=("${tls_curl[@]}" --fail)
ready() { [[ $("${secure_curl[@]}" https://localhost:18443/health/ready/) == ok ]]; }
ready
if [[ $part == service ]]; then
# A light release leaves the support containers alone: from its own directory and staged secrets, their
# services must hash to the label the running containers carry. Only new gateway files change it.
next="$temporary/next"
cp -R "$root/deploy" "$next"
cp "$RUNTIME_ENV_FILE" "$LINKS_ENV_FILE" "$BROKER_ENV_FILE" "$DATABASE_ENV_FILE" "$next/"
next_hash() {
  local folder
  folder=$(gateway_files "$next")
  LINKS_ENV_FILE="$next/links.env" RUNTIME_ENV_FILE="$next/runtime.env" BROKER_ENV_FILE="$next/broker.env" DATABASE_ENV_FILE="$next/database.env" \
    GATEWAY_ROUTES="$folder/routes.yml" ORIGIN_PULL_CA="$folder/origin-pull-ca.pem" \
    docker compose -p pyracast-smoke -f "$next/compose.yaml" -f "$next/compose.smoke.yaml" config --hash "$1"
}
running_hash() {
  docker inspect --format '{{.State.Health.Status}} {{index .Config.Labels "com.docker.compose.config-hash"}}' \
    "$("${compose[@]}" ps --quiet "$1")"
}
for service in postgres rabbitmq gateway; do
  expected=$(next_hash "$service")
  [[ $(running_hash "$service") == "healthy ${expected#* }" ]]
done
echo '# changed' >> "$next/routes.yml"
expected=$(next_hash gateway)
[[ -n $expected && $(running_hash gateway) != "healthy ${expected#* }" ]]
"${secure_curl[@]}" https://localhost:18443/ >/dev/null
untrusted_status=0
curl --silent --ssl-revoke-best-effort --output /dev/null https://localhost:18443/ || untrusted_status=$?
[[ $untrusted_status == 60 ]]
"${secure_curl[@]}" https://localhost:18443/static/admin/css/base.css >/dev/null
[[ $("${secure_curl[@]}" https://localhost:18444/health/ready/) == ok ]]
# The gateway owns the transport headers; each appears once with exactly this value.
exact_headers() {
  local headers expected
  headers=$("${secure_curl[@]}" --output /dev/null --dump-header - "https://localhost:18443$1")
  headers=${headers,,}
  headers=${headers//$'\r'/}
  for expected in \
    'strict-transport-security: max-age=31536000' \
    'x-content-type-options: nosniff' \
    'permissions-policy: camera=(), microphone=(), geolocation=()' \
    'cross-origin-opener-policy: same-origin' \
    'referrer-policy: same-origin'; do
    [[ $(grep -c "^${expected%%:*}:" <<<"$headers") == 1 ]]
    grep -qxF "$expected" <<<"$headers"
  done
  if grep -q '^server:' <<<"$headers"; then return 1; fi
}
exact_headers /
exact_headers /app/
exact_headers /api/session/
exact_headers /admin/login/
exact_headers /health/live/
[[ $(curl --silent --show-error --output /dev/null --write-out '%{redirect_url}' \
  http://localhost:18080/) == https://localhost:18443/ ]]
app_file() {
  local headers expected
  headers=$("${secure_curl[@]}" --output "$temporary/app-file" --dump-header - "https://localhost:18443$1")
  headers=${headers,,}
  headers=${headers//$'\r'/}
  [[ $(head -n 1 <<<"$headers") == http/*' 200'* ]]
  for expected in "${@:2}"; do
    grep -qxF "$expected" <<<"$headers"
  done
  if grep -q '^service-worker-allowed:' <<<"$headers"; then return 1; fi
}
app_file /app/sw.js 'content-type: text/javascript' 'cache-control: no-store' \
  "content-security-policy: default-src 'none'; connect-src 'self'"
app_file /app/manifest.webmanifest 'content-type: application/manifest+json'
"${compose[@]}" exec -T api python -c '
import json, sys
manifest = json.load(sys.stdin)
assert [manifest[member] for member in ("id", "start_url", "scope")] == ["/app/"] * 3, manifest
' < "$temporary/app-file"
for icon in any-192 any-512 maskable-192 maskable-512 apple-touch-icon; do
  app_file "/app/icons/$icon.png" 'content-type: image/png'
done
app_file /market-rules.json 'content-type: application/json' 'cache-control: private, no-store'
app_file /market-month/2025-01/ 'content-type: application/json' 'cache-control: private, no-store'
app_file / 'cache-control: private, no-store'
app_file /app/ 'cache-control: private, no-store'
# Each router refuses one byte over its body limit; the API answers with its error body.
too_large() {
  head -c "$1" /dev/zero | "${tls_curl[@]}" --data-binary @- --output "$temporary/too-large" \
    --write-out '%{http_code}' "https://localhost:18443$2"
}
[[ $(too_large 8388609 /api/tenants/1/regions/1/plants/1/production/imports/) == 413 ]]
[[ $(<"$temporary/too-large") == '{"code": "request_too_large", "message": "Something went wrong. Try again."}' ]]
[[ $(too_large 2621441 /api/session/) == 413 ]]
[[ $(<"$temporary/too-large") == '{"code": "request_too_large", "message": "Something went wrong. Try again."}' ]]
[[ $(too_large 2621441 /api/auth/browser/v1/config) == 413 ]]
[[ $(<"$temporary/too-large") == '{"code": "request_too_large", "message": "Something went wrong. Try again."}' ]]
[[ $(too_large 2621441 /api/csp-reports/) == 413 ]]
[[ $(<"$temporary/too-large") == '{"code": "request_too_large", "message": "Something went wrong. Try again."}' ]]
[[ $(too_large 2621441 /admin/login/) == 413 ]]
[[ $(too_large 1048577 /health/ready/) == 413 ]]
[[ $(too_large 1048577 /) == 413 ]]
# A report that the narrow rate admits reaches the application.
[[ $("${tls_curl[@]}" --output /dev/null --write-out '%{http_code}' \
  --header 'Content-Type: application/csp-report' --data '{"csp-report": {}}' \
  https://localhost:18443/api/csp-reports/) == 204 ]]
# Concurrent bodies spill to /tmp under the memory target, leaving the gateway running.
gateway_id=$("${compose[@]}" ps --quiet gateway)
head -c 2621440 /dev/zero > "$temporary/body"
burst_pids=()
for ((i = 0; i < 32; i++)); do
  "${tls_curl[@]}" --max-time 30 --data-binary "@$temporary/body" --output /dev/null \
    https://localhost:18443/api/session/ &
  burst_pids+=($!)
  "${tls_curl[@]}" --max-time 30 --data-binary "@$temporary/body" --output /dev/null \
    https://localhost:18443/admin/login/ &
  burst_pids+=($!)
done
for pid in "${burst_pids[@]}"; do wait "$pid" || true; done
rm -f "$temporary/body"
[[ $("${compose[@]}" ps --quiet gateway) == "$gateway_id" ]]
[[ $(docker inspect --format '{{.State.Running}} {{.State.OOMKilled}} {{.RestartCount}}' "$gateway_id") == 'true false 0' ]]
"${secure_curl[@]}" https://localhost:18443/app/ >/dev/null
ready
[[ $("${secure_curl[@]}" -H 'X-Real-IP: invalid' -H 'X-Forwarded-Proto: http' \
  -H 'X-Forwarded-For: invalid' -H 'Forwarded: for=invalid' https://localhost:18443/health/ready/) == ok ]]
[[ $("${secure_curl[@]}" -H 'X_Real_IP: invalid' -H 'X_Forwarded_Proto: http' \
  -H 'X_Forwarded_For: invalid' https://localhost:18443/health/ready/) == ok ]]
"${secure_curl[@]}" -H 'X-Real-IP: invalid' -H 'X_Real_IP: invalid' \
  -H 'X.Real.IP: invalid' -H 'X-Pyracast-Client-IP: 127.0.0.1' \
  -H 'X-Forwarded-Proto: http' -H 'X_Forwarded_Proto: http' \
  -H 'X.Forwarded.Proto: http' \
  -H 'X-Forwarded-For: invalid' -H 'X_Forwarded_For: invalid' \
  -H 'X.Forwarded.For: invalid' \
  -H 'Forwarded: for=invalid' https://localhost:18443/__smoke/headers \
  | "${compose[@]}" exec -T api python -c '
import ipaddress, json, sys
headers = {key.lower(): value for key, value in json.load(sys.stdin).items()}
assert headers["x-forwarded-proto"] == "https", headers
ipaddress.ip_address(headers["x-real-ip"])
for address in headers["x-forwarded-for"].split(","):
    ipaddress.ip_address(address.strip())
assert not {"forwarded", "x_real_ip", "x_forwarded_proto", "x_forwarded_for",
            "x.real.ip", "x.forwarded.proto", "x.forwarded.for",
            "x-pyracast-client-ip"} & headers.keys(), headers
'
# The internal network gives the probe an actual socket peer in a trusted Cloudflare range.
cloudflare_headers=$("${compose[@]}" exec -T --env "SMOKE_CA=$(cat "$temporary/ca.pem")" header-probe python - <<'PY'
import http.client
import os
import socket
import ssl
context = ssl.create_default_context(cadata=os.environ['SMOKE_CA'])
context.minimum_version = ssl.TLSVersion.TLSv1_2
with socket.create_connection(('173.245.48.2', 8443), timeout=10) as connection:
    with context.wrap_socket(connection, server_hostname='localhost') as secure:
        secure.sendall(b'GET /__smoke/headers HTTP/1.1\r\nHost: localhost\r\n'
                       b'X-Forwarded-For: 127.0.0.1, 198.51.100.7\r\n'
                       b'X-Real-IP: 127.0.0.1\r\nCF-Connecting-IP: 127.0.0.1\r\n'
                       b'Connection: close\r\n\r\n')
        response = http.client.HTTPResponse(secure)
        response.begin()
        assert response.status == 200, response.status
        print(response.read().decode())
PY
)
printf '%s' "$cloudflare_headers" | "${compose[@]}" exec -T api python -c '
import json
import sys
import django
django.setup()
from django.http import HttpResponse
from django.test import RequestFactory
from pyracast.proxy import TrustedProxyHeaders
headers = {key.lower(): value for key, value in json.load(sys.stdin).items()}
assert headers["x-forwarded-for"].split(",")[-1].strip() == "173.245.48.3", headers
request = RequestFactory().get("/", REMOTE_ADDR="172.30.80.2", **{
    "HTTP_" + key.upper().replace("-", "_"): value for key, value in headers.items()})
TrustedProxyHeaders(lambda request: HttpResponse())(request)
assert request.META["HTTP_X_PYRACAST_CLIENT_IP"] == "198.51.100.7", request.META
assert "HTTP_CF_CONNECTING_IP" not in request.META
'
# Each router keeps its own rate and in-flight budget for each client, keyed by the edge's address;
# a held request is one whose body never arrives.
"${compose[@]}" exec -T --env "SMOKE_CA=$(cat "$temporary/ca.pem")" \
  --env RATE_AVERAGE=20 --env RATE_BURST=100 --env NARROW_AVERAGE=0.5 --env NARROW_BURST=20 --env IN_FLIGHT=32 header-probe python - <<'PY'
import http.client
import os
import socket
import ssl
import time
context = ssl.create_default_context(cadata=os.environ['SMOKE_CA'])
context.minimum_version = ssl.TLSVersion.TLSv1_2
ROUTERS = {
    'backend': '/health/live/',
    'api': '/api/session/',
    'api_production_import': '/api/tenants/1/regions/1/plants/1/production/imports/',
    'authentication': '/api/auth/browser/v1/config',
    'api_browser_reports': '/api/csp-reports/',
    'admin': '/admin',
    'frontend': '/robots.txt',
}
NARROW = {'authentication', 'api_browser_reports'}

def connect():
    connection = http.client.HTTPSConnection('localhost', 8443, timeout=10)
    connection.sock = context.wrap_socket(
        socket.create_connection(('173.245.48.2', 8443), timeout=10), server_hostname='localhost')
    return connection

def statuses(path, client, count):
    connection = connect()
    seen = []
    for _ in range(count):
        connection.request('GET', path, headers={'Host': 'localhost', 'X-Forwarded-For': client})
        response = connection.getresponse()
        response.read()
        seen.append(response.status)
        if response.will_close:
            connection.close()
            connection = connect()
    connection.close()
    return seen

def admitted_before_refusal(path, client):
    connection = connect()
    admitted = 0
    started = time.monotonic()
    while True:
        connection.request('GET', path, headers={'Host': 'localhost', 'X-Forwarded-For': client})
        response = connection.getresponse()
        response.read()
        if response.status == 429:
            break
        assert response.status < 500 and admitted < 1000, (path, response.status, admitted)
        admitted += 1
        if response.will_close:
            connection.close()
            connection = connect()
    connection.close()
    return admitted, time.monotonic() - started

for router, path in ROUTERS.items():
    prefix = 'NARROW' if router in NARROW else 'RATE'
    burst, average = int(os.environ[f'{prefix}_BURST']), float(os.environ[f'{prefix}_AVERAGE'])
    admitted, elapsed = admitted_before_refusal(path, '198.51.100.21')
    assert burst <= admitted <= burst + average * elapsed + 1, (router, admitted, elapsed)
assert statuses('/health/live/', '198.51.100.22', 1) == [200]

def held(path, client):
    secure = context.wrap_socket(
        socket.create_connection(('173.245.48.2', 8443), timeout=10), server_hostname='localhost')
    secure.sendall(f'POST {path} HTTP/1.1\r\nHost: localhost\r\nX-Forwarded-For: {client}\r\n'
                   'Content-Type: application/json\r\nContent-Length: 2\r\n\r\n'.encode())
    return secure

def eventually(path, client, refused):
    deadline = time.monotonic() + 10
    while ((status := statuses(path, client, 1)[0]) == 429) != refused and time.monotonic() < deadline:
        time.sleep(0.1)
    return status

# The narrow rate refuses one client before its in-flight budget fills.
held_paths = [path for router, path in ROUTERS.items() if router not in NARROW]
holding = []
for path in held_paths:
    assert statuses(path, '198.51.100.25', 1) != [429], path
    holding.append([held(path, '198.51.100.25') for _ in range(int(os.environ['IN_FLIGHT']))])
    assert eventually(path, '198.51.100.25', refused=True) == 429, path
assert statuses('/api/session/', '198.51.100.26', 1) == [200]
for path, sockets in zip(held_paths, holding):
    sockets.pop().close()
    assert eventually(path, '198.51.100.25', refused=False) != 429, path
    for secure in sockets:
        secure.close()
PY
[[ $(docker inspect --format '{{.Config.User}}' "$("${compose[@]}" ps -q gateway)") == 10001:10001 ]]
"${compose[@]}" exec -T api python -c '
import django
django.setup()
from django.utils import translation
with translation.override("tr"):
    assert translation.gettext("Continue to sign in") == "Giri\u015fe devam et"
'
fi
"${compose[@]}" exec -T api python - <<'PY'
import os
import time
from datetime import timedelta
import django
import psycopg
django.setup()
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.db import connection, ProgrammingError
from django.utils import timezone
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.hosted_weather.models import SatelliteLightDay
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.method_forecasts.weather_feeds import open_feeds_for_approval
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values, local_day
from pyracast.plants.models import MountingType, Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import submit_region
from pyracast.background.broker import make_broker
from pyracast.orchestration.kinds import STOP_JUDGEMENT
assert os.getuid() != 0
with connection.cursor() as cursor:
    cursor.execute("SELECT has_database_privilege('pyracast_owner', current_database(), 'CREATE')")
    assert cursor.fetchone() == (False,)
try:
    with connection.cursor() as cursor:
        cursor.execute('CREATE TABLE forbidden_runtime_ddl (id int)')
except ProgrammingError:
    pass
else:
    raise SystemExit('Runtime role unexpectedly owns DDL permission')
try:
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO django_migrations (app, name, applied) VALUES ('smoke', 'smoke', now())")
except ProgrammingError as error:
    assert getattr(error.__cause__, 'sqlstate', None) == '42501', error
else:
    raise SystemExit('Runtime role can write the migration ledger')
try:
    psycopg.connect(host='postgres', dbname='pyracast', user='postgres',
                    password='smoke-bootstrap-only', connect_timeout=5).close()
except psycopg.OperationalError as error:
    assert 'no pg_hba.conf entry' in str(error), error
else:
    raise SystemExit('The PostgreSQL superuser can sign in over TCP')
actor = User.objects.create_superuser(username='container-smoke', email='smoke@example.com',
                                      password='container-smoke-password')
EmailAddress.objects.create(user=actor, email=actor.email, primary=True, verified=True)
tenant = Tenant.objects.create(name='Container smoke')
region = submit_region(Platform(actor), tenant.pk, name='Synthetic Ankara', latitude=39.9,
                       longitude=32.8)
now = timezone.now()
plant = create_plant(
    Platform(actor), tenant.pk, region.pk,
    PlantParameters(name='Synthetic plant',
                    production_start=local_day(now, region.timezone) - timedelta(days=2)),
    Values(1, 1, mounting_type=MountingType.TRACKING))
assert approve_region(actor, region.pk, now, on_approved=open_feeds_for_approval,
                      verified_market_code=False)
point = rounded_point(region.latitude, region.longitude)
# The satellite light is already stored, so the job asks no weather service.
SatelliteLightDay.objects.bulk_create(
    SatelliteLightDay(latitude=coordinate_decimal(point.latitude),
                      longitude=coordinate_decimal(point.longitude),
                      utc_date=now.date() - timedelta(days=age), ghi_wm2={},
                      cell_latitude=point.latitude, cell_longitude=point.longitude, request={},
                      fetched_at=now)
    for age in range(4))
# Due tomorrow, so the dispatcher leaves the judgement to the message sent here.
Plant.objects.filter(pk=plant.pk).update(stops_unjudged_since=now - timedelta(days=1),
                                         stop_judgement_due_at=now + timedelta(days=1))
broker = make_broker()
try:
    STOP_JUDGEMENT.make_actor(broker).send(plant.pk)
finally:
    broker.close()
deadline = time.monotonic() + 90
while time.monotonic() < deadline:
    plant.refresh_from_db()
    if plant.stops_unjudged_since is None:
        break
    time.sleep(0.5)
assert plant.stops_unjudged_since is None, 'No worker finished the queued job.'
PY
"${compose[@]}" exec -T api python - <<'PY'
import django
django.setup()
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from pyracast.accounts.mfa import MFAAdapter
Authenticator.objects.create(user=User.objects.get(username='container-smoke'), type='totp',
                             data={'secret': MFAAdapter().encrypt('smoke-totp-seed')})
PY
if [[ $part == service ]]; then
cookies="$temporary/cookies"
csrf_token=$("${secure_curl[@]}" --cookie-jar "$cookies" https://localhost:18443/api/session/ \
  | "${compose[@]}" exec -T api python -c '
import json, sys
import django
django.setup()
from pyracast.accounts.language import LANGUAGES
session = json.load(sys.stdin)
signed_in_only = {"expires_at", "idle_seconds", "session_tag", "support"}
assert set(session) == {"user", "csrf_token", "language", *signed_in_only}, session
assert session["user"] is None and session["language"] in LANGUAGES, session
assert all(session[key] is None for key in signed_in_only), session
assert isinstance(session["csrf_token"], str) and session["csrf_token"], session
print(session["csrf_token"])
')
[[ $("${tls_curl[@]}" --cookie "$cookies" --cookie-jar "$cookies" \
  -H "X-CSRFToken: $csrf_token" -H 'Origin: https://localhost:18443' \
  --referer https://localhost:18443/app/ -H 'Content-Type: application/json' \
  --data '{"email":"smoke@example.com","password":"not-the-container-smoke-password"}' \
  --output "$temporary/sign-in.json" --write-out '%{http_code}' \
  https://localhost:18443/api/auth/browser/v1/auth/login) == 400 ]]
"${compose[@]}" exec -T api python -c '
import json, sys
errors = json.load(sys.stdin)["errors"]
assert [error["code"] for error in errors] == ["email_password_mismatch"], errors
' < "$temporary/sign-in.json"
[[ $("${secure_curl[@]}" https://localhost:18443/app/) == *'<title>Pyracast</title>'* ]]
uv run --no-project --python 3.15.2 python - "$temporary" "$root" <<'PY'
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from deploy import backup, host, rehearsal, reset_database
temporary = Path(sys.argv[1])
bucket = temporary / 'bucket'

def upload(_bucket, name, archive):
    (bucket / name).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(archive, bucket / name)

def download(_throwaway, directory, name):
    archive = directory / name.rsplit('/', 1)[-1]
    shutil.copyfile(bucket / name, archive)
    return archive

backup.upload_backup = upload
rehearsal.download = download
host.LAST_BACKUP = temporary / 'last-backup.json'
host.LAST_REHEARSAL = temporary / 'last-rehearsal.json'
host.REHEARSAL_LOCK = temporary / 'rehearsal.lock'
if not Path('/proc/uptime').exists():
    host.boot_clock = lambda: ('smoke', 1.0)
if importlib.util.find_spec('fcntl') is None:
    host.try_lock = lambda _stream: True
if sys.platform != 'linux':
    rehearsal.require_capacity = lambda *_arguments: None
reset_database.load_host = lambda config: reset_database.Host(
    config=config, release=temporary, bucket='smoke-backups', runtime_version='smoke',
    state=temporary / 'reset')
with tempfile.TemporaryDirectory() as directory:
    backup.store_backup(temporary, 'smoke-backups', 'hourly', Path(directory))
assert rehearsal.main([str(temporary / 'host.json')]) == 0
status = json.loads(host.LAST_REHEARSAL.read_text())
assert status['status'] == 'passed' and status['secrets'] >= 1, status
assert status['tables'] > 20 and status['rows'] > 0, status
PY
[[ -z $(docker ps --all --quiet --filter label=pyracast.rehearsal) ]]
[[ -z $(docker volume ls --quiet --filter label=pyracast.rehearsal) ]]
"${compose[@]}" exec -T dispatcher pyracast dispatch
"${compose[@]}" stop -t 30 dispatcher
# A live weather run under way is read to its end, at most seven minutes; a release waits for it too.
"${compose[@]}" stop -t 450 worker background links notifications
# Each drained and exited by itself; a container stopped by SIGKILL exits with 137.
for service in dispatcher worker background links notifications; do
  code=$(docker inspect --format '{{.State.ExitCode}}' "$("${compose[@]}" ps -aq "$service")")
  [[ $code == 0 ]] || { echo "$service exited with $code instead of draining." >&2; exit 1; }
done
# A release replaces api and web: what is sent in those seconds waits for them and arrives once.
imports=$("${compose[@]}" exec -T api python - <<'PY'
import django
django.setup()
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants.models import Plant
plant = Plant.objects.select_related('region').get()
member = User.objects.create_user(username='release-smoke', email='release-smoke@example.com',
                                  password='release-smoke-password')
EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
Membership.objects.create(user=member, tenant_id=plant.region.tenant_id, role=WorkspaceRole.ADMIN)
print(f'https://localhost:18443/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}'
      f'/plants/{plant.pk}/production/imports/')
PY
)
member=(--cookie "$cookies" -H 'Origin: https://localhost:18443' --referer https://localhost:18443/app/)
"${secure_curl[@]}" "${member[@]}" --cookie-jar "$cookies" -H "X-CSRFToken: $csrf_token" \
  -H 'Content-Type: application/json' --output /dev/null \
  --data '{"email":"release-smoke@example.com","password":"release-smoke-password"}' \
  https://localhost:18443/api/auth/browser/v1/auth/login
csrf_token=$("${secure_curl[@]}" "${member[@]}" --cookie-jar "$cookies" https://localhost:18443/api/session/ \
  | jq -er .csrf_token)
# The largest file the application takes, 7 MiB.
awk 'BEGIN {
  printf "%-255s\n", "Start,End,MW"
  for (row = 1; row < 28672; row++) printf "%-255s\n", "2026-10-01 12:00,2026-10-01 13:00,0.5"
}' > "$temporary/production.csv"
send_import() {
  "${tls_curl[@]}" "${member[@]}" -H "X-CSRFToken: $csrf_token" --form "file=@$temporary/production.csv" \
    --dump-header "$temporary/import-response" --output /dev/null --write-out '%{http_code}' "$imports"
}
"${compose[@]}" stop -t 30 api web
"${secure_curl[@]}" --output /dev/null https://localhost:18443/app/ &
held_page=$!
"${secure_curl[@]}" "${member[@]}" --output /dev/null --write-out '%{time_total}' "$imports" \
  > "$temporary/held-seconds" &
held_read=$!
send_import > "$temporary/held-import" &
held_import=$!
# Their start takes the rest of the 6 seconds the read must have waited.
sleep 5
"${compose[@]}" start api web
wait "$held_page"
wait "$held_read"
wait "$held_import"
[[ $(<"$temporary/held-import") == 201 ]]
echo "The gateway held a read for $(<"$temporary/held-seconds") s."
jq -e '. >= 6' "$temporary/held-seconds" >/dev/null
"${compose[@]}" exec -T api python -c '
import sys
import django
django.setup()
from pyracast.plants.models import ProductionImportJob
assert bytes(ProductionImportJob.objects.get().file_bytes) == sys.stdin.buffer.read()
' < "$temporary/production.csv"
# During a migration a write cannot reach Django, even while an in-flight request drains.
notice="$temporary/gateway-maintenance/notice"
wait_for_app_status() {
  for _ in {1..20}; do
    if [[ $("${tls_curl[@]}" --max-time 2 --output /dev/null --write-out '%{http_code}' \
      https://localhost:18443/app/) == "$1" ]]; then return 0; fi
    sleep 0.5
  done
  return 1
}
static_headers() {
  "${secure_curl[@]}" -H 'Accept-Encoding: gzip' --output /dev/null --dump-header - \
    https://localhost:18443/static/admin/css/base.css \
    | grep -Ei '^(cache-control|content-encoding|content-type|vary):' | sort
}
serving_headers=$(static_headers)
install -m 0644 "$root/deploy/notice.yml" "$notice.next"
mv "$notice.next" "$notice.yml"
wait_for_app_status 503
"${compose[@]}" stop -t 30 api
[[ $(static_headers) == "$serving_headers" ]]
for path in / /robots.txt /sitemap.xml /market-rules.json /app/sw.js; do
  "${secure_curl[@]}" --output /dev/null "https://localhost:18443$path"
done
for path in /app/proof/ /admin/login/; do
  [[ $("${tls_curl[@]}" --max-time 2 -H 'Accept: text/html' --output "$temporary/page" \
    --write-out '%{http_code}' "https://localhost:18443$path") == 503 ]]
  grep -qF '<title>Pyracast maintenance</title>' "$temporary/page"
done
[[ $("${tls_curl[@]}" --max-time 2 --data '{}' --dump-header "$temporary/refused" \
  --output "$temporary/report" --write-out '%{http_code}' https://localhost:18443/api/csp-reports/) == 503 ]]
grep -qi '^x-pyracast-write: refused' "$temporary/refused"
jq -e '.code == "maintenance"' "$temporary/report" >/dev/null
rm "$notice.yml"
wait_for_app_status 200
[[ $("${tls_curl[@]}" --max-time 10 --output /dev/null --write-out '%{http_code}' \
  https://localhost:18443/health/ready/) == 503 ]]
# In place of api: takes the start of each request and breaks the connection.
"${compose[@]}" run --detach --no-deps --use-aliases --name pyracast-smoke-breaking --entrypoint python api -c '
import socket
with socket.create_server(("", 8000)) as server:
    while True:
        connection, _ = server.accept()
        with connection:
            print(connection.recv(1024).split(b" ")[0].decode(), flush=True)
'
[[ $(send_import) == 503 ]]
if grep -qi '^x-pyracast-write:' "$temporary/import-response"; then exit 1; fi
[[ $(docker logs pyracast-smoke-breaking | grep -cx POST) == 1 ]]
docker rm --force pyracast-smoke-breaking
"${compose[@]}" start api
ready
fi

if [[ $part == reset || $part == restore ]]; then
# The smoke substitutes bucket upload, runtime secrets, systemctl, public readiness and Windows locking.
cat > "$temporary/reset_tool.py" <<'PY'
import contextlib
import importlib.util
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deploy import reset_database
temporary = Path(sys.argv[2])

def upload(_bucket, name, archive):
    target = temporary / 'bucket' / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(archive.read_bytes())

def site_ready(_host, attempts):
    result = subprocess.run(
        ['curl', '--silent', '--show-error', '--fail', '--ssl-revoke-best-effort',
         '--cacert', str(temporary / 'ca.pem'), '--retry', str(attempts), '--retry-delay', '2',
         '--retry-all-errors', 'https://localhost:18443/health/ready/'],
        capture_output=True, text=True, check=False)
    return result.returncode == 0 and result.stdout.strip() == 'ok'

reset_database.upload_backup = upload
reset_database.site_ready = site_ready
reset_database.write_runtime_secrets = lambda _host: None
run = subprocess.run
subprocess.run = lambda command, *args, **kwargs: (
    subprocess.CompletedProcess(command, 0) if command[0] == 'systemctl'
    else run(command, *args, **kwargs))
if importlib.util.find_spec('fcntl') is None:
    reset_database.exclusive_lock = lambda _path, _busy: contextlib.nullcontext()
reset_database.load_host = lambda config: reset_database.Host(
    config=config, release=temporary, bucket='smoke-backups', runtime_version='smoke',
    marker=temporary / 'release-blocked', lock=temporary / 'release.lock',
    state=temporary / 'reset', environment=temporary)
raise SystemExit(reset_database.main([str(temporary / 'host.json'), *sys.argv[3:]]))
PY
reset_tool=(uv run --no-project --python 3.15.2 python "$temporary/reset_tool.py" "$root" "$temporary")
# Leaves the application stopped under the marker and names the archive it took in $object.
prepare() {
  "${reset_tool[@]}" prepare | tee "$temporary/prepare.log"
  object=$(sed -n 's|^  Object:  gs://smoke-backups/||p' "$temporary/prepare.log")
}
fi
# The ways back from a maintenance: abort before the database changes, restore after it.
if [[ $part == restore ]]; then
"${compose[@]}" exec -T api python - <<'PY'
import django
django.setup()
from django.contrib.auth.models import User
User.objects.create_user(username='reset-smoke', email='reset-smoke@example.com',
                         password='reset-smoke-sign-in-4c1e9a')
PY
application_running() {
  "${compose[@]}" ps --services --status running api web dispatcher worker background links notifications
}
"${reset_tool[@]}" prepare
[[ -f "$temporary/release-blocked" ]]
[[ -z $(application_running) ]]
[[ $("${tls_curl[@]}" --max-time 10 -H 'Accept: text/html' --dump-header "$temporary/notice.headers" \
  --output "$temporary/notice.html" --write-out '%{http_code}' https://localhost:18443/app/) == 503 ]]
grep -qi '^retry-after: 60' "$temporary/notice.headers"
grep -qF '<title>Pyracast maintenance</title>' "$temporary/notice.html"
[[ $("${tls_curl[@]}" -H 'Accept-Language: en' --output "$temporary/notice.json" \
  --write-out '%{http_code}' https://localhost:18443/api/session/) == 503 ]]
[[ $(<"$temporary/notice.json") == '{"code": "maintenance", "message": "Pyracast is being updated. Try again in a minute; your data is safe.", "retry_after": 60}' ]]
[[ $("${tls_curl[@]}" -H 'Accept-Language: tr' https://localhost:18443/api/session/) == *'"message": "Pyracast g\u00fcncelleniyor.'* ]]
"${reset_tool[@]}" abort
[[ ! -e "$temporary/release-blocked" ]]
ready
# A release that fails after maintenance began leaves the application stopped; restore recovers it.
# The drop stands for what it broke. The other tables stay, so restore has to replace the database.
prepare
"${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d pyracast \
  -c 'DROP TABLE auth_user, plants_plant CASCADE'
"${reset_tool[@]}" restore --confirm "$object"
check_links
[[ ! -e "$temporary/release-blocked" ]]
ready
"${compose[@]}" exec -T api python - <<'PY'
import django
django.setup()
from django.contrib.auth.models import User
from django.db import connection, ProgrammingError
from pyracast.plants.models import Plant
assert User.objects.get(username='reset-smoke').check_password('reset-smoke-sign-in-4c1e9a')
assert Plant.objects.exists()
with connection.cursor() as cursor:
    cursor.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'public' "
                   "AND tableowner <> 'pyracast_owner'")
    assert cursor.fetchone() == (0,)
try:
    with connection.cursor() as cursor:
        cursor.execute('CREATE TABLE forbidden_runtime_ddl (id int)')
except ProgrammingError:
    pass
else:
    raise SystemExit('Runtime role unexpectedly owns DDL permission after the restore')
PY
fi
if [[ $part == reset ]]; then
prepare
[[ $object == postgres/*-prereset-*.dump ]]
cmp "$temporary/bucket/$object" "$temporary/reset/${object##*/}"
"${reset_tool[@]}" reset --confirm "$object"
[[ -f "$temporary/release-blocked" ]]
refused=0
"${reset_tool[@]}" abort || refused=$?
[[ $refused == 2 ]]
[[ $("${compose[@]}" exec -T postgres psql -X -U postgres -d pyracast -Atc \
  "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") == 0 ]]
# The installer's pre-release dump and migrate run from zero under the restricted owner.
"${compose[@]}" exec -T postgres pg_dump -U postgres -d pyracast --format=custom --compress=zstd:3 > "$temporary/empty.dump"
[[ -s "$temporary/empty.dump" ]]
"${compose[@]}" run --rm --no-deps migrate
"${compose[@]}" run --rm --no-deps migrate pyracast migrate --check
"${bootstrap[@]}" converge "$temporary" "$temporary"
check_links
"${compose[@]}" up -d --wait --wait-timeout 180
ready
"${compose[@]}" exec -T api python - <<'PY'
import django
django.setup()
from django.db import connection, ProgrammingError
from pyracast.plants.models import Plant
assert not Plant.objects.exists()
try:
    with connection.cursor() as cursor:
        cursor.execute('CREATE TABLE forbidden_runtime_ddl (id int)')
except ProgrammingError:
    pass
else:
    raise SystemExit('Runtime role unexpectedly owns DDL permission after the reset')
PY
fi

if [[ $part == service ]]; then
# Authenticated Origin Pulls: once the host names the edge's authority, a handshake needs its certificate.
"${compose[@]}" run --rm -T --no-deps --entrypoint python api - > "$temporary/edge.json" <<'PY'
import datetime
import json
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

now = datetime.datetime.now(datetime.UTC)

def issue(name):
    authority_key = ec.generate_private_key(ec.SECP256R1())
    authority_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f'{name} CA')])
    authority = (x509.CertificateBuilder().subject_name(authority_name).issuer_name(authority_name)
          .public_key(authority_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(minutes=1))
          .not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .sign(authority_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (x509.CertificateBuilder()
          .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
          .issuer_name(authority.subject).public_key(key.public_key())
          .serial_number(x509.random_serial_number())
          .not_valid_before(now - datetime.timedelta(minutes=1))
          .not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
          .sign(authority_key, hashes.SHA256()))
    return (authority.public_bytes(serialization.Encoding.PEM).decode(),
            certificate.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode())

authority, certificate, key = issue('Pyracast smoke edge')
_, stranger_certificate, stranger_key = issue('Pyracast smoke stranger')
print(json.dumps({'authority': authority, 'certificate': certificate, 'key': key,
                  'stranger_certificate': stranger_certificate, 'stranger_key': stranger_key}))
PY
for field in authority certificate key stranger_certificate stranger_key; do
  jq -er ".$field" "$temporary/edge.json" > "$temporary/edge-$field.pem"
done
chmod 644 "$temporary/edge-authority.pem"
edge_authority="$temporary/edge-authority.pem"
if command -v cygpath >/dev/null; then edge_authority=$(cygpath -m "$edge_authority"); fi
edge=(--cert "$temporary/edge-certificate.pem" --key "$temporary/edge-key.pem")
stranger=(--cert "$temporary/edge-stranger_certificate.pem" --key "$temporary/edge-stranger_key.pem")
# curl reports a handshake the gateway refuses as 35 (connect) or 56 (receive), never as an HTTP error.
refused_handshake() {
  local status=0
  "${secure_curl[@]}" --http1.1 --output /dev/null "$@" https://localhost:18443/health/ready/ 2>/dev/null \
    || status=$?
  [[ $status == 35 || $status == 56 ]]
}
# After a reboot the program's file pages count against the container's memory beside Go's heap and the tmpfs.
gateway=$("${compose[@]}" ps -q gateway)
program=$(docker cp "$gateway:/traefik" - | tar -xO | wc -c)
memory=$(docker inspect --format '{{.HostConfig.Memory}}' "$gateway")
((program + (64 + 32) * 1024 * 1024 <= memory)) || {
  echo "The gateway's program of $program bytes no longer fits its memory limit; raise mem_limit." >&2
  exit 1
}
ORIGIN_PULL=required ORIGIN_PULL_CA="$edge_authority" \
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 120 gateway
[[ $("${secure_curl[@]}" --retry 10 --retry-delay 1 --retry-all-errors \
  "${edge[@]}" https://localhost:18443/health/ready/) == ok ]]
refused_handshake
refused_handshake "${stranger[@]}"
[[ $("${secure_curl[@]}" "${edge[@]}" https://localhost:18443/health/ready/) == ok ]]
# Host-local probes keep working without the edge's certificate on the loopback entrypoint.
[[ $("${secure_curl[@]}" https://localhost:18444/health/ready/) == ok ]]
probe_origin_pull=(uv run --no-project --python 3.15.2 python
  "$root/deploy/probe_origin_pull.py" localhost --port 18443 --cafile "$temporary/ca.pem")
"${probe_origin_pull[@]}" --attempts 1
# An authority Traefik cannot load leaves the public routers unbuilt; only the loopback one serves.
printf -- '-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n' > "$temporary/edge-invalid.pem"
chmod 644 "$temporary/edge-invalid.pem"
invalid_authority="$temporary/edge-invalid.pem"
if command -v cygpath >/dev/null; then invalid_authority=$(cygpath -m "$invalid_authority"); fi
ORIGIN_PULL=required ORIGIN_PULL_CA="$invalid_authority" \
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 120 gateway
[[ $("${secure_curl[@]}" --retry 10 --retry-delay 1 --retry-all-errors \
  https://localhost:18444/health/ready/) == ok ]]
refused=0
observed=$("${probe_origin_pull[@]}" --attempts 3 --interval 1 2>&1) || refused=$?
[[ $refused == 1 && $observed == *'closed the connection during the handshake'* ]]
refused_handshake "${edge[@]}"
"${compose[@]}" up -d --no-deps --wait --wait-timeout 120 gateway
ready
# After a reboot no program is in memory, its file pages count against the container that reads them,
# and all start at once from a slow disk on the two processors of the smallest server.
if [[ ${CI:-} == true ]]; then
  "${compose[@]}" stop -t 30
  sync
  sudo sh -c 'echo 3 >/proc/sys/vm/drop_caches'
  disk=$(realpath -e "/sys/dev/block/$(findmnt -rno MAJ:MIN -T /var/lib/docker)")
  if [[ -e $disk/partition ]]; then disk=${disk%/*}; fi
  {
    printf 'x-slow: &slow {device_read_bps: [{path: /dev/%s, rate: 8mb}]}\nservices:\n' "${disk##*/}"
    "${compose[@]}" config --services | sed 's/.*/  &: {cpuset: "0,1"}/; s/^  gateway: {/&blkio_config: *slow, /'
  } > "$temporary/slow-start.yaml"
  "${compose[@]}" -f "$temporary/slow-start.yaml" up -d --wait --wait-timeout 180
  ready
  for container in $("${compose[@]}" ps -q); do
    group=/sys/fs/cgroup$(cut -d: -f3 "/proc/$(docker inspect --format '{{.State.Pid}}' "$container")/cgroup")
    if [[ $(sed -n 's/^max //p' "$group/memory.events") != 0 ]]; then
      echo "$(docker inspect --format '{{.Name}}' "$container") starts against its memory limit; raise mem_limit." >&2
      exit 1
    fi
  done
fi
fi
case $part in
  service)
    echo 'Production containers, TLS routing, exact gateway headers, body, rate and in-flight limits, static assets, Turkish catalogs, session and sign-in API, workspace app shell, database roles and access rules, a queued job taken by the worker, the broker URL refusal, a restored backup, graceful idle shutdown with a clean exit, requests held while api and web are replaced, Authenticated Origin Pulls with an accepted and a rejected authority, and a cold start from a slow disk passed.' ;;
  reset)
    echo 'Database roles, a queued job taken by the worker, and database reset and first migration passed.' ;;
  restore)
    echo 'Database roles, a queued job taken by the worker, the maintenance notice, its abort and database restore passed.' ;;
esac
