#!/usr/bin/env bash
set -euo pipefail
umask 077

refuse() {
  echo "$1" >&2
  exit 2
}
[[ $# == 8 && $EUID == 0 ]] || refuse 'Usage (root): install-release.sh SHA BACKEND_IMAGE WEB_IMAGE GATEWAY_IMAGE POSTGRES_IMAGE RABBITMQ_IMAGE BUNDLE MIGRATION_JSON'
revision=$1
backend=$2
web=$3
gateway=$4
postgres=$5
rabbitmq=$6
bundle=$(realpath "$7")
migration=$(realpath "$8")
[[ $revision =~ ^[0-9a-f]{40}$ ]] || refuse 'Invalid revision; expected a full lowercase commit SHA.'
repository='[a-z0-9-]+-docker\.pkg\.dev/[a-z0-9-]+/[a-z0-9_-]+'
for image in backend web gateway postgres rabbitmq; do
  [[ ${!image} =~ ^${repository}/${image}@sha256:[0-9a-f]{64}$ ]] \
    || refuse "Invalid $image image reference; expected an Artifact Registry digest."
done
[[ -f "$bundle/deploy/compose.yaml" && -f "$migration" ]] || refuse 'Missing release bundle or migration secret.'
# The Release job names its run and try; admit lets a later try act only on its run's maintenance.
run=()
if [[ -n ${PYRACAST_RELEASE_RUN:-} ]]; then
  run=(--run "$PYRACAST_RELEASE_RUN")
  if [[ ${PYRACAST_RELEASE_TRY:-} != 1 ]]; then
    [[ ${PYRACAST_RELEASE_TRY:-} =~ ^[1-9][0-9]*$ ]] || refuse 'Invalid release try; expected a positive whole number.'
    run+=(--retry)
  fi
fi
# A lock still held after 300 s ends the installer with 75, which the Release job tries once more.
take_lock() {
  flock --timeout 300 --conflict-exit-code 75 "$1" && return 0
  local status=$?
  if (( status == 75 )); then
    echo "Timed out waiting for $2; the site was not touched." >&2
    exit 75
  fi
  echo "The $3 could not be taken; the site was not touched." >&2
  exit 1
}
exec 9>>/var/lib/pyracast/release.lock
# systemd stop takes the same lock; releases must drain containers directly.
take_lock 9 'another release, backup or watchdog operation' 'release lock'
# CI builds a support image again when no release left it the serving one. An automatic release keeps the
# serving image while its build folder is unchanged, so its container can run on; a dispatch takes its own.
keep_serving_image() {
  local service=$1 serving=/opt/pyracast/current/deploy image
  diff -r "$bundle/deploy/$service" "$serving/$service" >/dev/null 2>&1 || return 0
  image=$(sed -n "s/^${service^^}_IMAGE=//p" "$serving/release.env") || return 0
  if [[ ${image%@*} == "${!service%@*}" && ${image#*@} =~ ^sha256:[0-9a-f]{64}$ ]]; then
    printf -v "$service" %s "$image"
  fi
}
if [[ ${RELEASE_AUTOMATIC:-} == 1 ]]; then
  for service in postgres rabbitmq gateway; do keep_serving_image "$service"; done
fi
# The name holds the images that run: a rebuild of a live revision has other digests and so its own
# directory; the live one is never written.
references=$(printf '%s\n' "$backend" "$web" "$gateway" "$postgres" "$rabbitmq" | sha256sum)
release="/opt/pyracast/releases/$revision-${references:0:12}"
# The commits this release contains: it never replaces one that is not among them.
admission=(--commits "$bundle/commits")
if [[ ${RELEASE_AUTOMATIC:-} == 1 ]]; then admission+=(--automatic "${release##*/}"); fi
python3 "$bundle/deploy/release_record.py" /etc/pyracast/host.json admit "${admission[@]}" "${run[@]}" || exit $?
# Each one-off of deploy/one-off.sh holds this lock shared while it runs: holding it to the end keeps
# a one-off's open transaction away from the drain and the migration.
exec 8>>/var/lib/pyracast/one-off.lock
take_lock 8 'a one-off container to end' 'one-off lock'
# Any api one-off still running started outside this lock (its client died, or a bare compose run);
# a rehearsal probe's database is a throwaway.
one_offs=$(docker ps --filter label=com.docker.compose.project=pyracast --filter label=com.docker.compose.service=api \
  --filter label=com.docker.compose.oneoff=True --format '{{.Names}} {{.Label "pyracast.rehearsal"}}' \
  | awk '$2 != "true" { print $1 }')
[[ -z $one_offs ]] || refuse "An api one-off container still runs: ${one_offs//$'\n'/, }. Let it end or stop it, then release again; the site was not touched."
# A marker that already exists belongs to a reset or an earlier failed release: never resume then.
blocked_before=0
if [[ -e /var/lib/pyracast/release-blocked ]]; then blocked_before=1; fi
mkdir -p /run/pyracast
chmod 700 /run/pyracast
session=$(mktemp -d /run/pyracast/release.XXXXXX)
previous=
if [[ -L /opt/pyracast/current ]]; then previous=$(readlink -f /opt/pyracast/current); fi
compose=(docker compose --env-file "$release/deploy/release.env" -f "$release/deploy/compose.yaml")
old=(docker compose --env-file /opt/pyracast/current/deploy/release.env -f /opt/pyracast/current/deploy/compose.yaml)
maintenance_started=0
resumable=0
switched=0
recorded=0
promoted=0
gated=0
notice_dir=/var/lib/pyracast/gateway-maintenance

# A new PostgreSQL major starts on its own empty data directory, so the site would serve without its data.
require_running_postgres_major() {
  local running shipped
  running=$("${compose[@]}" exec -T postgres postgres --version)
  shipped=$(docker run --rm --network none --entrypoint postgres "$postgres" --version)
  running=${running##* }
  shipped=${shipped##* }
  [[ ${running%%.*} == "${shipped%%.*}" ]] \
    || refuse "This release brings PostgreSQL $shipped, but the database runs on $running; its data must be carried over first. The database was not touched."
}
# The attempt that creates the marker records when the block began; a later attempt keeps that
# record, or the reset helper's identity, untouched, so the watchdog measures the whole block.
begin_maintenance() {
  maintenance_started=1
  if [[ ! -e /var/lib/pyracast/release-blocked ]]; then
    printf '{"revision": "%s", "started_at": "%s"}\n' "$revision" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
      >/var/lib/pyracast/release-blocked.next || return 1
    mv -T /var/lib/pyracast/release-blocked.next /var/lib/pyracast/release-blocked || return 1
  fi
  # A start of the unit that met no marker ends first, within its 300 s; every later one meets the marker.
  sync -f /var/lib/pyracast/release-blocked && sync -f /var/lib/pyracast \
    && flock --timeout 330 /var/lib/pyracast/start.lock true
}
read_site_address() {
  site_address=$(sed -n 's/^SITE_ADDRESS=//p' "$release/deploy/release.env")
}
# With origin pulls required, only a request through the edge shows that the edge's certificate
# is accepted: the site must answer it before this release can become current. In an upgrade the
# previous release still answers through the new gateway, so the edge is tried before migrate.
edge_answers() {
  if grep -qsx 'ORIGIN_PULL=required' "$release/deploy/release.env"; then
    python3 "$release/deploy/edge_gate.py" "$site_address" "${release##*/}"
  fi
}
# Probes the gateway's loopback entrypoint, which never requires the edge's client certificate.
ready() {
  local response
  response=$(curl --fail --silent --show-error --noproxy '*' \
    --connect-timeout 5 --max-time 10 --retry 18 --retry-delay 5 --retry-max-time 180 \
    --retry-all-errors --resolve "$site_address:8443:127.0.0.1" \
    "https://$site_address:8443/health/ready/") || return $?
  [[ $response == ok ]]
}
# Sets the runtime role's password to the release's staged runtime secret, the version host.json
# names. All users of that role must have stopped before their next connections need it.
switch_runtime() {
  python3 "$release/deploy/bootstrap_database.py" switch-runtime "$release" "$secrets"
}
# Starts the previous release as pyracast.service starts it, with the secrets host.json names, so a
# restart or reboot reproduces what runs. Before migrate the database still fits that release.
resume_previous() {
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json serving \
    && python3 /opt/pyracast/current/deploy/runtime_secrets.py /etc/pyracast/host.json \
    && rm -f "$notice_dir/notice.yml" \
    && "${old[@]}" up -d --wait --wait-timeout 180 && ready \
    && rm -f /var/lib/pyracast/release-blocked && sync -f /var/lib/pyracast
}
stop_application() {
  "${compose[@]}" stop -t 660 dispatcher || stopped=0
  "${compose[@]}" stop -t 660 worker background links notifications || stopped=0
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance gateway || noticed=0
  if [[ ! -f $notice_dir/notice.yml ]]; then
    "${compose[@]}" stop -t 30 web || stopped=0
  fi
  "${compose[@]}" stop -t 100 api || stopped=0
}

# The host's recovery starts the unit if this start fails after the marker is gone.
finish_maintenance() {
  python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 finish-maintenance
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json end \
    || echo 'WARNING: the pre-release archives and the session in /var/lib/pyracast/reset were not removed; see the line above.' >&2
}
helper_marker() {
  local text
  text=$(cat /var/lib/pyracast/release-blocked 2>/dev/null) || return 1
  [[ $text =~ ^[[:space:]]*[0-9a-f]{32}[[:space:]]*$ ]]
}
cleanup() {
  result=$?
  trap - EXIT
  # Lock waits and admission precede this trap. Later commands cannot request retry or supersession.
  if (( result == 75 || result == 4 )); then result=1; fi
  if (( result != 0 )); then
    if (( promoted == 0 && recorded == 0 && maintenance_started == 1 )); then
      discard_dumps >&2 \
        || echo 'WARNING: pre-release files in /var/lib/pyracast/reset were not removed; see the line above.' >&2
    fi
    if (( promoted == 1 )); then
      # The marker stays: the host never acts under the helper's, and finishes under its own.
      if helper_marker; then
        echo "Release $revision is serving, but a step after promotion failed; the maintenance is an operator's, so finish it as 'A release that fails during maintenance' says ('current' moved)." >&2
      else
        echo "Release $revision is serving, but a step after promotion failed. The host finishes the units and the service at its next recovery run, 60 seconds after this release ends; pyracast_release_recovered in the operations log confirms it. See the line above." >&2
      fi
    elif (( maintenance_started == 1 )); then
      blocked=1
      stopped=1
      noticed=1
      resume=0
      begin_maintenance || blocked=0
      stop_application
      if [[ -n $previous ]] && (( switched == 0 && stopped == 1 )) && switch_runtime; then switched=1; fi
      if (( resumable == 1 && recorded == 0 && stopped == 1 && switched == 1 )); then resume=1; fi
      if (( resume == 1 )) && resume_previous; then
        echo "Release $revision failed before migrate; the previous release $previous serves again, started with the secrets /etc/pyracast/host.json names, and the marker is removed." >&2
      else
        if (( resume == 1 )); then
          echo "The previous release $previous did not serve again; it is stopped again." >&2
          stopped=1
          noticed=1
          begin_maintenance || blocked=0
          stop_application
        fi
        if (( stopped == 1 )); then
          echo 'Release failed during maintenance. All database writers stopped. Stop any remaining web container before using the recovery helper.' >&2
        else
          echo "Release failed during maintenance. A stop command failed; the application may still run. Check with: ${compose[*]} ps" >&2
        fi
        if (( noticed == 0 )); then
          echo "The maintenance notice did not start. Check with: ${compose[*]} ps gateway maintenance" >&2
        elif (( stopped == 1 )); then
          echo 'The gateway shows the maintenance notice for the application.' >&2
        else
          echo 'The maintenance notice runs; the gateway shows it once api and web stop.' >&2
        fi
        if (( blocked == 0 )); then
          echo 'Writing /var/lib/pyracast/release-blocked failed; recreate it before recovery.' >&2
        fi
        if [[ -n $previous ]] && (( switched == 0 )); then
          echo "The runtime role's password was not set to the runtime secret that /etc/pyracast/host.json names and recovery starts the release with. Once no application container runs, set it with: python3 $release/deploy/runtime_secrets.py /etc/pyracast/host.json && ${compose[*]} up -d --no-recreate --wait --wait-timeout 180 postgres && python3 $release/deploy/bootstrap_database.py switch-runtime $release $secrets" >&2
        fi
        if [[ -z $previous ]]; then
          echo 'No release served before this one: fix the cause and run the release again.' >&2
        elif ! python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json advice >&2; then
          echo 'The recovery of this maintenance could not be read; see the line above.' >&2
        fi
        echo 'See "A release that fails during maintenance" in the deployment guide.' >&2
      fi
    fi
  fi
  rm -f -- "$migration" "${secrets:-$session}/migration.env"
  rm -rf -- "$session"
  exit "$result"
}
probe_database() {
  "${compose[@]}" run --rm --no-deps "$1" python -c \
    'import django; django.setup(); from django.db import connection; connection.ensure_connection()'
}
wait_for_database() {
  for attempt in {1..12}; do
    if probe_database migrate; then return 0; fi
    if (( attempt == 12 )); then return 1; fi
    sleep 5
  done
}
# What only a container of this release can answer, asked in one: the host firewall keeps containers
# from the VM's metadata credentials, and check_release passes the settings, the migration plan and the
# stored secrets (exit 3: a migration is due) and warns when mail does not open.
preflight() {
  "${compose[@]}" run --rm --no-deps migrate python -c 'import socket, sys; probe = socket.socket(); probe.settimeout(3); reached = probe.connect_ex(("169.254.169.254", 80)) == 0; sys.exit("Containers reach the metadata server; restore the host network guard.") if reached else socket.getaddrinfo("oauth2.googleapis.com", 443); from pyracast.cli import main; sys.argv = ["pyracast", "check_release"]; main()'
}
# The first thing, of those known before its images are here, that keeps this release from being a light
# one; empty when nothing does. Compose labels a container with the hash of its rendered service. The
# hash covers secrets: never print it.
full_release_reason() {
  local service container running expected
  if [[ -z $previous ]]; then echo 'no release serves yet'; return; fi
  if (( blocked_before == 1 )); then echo 'a maintenance was already open'; return; fi
  for service in postgres rabbitmq gateway; do
    container=$("${compose[@]}" ps --quiet "$service") || container=
    running=$(docker inspect --format '{{.State.Health.Status}} {{index .Config.Labels "com.docker.compose.config-hash"}}' "$container") || running=
    expected=$("${compose[@]}" config --hash "$service") || expected=
    if [[ $running != 'healthy '?* ]]; then echo "$service is not running and healthy"; return; fi
    if [[ $running != "healthy ${expected#* }" ]]; then echo "the $service container changes"; return; fi
  done
  if ! bash "$release/deploy/install-units.sh" unchanged "$release" >&2; then echo 'a systemd unit changes'; fi
}
converge_roles() {
  python3 "$release/deploy/bootstrap_database.py" converge "$release" "$secrets"
}
# Leave the held recovery point and any pending uploads on the data disk.
discard_dumps() {
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json discard
}
dump_database() {
  rm -f "$release/prerelease-backup.json"
  python3 "$release/deploy/backup.py" /etc/pyracast/host.json --release-dir "$release" --lock-fd 9 --kind prerelease "$@"
  sync -f "$release"
}
# Once per maintenance, before the database changes, the reset helper's session names the object
# that holds what the previous release served, kept on the data disk and counted by a throwaway
# restore.
record_recovery() {
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json record "$release/prerelease-backup.json" "${release##*/}"
  recorded=1
}
promote() {
  ln -sfn "$release" /opt/pyracast/current.next
  mv -Tf /opt/pyracast/current.next /opt/pyracast/current
  sync -f /opt/pyracast
  promoted=1
}
# Schema, database, broker and gateway stay as they run, so the previous release can serve again
# until this one is current, and the site closes only while api and web are replaced.
release_lightly() {
  rm -f "$secrets/migration.env"
  resumable=1
  begin_maintenance
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance
  # Forecasts and meter readings go on while the long jobs end, and mail until both are through.
  "${compose[@]}" stop -t 660 background links
  "${compose[@]}" stop -t 660 worker
  "${compose[@]}" stop -t 660 dispatcher notifications
  "${compose[@]}" run --rm --no-deps dispatcher pyracast publish_market_rules
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 api web
  ready
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 worker notifications
  promote
  # Only the dispatcher publishes work: it starts last, so a previous release that returns meets none of this one's.
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 dispatcher background links
}
# Wait for the gateway to load the route before stopping api. An atomic rename keeps
# the watcher from reading a partial rule. Only the container stops protect the database.
show_maintenance() {
  local status
  install -m 0644 "$release/deploy/notice.yml" "$notice_dir/notice.next"
  mv -T "$notice_dir/notice.next" "$notice_dir/notice.yml"
  for _ in {1..10}; do
    status=$(curl --silent --show-error --noproxy '*' --max-time 2 --output /dev/null \
      --write-out '%{http_code}' --resolve "$site_address:8443:127.0.0.1" \
      "https://$site_address:8443/app/") || status=
    if [[ $status == 503 ]]; then return 0; fi
    sleep 0.5
  done
  echo 'The gateway did not show the maintenance notice.' >&2
  return 1
}
same_database_images() {
  local service container image
  for service in postgres rabbitmq; do
    grep -Fxq "${service^^}_IMAGE=${!service}" "$previous/deploy/release.env" || return 1
    container=$("${old[@]}" ps --quiet "$service") || return 1
    image=$(docker inspect --format '{{.Config.Image}}' "$container") || return 1
    [[ $image == "${!service}" ]] || return 1
  done
}
release_in_full() {
  local strategy
  local -a copy=()
  # The serving helper runs until promotion. Neither support service may need a downgrade.
  if (( blocked_before == 0 )) && [[ -n $previous && -f $previous/deploy/frozen.py ]] \
    && [[ ! -e /var/lib/pyracast/frozen-backup.json ]] && same_database_images; then
    sync -f "$release"
    copy=(--allow-copy)
  fi
  strategy=$(python3 "$release/deploy/backup.py" /etc/pyracast/host.json --release-dir "$release" "${copy[@]}" --check-room)
  begin_maintenance
  if [[ -L /opt/pyracast/current ]]; then
    if (( blocked_before == 0 )); then resumable=1; fi
    # Only the dispatcher publishes work, so the site keeps serving while it and the workers drain.
    "${old[@]}" stop -t 660 dispatcher
    "${compose[@]}" stop -t 660 worker background links notifications
    "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance gateway
    if (( resumable == 1 )); then
      edge_answers
      gated=1
    fi
    show_maintenance
    "${compose[@]}" stop -t 100 api
  fi
  switch_runtime
  switched=1
  probe_database api
  if [[ $strategy == frozen ]]; then
    resumable=0
    python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 freeze "${release##*/}"
  else
    dump_database
  fi
  "${compose[@]}" up -d postgres
  wait_for_database
  # RabbitMQ does not guarantee downgrades: the host's recovery reads which images opened this data.
  python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json opening-broker "$rabbitmq"
  "${compose[@]}" up -d rabbitmq
  if [[ -n $previous && $strategy != frozen ]]; then record_recovery; fi
  "${compose[@]}" run --rm --no-deps migrate
  "${compose[@]}" run --rm --no-deps migrate pyracast migrate --check
  # Migrate creates the ledger table with the runtime role's default privileges; converge again.
  converge_roles
  rm -f "$secrets/migration.env"

  "${compose[@]}" run --rm --no-deps dispatcher pyracast publish_market_rules
  if [[ $strategy == frozen ]]; then
    # Keep both the maintenance route and a database write fence until current is durable.
    "${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -c \
      'ALTER ROLE pyracast_app IN DATABASE pyracast SET default_transaction_read_only = on'
  elif (( recorded == 1 )); then
    python3 "$release/deploy/release_record.py" /etc/pyracast/host.json serving
  fi
  # Reopen as soon as the HTTP services are healthy, while the workers start.
  if [[ -n $previous ]]; then
    "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 api web
  fi
  if [[ $strategy == frozen ]]; then
    "${compose[@]}" exec -T api python -c \
      'import sys, urllib.request; sys.exit(urllib.request.urlopen("http://127.0.0.1:8000/health/ready/", timeout=8).read() != b"ok")'
    promote
    python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 enable-writes
  fi
  rm -f "$notice_dir/notice.yml"
  # Until this release is current, the host recovers with the previous one, which may not know
  # `background` or `links` and would leave them running.
  "${compose[@]}" up -d --wait --wait-timeout 180 --scale background=0 --scale links=0
  ready
  if (( gated == 0 )); then edge_answers; fi
  if (( promoted == 0 )); then promote; fi
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 background links
}
trap cleanup EXIT

install -d -o root -g root -m 0755 /var/lib/pyracast/content "$notice_dir"
# Docker needs the file mount point inside the read-only directory watched by Traefik.
touch "$notice_dir/routes.yml"
if (( blocked_before == 0 )); then rm -f "$notice_dir/notice.yml"; fi

already_live="Release $revision with these images is already live; its units, service and readiness are checked."
if [[ $previous == "$release" ]]; then
  if (( blocked_before == 0 )); then
    read_site_address
    failed=
    if ! bash "$release/deploy/install-units.sh" install "$release"; then
      failed='the unit install'
    elif ! { systemctl reset-failed pyracast.service && systemctl start pyracast.service; }; then
      failed='the service start'
    elif ! "${compose[@]}" up -d --wait --wait-timeout 180; then
      failed='the wait for healthy containers'
    elif ! ready; then
      failed='the readiness probe'
    fi
    if [[ -n $failed ]]; then
      echo "Release $revision with these images is already live, but $failed failed; see the line above." >&2
      exit 1
    fi
    echo "$already_live"
    exit 0
  fi
  # The host's recovery, under this lock, finishes a promotion this release's session names.
  if python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 \
    && [[ ! -e /var/lib/pyracast/release-blocked ]]; then
    echo "$already_live"
    exit 0
  fi
  refuse "Release $revision with these images is already live, but the site is still in maintenance and the host did not finish it; see 'A release that fails during maintenance' in the deployment guide."
fi
secrets="/run/pyracast/releases/${release##*/}"
mkdir -p "$release"
install -d -o 65532 -g 65532 -m 0755 /var/lib/pyracast/market-rules
cp -a "$bundle/deploy" "$release/"
chown -R root:root "$release"
chmod -R go-w "$release"
python3 "$release/deploy/release_environment.py" /etc/pyracast/host.json "$release/deploy/release.env" "$secrets" "$backend" "$web" "$gateway" "$postgres" "$rabbitmq"
read_site_address
bash "$release/deploy/install-units.sh" verify "$release"
python3 "$release/deploy/runtime_secrets.py" /etc/pyracast/host.json
python3 "$release/deploy/runtime_secrets.py" /etc/pyracast/host.json --migration "$migration"

registry=${backend%%/*}
token=$(curl --fail --silent --show-error --header 'Metadata-Flavor: Google' \
  http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
export DOCKER_CONFIG
DOCKER_CONFIG="$session/docker"
mkdir "$DOCKER_CONFIG"
printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "https://$registry"
unset token
"${compose[@]}" --profile release config --quiet
reason=$(full_release_reason)
"${compose[@]}" --profile release pull --quiet
systemctl enable pyracast.service
systemctl reset-failed pyracast.service
if [[ ! -L /opt/pyracast/current ]]; then
  begin_maintenance
  "${compose[@]}" up -d --no-recreate --wait --wait-timeout 180 postgres
elif (( blocked_before == 1 )); then
  # A clean stop of pyracast.service stops PostgreSQL by hand; unless-stopped keeps it down after a reboot.
  "${compose[@]}" up -d --no-recreate --wait --wait-timeout 180 postgres
fi
if [[ -n $reason ]]; then require_running_postgres_major; fi
# Before a dump: a statement waiting for the dump's locks would hold up the serving site.
converge_roles
if [[ -n $reason ]]; then wait_for_database; fi
migration_due=0
preflight || {
  status=$?
  if (( status != 3 )); then
    echo "Release $revision refused before maintenance: the preflight exited $status; see the lines above. The serving release and its secrets are unchanged. If stored secrets are unreadable, correct the runtime secret version in /etc/pyracast/host.json before pyracast.service restarts." >&2
    exit "$status"
  fi
  migration_due=1
}
if [[ -z $reason ]] \
  && ! python3 "$release/deploy/bootstrap_database.py" runtime-current "$release" "$secrets"; then
  reason='the staged runtime secret does not open the database'
fi
if [[ -z $reason && $migration_due == 1 ]]; then reason='a migration is due'; fi
if [[ -z $reason ]]; then
  # A light release changes no schema: a verified backup of this schema, under an hour old, will do.
  discard_dumps
  dump_database --unless-verified-within 3600
  # A support container may have stopped meanwhile, and a light release would not start it.
  reason=$(full_release_reason)
fi

if [[ -z $reason ]]; then
  echo 'Light release: only the application containers are replaced.'
  release_lightly
else
  echo "Full release: $reason."
  # A light release that turned full may have dumped; this one dumps once nothing writes any more.
  discard_dumps
  release_in_full
fi
# The marker keeps the old units from starting until the new ones match the promoted scripts.
bash "$release/deploy/install-units.sh" install "$release"
finish_maintenance
if python3 "$release/deploy/release_state.py" record "$release" ${previous:+"$previous"}; then
  python3 "$release/deploy/release_state.py" prune || echo "WARNING: some old releases or images were not removed; see the lines above." >&2
else
  echo 'WARNING: /var/lib/pyracast/release-state.json was not written; old releases were not pruned.' >&2
fi
echo "Release $revision is healthy."
