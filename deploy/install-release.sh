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
# A rebuild of a live revision has new digests and so its own directory; the live one is never written.
references=$(printf '%s\n' "$backend" "$web" "$gateway" "$postgres" "$rabbitmq" | sha256sum)
release="/opt/pyracast/releases/$revision-${references:0:12}"
# The Release job names its run and try; admit lets a later try act only on its run's maintenance.
# The commits this release contains: it never replaces one that is not among them.
admission=(--commits "$bundle/commits")
if [[ ${RELEASE_AUTOMATIC:-} == 1 ]]; then admission+=(--automatic "${release##*/}"); fi
if [[ -n ${PYRACAST_RELEASE_RUN:-} ]]; then
  admission+=(--run "$PYRACAST_RELEASE_RUN")
  if [[ ${PYRACAST_RELEASE_TRY:-} != 1 ]]; then
    [[ ${PYRACAST_RELEASE_TRY:-} =~ ^[1-9][0-9]*$ ]] || refuse 'Invalid release try; expected a positive whole number.'
    admission+=(--retry)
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
python3 "$bundle/deploy/release_record.py" /etc/pyracast/host.json admit "${admission[@]}" || exit $?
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
old=(docker compose --env-file /opt/pyracast/current/deploy/release.env -f /opt/pyracast/current/deploy/compose.yaml)
maintenance_started=0
resumable=0
switched=0
recorded=0
promoted=0
gated=0
postgres_plan=same

postgres_release() {
  local options=(--lock-fd 9)
  if [[ -n $previous ]]; then options+=(--previous "$previous"); fi
  python3 "$release/deploy/postgres_cutover.py" "$1" "$release" "$postgres" "${options[@]}"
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
  sync -f /var/lib/pyracast/release-blocked && sync -f /var/lib/pyracast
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
# Probes the release in $1 through its gateway; one with the loopback entrypoint is probed there,
# where the edge's client certificate is never required.
ready() {
  local response port=443 url=https://$site_address/health/ready/
  if grep -qs '^      TRAEFIK_ENTRYPOINTS_LOCAL_ADDRESS: :8444$' "$1/deploy/compose.yaml"; then
    port=8443
    url=https://$site_address:8443/health/ready/
  fi
  response=$(curl --fail --silent --show-error --noproxy '*' \
    --connect-timeout 5 --max-time 10 --retry 18 --retry-delay 5 --retry-max-time 180 \
    --retry-all-errors --resolve "$site_address:$port:127.0.0.1" "$url") || return $?
  [[ $response == ok ]]
}
# Sets the runtime role's password to the release's staged runtime secret, the version host.json
# names. Only while no API or web container runs: their next connections would use another one.
switch_runtime() {
  python3 "$release/deploy/bootstrap_database.py" switch-runtime "$release" "$secrets"
}
# Starts the previous release as pyracast.service starts it, with the secrets host.json names, so a
# restart or reboot reproduces what runs. Before migrate the database still fits that release.
resume_previous() {
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json serving \
    && python3 /opt/pyracast/current/deploy/runtime_secrets.py /etc/pyracast/host.json \
    && "${old[@]}" up -d --wait --wait-timeout 180 && ready /opt/pyracast/current \
    && rm -f /var/lib/pyracast/release-blocked && sync -f /var/lib/pyracast
}
# The printed recovery commands run the helper of the release in /opt/pyracast/current; one that
# counts the gateway as an application service (main before the notice) refuses restore beside it.
helper_keeps_notice() {
  python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from deploy.reset_database import APPLICATION_SERVICES; sys.exit("gateway" in APPLICATION_SERVICES)' /opt/pyracast/current 2>/dev/null
}
stop_application() {
  "${compose[@]}" stop -t 660 dispatcher || stopped=0
  "${compose[@]}" stop -t 660 worker notifications || stopped=0
  if (( notice == 1 )); then
    "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance gateway || noticed=0
    "${compose[@]}" stop -t 100 api web || stopped=0
  else
    "${compose[@]}" stop -t 100 gateway maintenance api web || stopped=0
  fi
}

prepare_retry() {
  # A reboot clears the previous release's Compose environment files.
  if [[ -n $previous && $previous != "$release" ]]; then
    python3 "$previous/deploy/runtime_secrets.py" /etc/pyracast/host.json
  fi
  begin_maintenance
  stopped=1
  noticed=1
  notice=1
  stop_application
  (( stopped == 1 && noticed == 1 ))
  postgres_release ensure-stopped
}
# The host's recovery starts the unit if this start fails after the marker is gone.
finish_maintenance() {
  python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 finish-maintenance
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json end \
    || echo 'WARNING: the pre-release archives and the session in /var/lib/pyracast/reset were not removed; see the line above.' >&2
}
finish_promoted_upgrade() {
  read_site_address
  compose=("${old[@]}")
  bash "$release/deploy/install-units.sh" verify "$release"
  python3 "$release/deploy/runtime_secrets.py" /etc/pyracast/host.json
  python3 "$release/deploy/runtime_secrets.py" /etc/pyracast/host.json --migration "$migration"
  prepare_retry
  "${compose[@]}" up -d --wait --wait-timeout 180 postgres
  postgres_release verify
  python3 "$release/deploy/bootstrap_database.py" converge "$release" "$secrets"
  switch_runtime
  switched=1
  "${compose[@]}" run --rm --no-deps migrate pyracast check_secrets
  rm -f "$secrets/migration.env"
  "${compose[@]}" up -d --wait --wait-timeout 180
  ready "$release"
  edge_answers
  sync -f /opt/pyracast
  bash "$release/deploy/install-units.sh" install "$release"
  promoted=1
  finish_maintenance
  echo "Release $revision is healthy."
}
helper_marker() {
  local text
  text=$(cat /var/lib/pyracast/release-blocked 2>/dev/null) || return 1
  [[ $text =~ ^[[:space:]]*[0-9a-f]{32}[[:space:]]*$ ]]
}
cleanup() {
  result=$?
  trap - EXIT
  # Only the lock wait asks the Release job to try the same release again, and only admit ends it as
  # overtaken: both come before this trap, so the same status of a later command is a failure.
  if (( result == 75 || result == 4 )); then result=1; fi
  if (( result != 0 )); then
    if (( promoted == 1 )); then
      # The marker stays: the host never acts under the helper's, and finishes under its own.
      if helper_marker; then
        echo "Release $revision is serving, but a step after promotion failed; the maintenance is an operator's, so finish it as 'A release that fails during maintenance' says ('current' moved)." >&2
      else
        echo "Release $revision is serving, but a step after promotion failed. The host finishes the units and the service at its next recovery run, 60 seconds after this release ends; pyracast_release_recovered in the operations log confirms it. See the line above." >&2
      fi
    elif (( maintenance_started == 1 )); then
      if (( recorded == 0 )); then
        python3 "$release/deploy/release_record.py" /etc/pyracast/host.json discard >&2 \
          || echo 'WARNING: pre-release files in /var/lib/pyracast/reset were not removed; see the line above.' >&2
      fi
      blocked=1
      stopped=1
      noticed=1
      notice=0
      resume=0
      if [[ -z $previous ]] || helper_keeps_notice; then notice=1; fi
      begin_maintenance || blocked=0
      stop_application
      if [[ -n $previous ]] && (( switched == 0 && stopped == 1 )) && switch_runtime; then switched=1; fi
      if (( resumable == 1 && recorded == 0 && stopped == 1 && switched == 1 )); then resume=1; fi
      if (( resume == 1 )) && [[ $postgres_plan == upgrade ]] && ! postgres_release move-aside; then
        resume=0
      fi
      if (( resume == 1 )) && resume_previous; then
        if [[ $postgres_plan == upgrade ]]; then
          echo "Release $revision failed before opening PostgreSQL 19 to writes; the previous release $previous serves again on PostgreSQL 18 and the marker is removed." >&2
        else
          echo "Release $revision failed before migrate; the previous release $previous serves again, started with the secrets /etc/pyracast/host.json names, and the marker is removed." >&2
        fi
      else
        if (( resume == 1 )); then
          echo "The previous release $previous did not serve again; it is stopped again." >&2
          stopped=1
          noticed=1
          begin_maintenance || blocked=0
          stop_application
        fi
        if (( stopped == 1 )); then
          echo 'Release failed during maintenance. Every stop command succeeded; the application is stopped.' >&2
        else
          echo "Release failed during maintenance. A stop command failed; the application may still run. Check with: ${compose[*]} ps" >&2
        fi
        if (( notice == 0 )); then
          echo 'The gateway is stopped too: the recovery helper of the release in /opt/pyracast/current refuses to run beside it, so the site is unreachable until recovery.' >&2
        elif (( noticed == 1 )); then
          echo 'The gateway shows the maintenance notice.' >&2
        else
          echo "The maintenance notice did not start. Check with: ${compose[*]} ps gateway maintenance" >&2
        fi
        if (( blocked == 0 )); then
          echo 'Writing /var/lib/pyracast/release-blocked failed; recreate it before recovery.' >&2
        fi
        if [[ -n $previous ]] && (( switched == 0 )); then
          echo "The runtime role's password was not set to the runtime secret that /etc/pyracast/host.json names and recovery starts the release with. Once no application container runs, set it with: python3 $release/deploy/runtime_secrets.py /etc/pyracast/host.json && ${compose[*]} up -d --no-recreate --wait --wait-timeout 180 postgres && python3 $release/deploy/bootstrap_database.py switch-runtime $release $secrets" >&2
        fi
        if [[ -z $previous ]]; then
          echo 'No release served before this one: fix the cause and run the release again.' >&2
        elif [[ $postgres_plan == upgrade || $postgres_plan == retry-upgrade || $postgres_plan == resume-19 ]]; then
          echo 'PostgreSQL upgrade interrupted. Retry a PostgreSQL 19 release; use the major-upgrade recovery procedure before starting an older release or restoring an archive.' >&2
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
trap cleanup EXIT

already_live="Release $revision with these images is already live; its units, service and readiness are checked."
if [[ $previous == "$release" ]]; then
  if (( blocked_before == 0 )); then
    read_site_address
    failed=
    if ! bash "$release/deploy/install-units.sh" install "$release"; then
      failed='the unit install'
    elif ! { systemctl reset-failed pyracast.service && systemctl start pyracast.service; }; then
      failed='the service start'
    elif ! ready "$release"; then
      failed='the readiness probe'
    fi
    if [[ -n $failed ]]; then
      echo "Release $revision with these images is already live, but $failed failed; see the line above." >&2
      exit 1
    fi
    echo "$already_live"
    exit 0
  fi
  postgres_plan=$(postgres_release plan)
  if [[ $postgres_plan != resume-19 ]]; then
    # The host's recovery, under this lock, finishes a promotion this release's session names.
    if python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json --lock-fd 9 \
      && [[ ! -e /var/lib/pyracast/release-blocked ]]; then
      echo "$already_live"
      exit 0
    fi
    refuse "Release $revision with these images is already live, but the site is still in maintenance and the host did not finish it; see 'A release that fails during maintenance' in the deployment guide."
  fi
  secrets="/run/pyracast/releases/${release##*/}"
  finish_promoted_upgrade
  exit 0
fi
secrets="/run/pyracast/releases/${release##*/}"
mkdir -p "$release"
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
compose=(docker compose --env-file "$release/deploy/release.env" -f "$release/deploy/compose.yaml")
"${compose[@]}" --profile release config --quiet
"${compose[@]}" --profile release pull --quiet
postgres_plan=$(postgres_release plan)
"${compose[@]}" run --rm --no-deps migrate pyracast check --deploy --fail-level WARNING
# The host firewall must keep containers away from the VM's metadata credentials.
"${compose[@]}" run --rm --no-deps api python -c 'import socket, sys; probe = socket.socket(); probe.settimeout(3); reached = probe.connect_ex(("169.254.169.254", 80)) == 0; sys.exit("Containers reach the metadata server; restore the host network guard.") if reached else socket.getaddrinfo("oauth2.googleapis.com", 443)'
systemctl enable pyracast.service
systemctl reset-failed pyracast.service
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
if [[ $postgres_plan == retry-upgrade || $postgres_plan == resume-19 ]]; then prepare_retry; fi
if [[ $postgres_plan == retry-upgrade ]]; then
  postgres_release move-aside
  "${old[@]}" up -d --wait --wait-timeout 180 postgres
  postgres_plan=upgrade
elif [[ $postgres_plan == resume-19 ]]; then
  "${compose[@]}" up -d --wait --wait-timeout 180 postgres
  postgres_release verify
  switch_runtime
  switched=1
fi
if [[ ! -L /opt/pyracast/current ]]; then
  begin_maintenance
  "${compose[@]}" up -d --no-recreate --wait --wait-timeout 180 postgres
elif (( blocked_before == 1 )) && [[ $postgres_plan == same ]]; then
  # A clean stop of pyracast.service stops PostgreSQL by hand; unless-stopped keeps it down after a reboot.
  "${compose[@]}" up -d --no-recreate --wait --wait-timeout 180 postgres
fi
if [[ $postgres_plan == upgrade ]]; then postgres_release source; else postgres_release verify; fi
python3 "$release/deploy/bootstrap_database.py" converge "$release" "$secrets"
wait_for_database
"${compose[@]}" run --rm --no-deps migrate pyracast migrate --plan
"${compose[@]}" run --rm --no-deps migrate pyracast check_secrets || {
  status=$?
  echo "Release $revision refused before maintenance: check_secrets exited $status with the release's staged secrets, whose keys cannot read every stored secret (the rows are named above). The serving release and its secrets are unchanged; correct the runtime secret version in /etc/pyracast/host.json before pyracast.service restarts." >&2
  exit "$status"
}
# Only the dump the held session names is a recovery point; the data disk keeps no other.
python3 "$release/deploy/release_record.py" /etc/pyracast/host.json discard

begin_maintenance
if [[ $postgres_plan == upgrade ]]; then postgres_release begin; fi
if [[ -L /opt/pyracast/current ]]; then
  if (( blocked_before == 0 )); then resumable=1; fi
  # Only the dispatcher publishes work, so the site keeps serving while it and the workers drain.
  "${old[@]}" stop -t 660 dispatcher
  "${old[@]}" stop -t 660 worker notifications
  # The previous gateway may depend on api and web; this one answers with the notice once they stop.
  "${compose[@]}" up -d --no-deps --wait --wait-timeout 180 maintenance gateway
  if (( resumable == 1 )); then
    edge_answers
    gated=1
  fi
  "${compose[@]}" stop -t 100 api web
fi
switch_runtime
switched=1
probe_database api
# Back up the running database before a new support image can modify its data directory.
rm -f "$release/prerelease-backup.json"
python3 "$release/deploy/backup.py" /etc/pyracast/host.json --release-dir "$release" --lock-fd 9 --kind prerelease
sync -f "$release"
if [[ $postgres_plan == upgrade ]]; then
  "${old[@]}" stop -t 120 postgres
  postgres_release stage
  "${compose[@]}" up -d --wait --wait-timeout 180 postgres
  postgres_release verify
  python3 "$release/deploy/bootstrap_database.py" converge "$release" "$secrets"
  switch_runtime
else
  "${compose[@]}" up -d postgres
fi
wait_for_database
postgres_release verify
# RabbitMQ does not guarantee downgrades: the host's recovery reads which images opened this data.
python3 "$release/deploy/release_recovery.py" /etc/pyracast/host.json opening-broker "$rabbitmq"
"${compose[@]}" up -d rabbitmq
# Once per maintenance, before the database changes, the reset helper's session names the object
# that holds what the previous release served, kept on the data disk and counted by a throwaway
# restore. A major upgrade instead keeps its old cluster and an independent off-host archive.
record_recovery() {
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json record "$release/prerelease-backup.json" "${release##*/}"
  recorded=1
}
if [[ -n $previous && $postgres_plan != upgrade ]]; then record_recovery; fi
"${compose[@]}" run --rm --no-deps migrate
"${compose[@]}" run --rm --no-deps migrate pyracast migrate --check
# Migrate creates the ledger table with the runtime role's default privileges; converge again.
python3 "$release/deploy/bootstrap_database.py" converge "$release" "$secrets"
rm -f "$secrets/migration.env"

if [[ $postgres_plan == upgrade ]]; then postgres_release accept; fi
# From here an application may send, so a restore of the recorded dump must hold until lifted.
if (( recorded == 1 )); then
  python3 "$release/deploy/release_record.py" /etc/pyracast/host.json serving
fi
"${compose[@]}" up -d --wait --wait-timeout 180
ready "$release"
if (( gated == 0 )); then edge_answers; fi
# A mail failure must not undo a healthy release; the warning reaches the release log.
if ! "${compose[@]}" exec -T api pyracast check_mail; then
  echo "WARNING: the mail probe failed; run pyracast check_mail and fix mail before customers need it." >&2
fi
ln -sfn "$release" /opt/pyracast/current.next
mv -Tf /opt/pyracast/current.next /opt/pyracast/current
sync -f /opt/pyracast
promoted=1
# The marker keeps the old units from starting until the new ones match the promoted scripts.
bash "$release/deploy/install-units.sh" install "$release"
finish_maintenance
if python3 "$release/deploy/release_state.py" record "$release" ${previous:+"$previous"}; then
  python3 "$release/deploy/release_state.py" prune || echo "WARNING: some old releases or images were not removed; see the lines above." >&2
else
  echo 'WARNING: /var/lib/pyracast/release-state.json was not written; old releases were not pruned.' >&2
fi
echo "Release $revision is healthy."
