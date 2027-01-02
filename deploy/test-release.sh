#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f /.dockerenv || $EUID != 0 || $$ != 1 || ! -f /source/install-release.sh ]]; then
  echo 'Run as PID 1 in an isolated Docker container with deploy mounted read-only at /source.' >&2
  exit 2
fi
trap 'cat /result /calls >&2; if [[ -e /recovery-run ]]; then cat /recovery-run >&2; fi' ERR
mkdir -p /mock-bin /fixture/deploy /etc/pyracast /etc/systemd/system /var/lib/pyracast /opt/pyracast/releases /units
cat >/host.json <<'JSON'
{"project_id":"pyracast-example","runtime_secret_id":"projects/pyracast-example/secrets/pyracast-runtime","runtime_secret_version":"projects/pyracast-example/secrets/pyracast-runtime/versions/1","database_secret_version":"projects/pyracast-example/secrets/pyracast-database/versions/1","backup_bucket":"pyracast-backups","domain":"example.com","acme_email":"ops@example.com"}
JSON
# A modelled Compose file names the variables the real one requires; the docker mock refuses a call
# whose environment file lacks one.
mapfile -t required < <(grep -o '[$][{][A-Z_]*:[?]' /source/compose.yaml | sed 's/[^A-Z_]//g' | sort -u)
[[ " ${required[*]} " == *' RABBITMQ_IMAGE '* ]]
printf 'name: fixture\n' >/fixture/deploy/compose.yaml
printf '# requires %s\n' "${required[@]}" >>/fixture/deploy/compose.yaml
touch /fixture/deploy/bootstrap_database.py
# The host's recovery runs the release's runtime secrets helper with its own interpreter.
printf 'import os\nimport sys\nos.execvp("python3", ["python3", *sys.argv])\n' \
  >/fixture/deploy/runtime_secrets.py
# The installer records and reads the maintenance session with the release's own helpers; the
# python3 mock still answers every backup.py call.
cp /source/__init__.py /source/backup.py /source/offsite.py /source/host.py /source/operations_log.py \
  /source/reset_database.py /source/install-units.sh /source/release_record.py \
  /source/release_state.py /source/release_environment.py /source/host_contract.py \
  /source/edge_gate.py /source/needrestart-pyracast.conf \
  /source/release_recovery.py /source/frozen.py /source/one-off.sh /source/notice.yml /source/routes.yml /source/origin-pull-off.pem \
  /fixture/deploy/
cp -R /source/systemd /source/gateway /source/postgres /source/rabbitmq /fixture/deploy/
export LIGHT='Light release: only the application containers are replaced.'
# The installer's look for running api one-offs, as the docker mock receives it.
export ONE_OFF_SCAN='ps --filter label=com.docker.compose.project=pyracast --filter label=com.docker.compose.service=api --filter label=com.docker.compose.oneoff=True --format {{.Names}} {{.Label "pyracast.rehearsal"}}'
units=(pyracast-backup.service pyracast-backup.timer pyracast-content.service pyracast-content.timer pyracast-frozen.service pyracast-frozen.timer pyracast-rehearsal.service pyracast-rehearsal.timer pyracast-release-recovery.service pyracast-release-recovery.timer pyracast-watchdog.service pyracast-watchdog.timer)
# State model: host.json names the runtime secret "new-runtime"; the serving release staged the
# earlier "old-runtime". /role holds the secret the runtime role's password was last set to, and
# /app-running exists while the API runs.
cat >/mock-bin/python3 <<'SH'
#!/bin/bash
if [[ ${1:-} == */runtime_secrets.py ]]; then
  printf 'python3 %s\n' "$*" >>/calls
  staged=/run/pyracast/releases/$(basename "$(realpath -m "$(dirname "$1")/..")")
  mkdir -p "$staged"
  if [[ " $* " == *' --migration '* ]]; then
    printf 'PGUSER=new-owner\nPGPASSWORD=new-password\n' >"$staged/migration.env"
  else
    printf 'PGUSER=new-runtime\n' >"$staged/runtime.env"
    printf 'RABBITMQ_DEFAULT_PASS=new-password\n' >"$staged/broker.env"
    if [[ $MODE == secrets ]]; then exit 52; fi
    printf 'POSTGRES_PASSWORD=new-password\n' >"$staged/database.env"
  fi
elif [[ ${1:-} == */bootstrap_database.py || ${1:-} == */backup.py ]]; then
  printf 'python3 %s\n' "$*" >>/calls
  # A clean shutdown stopped PostgreSQL; nothing that needs the database answers until it starts.
  if [[ -e /postgres-stopped && (${1:-} == */backup.py || ${2:-} == converge) ]]; then exit 1; fi
  if [[ ${2:-} == switch-runtime ]]; then
    if [[ $MODE == switch ]]; then exit 59; fi
    if [[ -e /app-running ]]; then touch /switched-while-running; fi
    cp "$4/runtime.env" /role
  fi
  if [[ ${2:-} == runtime-current ]]; then
    cmp -s /role "$4/runtime.env" || exit 1
  fi
  if [[ ${1:-} == */backup.py ]]; then
    if [[ ${!#} == --check-room ]]; then
      if [[ $MODE == low-disk ]]; then exit 53; fi
      if [[ " $* " == *' --allow-copy '* && $MODE != frozen-room ]]; then
        mkdir -p /var/lib/pyracast/reset
        echo frozen
      fi
      exit 0
    fi
    # A dump with the site open is a light release's, taken before it is announced; any other one
    # dumps a database nobody writes to.
    dump=fixture-prerelease-$RUN
    if [[ ! -e /var/lib/pyracast/release-blocked ]]; then
      if grep -Eq '^(Light|Full) release: ' /result; then exit 90; fi
      # The real decision: with a recent verified backup the real program dumps nothing.
      if [[ " $* " == *' --unless-verified-within '* ]] && /usr/local/bin/python3 -c \
        'import sys; from pathlib import Path; sys.path.insert(0, "/fixture"); from deploy import backup; sys.exit(backup.recent_backup_age(Path(sys.argv[1]), int(sys.argv[2])) is None)' \
        "$(sed -n 's/.* --release-dir \([^ ]*\) .*/\1/p' <<<"$*")" "${!#}"; then
        echo 'no dump: a recent backup stands' >>/calls
        exit 0
      fi
      dump=fixture-prerelease-$RUN-open
      case $MODE in
        light-backup) exit 45 ;;
        light-killed-dump) if [[ $RUN == 1 ]]; then kill -KILL "$(cat /installer-pid)"; exit 0; fi ;;
      esac
    fi
    test ! -e /support-changed || exit 91
    touch /backup-entered
    case "$MODE" in backup|first-backup|resume-failed|maintenance-backup) exit 45 ;; esac
    if [[ ($MODE == retry-backup || $MODE == recovered) && $RUN == 2 ]]; then exit 45; fi
    if [[ $MODE == killed-backup || $MODE == killed-recovery-cleanup ]]; then kill -KILL "$PPID"; exit 0; fi
    if [[ $MODE == second-try-after-prepare && $RUN == 1 ]]; then kill -KILL "$PPID"; exit 0; fi
    touch /backup-complete
    release_dir=$(sed -n 's/.* --release-dir \([^ ]*\) .*/\1/p' <<<"$*")
    object=postgres/$dump.dump
    if [[ $MODE == *record-invalid || $MODE == resume-after-broker-failed ]]; then
      object='postgres/x.dump; touch /record-injected'
    else
      mkdir -p /var/lib/pyracast/reset
      printf 'archive of run %s\n' "$RUN" >"/var/lib/pyracast/reset/$dump.dump"
      cp /database.rows "/database.rows.$dump.dump"
    fi
    printf '{"object": "%s", "counts": {"django_migrations": 40, "plants_plant": 3}}\n' "$object" \
      >"$release_dir/prerelease-backup.json"
  fi
elif [[ $MODE == frozen-* && ${1:-} == */release_recovery.py && ${3:-} == prove-frozen ]]; then
  exec /usr/local/bin/python3 - "$@" <<'PYTHON'
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1]))
from deploy import backup, operations_log, release_recovery
def upload(bucket, name, archive):
    assert not Path('/var/lib/pyracast/release-blocked').exists()
    if os.environ['MODE'] == 'frozen-upload' and not Path('/retry').exists():
        raise OSError('upload failed')
    Path('/uploaded').write_bytes(archive.read_bytes())
backup.upload_backup = upload
def offline(path):
    raise OSError('metadata unavailable')
operations_log.metadata = offline
sys.exit(release_recovery.main(sys.argv[2:]))
PYTHON
elif [[ ${1:-} == */release_recovery.py && ${3:-} =~ ^(opening-broker|advice)$ ]]; then
  printf 'python3 %s\n' "$*" >>/calls
  exec /usr/local/bin/python3 "$@"
elif [[ ${1:-} == */release_record.py && ${3:-} == serving ]]; then
  printf 'python3 %s\n' "$*" >>/calls
  exec /usr/local/bin/python3 "$@"
elif [[ ${1:-} == */edge_gate.py ]]; then
  printf 'python3 %s\n' "$*" >>/calls
  test -f /var/lib/pyracast/release-blocked || exit 90
  # The edge reaches the origin's answer only while an application serves it.
  test -e /app-running || exit 95
  case "$MODE" in
    origin-pull-edge|first-origin-pull-edge)
      echo 'https://example.com/health/live/ did not answer through the edge in 12 attempts: it answered 525.' >&2
      exit 1
      ;;
    origin-pull-challenge)
      echo 'The edge answered https://example.com/health/live/ with a Cloudflare challenge of this host.' >&2
      exit 3
      ;;
  esac
else
  exec /usr/local/bin/python3 "$@"
fi
SH
cat >/mock-bin/curl <<'SH'
#!/bin/bash
if [[ "$*" == *metadata.google.internal* ]]; then
  printf '{"access_token":"fixture-token"}\n'
else
  if [[ "$*" == *'https://example.com:8443/app/'* ]]; then
    cmp /var/lib/pyracast/gateway-maintenance/notice.yml /source/notice.yml || exit 94
    echo notice >>/calls
    echo 503
    exit 0
  fi
  [[ ! -f /var/lib/pyracast/gateway-maintenance/notice.yml ]] || exit 95
  printf 'curl %s\n' "$*" >>/calls
  [[ "$*" == *'--resolve example.com:8443:127.0.0.1'* ]] || exit 91
  [[ "$*" == *'https://example.com:8443/health/ready/'* ]] || exit 92
  [[ "$*" != *'--insecure'* ]] || exit 93
  case "$MODE" in
    killed-before-swap) if [[ $RUN == 1 ]]; then kill -KILL "$(cat /installer-pid)"; fi; printf 'ok\n' ;;
    tls) exit 60 ;;
    light-unready) if [[ ! -e /unready ]]; then touch /unready; exit 22; fi; printf 'ok\n' ;;
    response) printf 'unavailable\n' ;;
    resume-unready|resume-after-broker-failed|killed-recovery-cleanup) exit 22 ;;
    finished-unacknowledged-unready) if [[ $RUN == 2 ]]; then exit 22; fi; printf 'ok\n' ;;
    *) printf 'ok\n' ;;
  esac
fi
SH
cat >/mock-bin/systemctl <<'SH'
#!/bin/bash
case ${1:-} in
  is-system-running) exit 0 ;;
  show)
    if [[ -e /units/${!#}.started && ! -e /units/${!#}.ended ]]; then echo active; else echo inactive; fi
    exit 0
    ;;
  is-active)
    if [[ $3 == pyracast.service ]]; then printf 'systemctl %s\n' "$*" >>/calls; fi
    [[ -e /units/$3.started && ! -e /units/$3.ended ]]
    exit
    ;;
esac
printf 'systemctl %s\n' "$*" >>/calls
if [[ "$*" == 'start pyracast.service' ]]; then
  if [[ $MODE == final-start && ! -e /final-start-failed ]]; then touch /final-start-failed; exit 53; fi
  touch /units/pyracast.service.started
fi
# The installer is killed, or fails, once install-units.sh enables the timers after promotion.
if [[ "$*" == 'enable --now '* ]]; then
  case $MODE in
    killed-promoted*)
      if [[ ! -e /promotion-killed ]]; then touch /promotion-killed; kill -KILL "$(cat /installer-pid)"; fi
      ;;
    units-fail-after-promotion*) if [[ ! -e /units-failed ]]; then touch /units-failed; exit 1; fi ;;
  esac
fi
SH
# A transient unit runs detached from the command that started it; its output goes to the journal.
cat >/mock-bin/systemd-run <<'SH'
#!/bin/bash
unit=
while [[ $1 != -- ]]; do
  if [[ $1 == --unit=* ]]; then unit=${1#--unit=}; fi
  shift
done
shift
[[ -n $unit && ! -e /units/$unit.started ]] || exit 1
setsid bash -c 'touch "/units/$0.started"; "$@" >>"/units/$0.journal" 2>&1; touch "/units/$0.ended"' \
  "$unit" "$@" </dev/null >/dev/null 2>&1 &
for _ in $(seq 1 50); do
  if [[ -e /units/$unit.started ]]; then exit 0; fi
  sleep 0.1
done
exit 1
SH
cat >/mock-bin/journalctl <<'SH'
#!/bin/bash
for argument in "$@"; do
  case $argument in
    --unit=*) unit=${argument#--unit=} ;;
    --cursor-file=*) cursor=${argument#--cursor-file=} ;;
  esac
done
touch "/units/$unit.journal"
shown=$(cat "$cursor" 2>/dev/null || echo 0)
total=$(wc -l <"/units/$unit.journal")
tail -n "+$((shown + 1))" "/units/$unit.journal" | head -n "$((total - shown))"
echo "$total" >"$cursor"
SH
cat >/mock-bin/systemd-analyze <<'SH'
#!/bin/bash
printf 'systemd-analyze %s\n' "$*" >>/calls
if [[ $MODE == units-invalid ]]; then exit 54; fi
SH
cat >/mock-bin/flock <<'SH'
#!/bin/bash
# The installer's lock waits: the lock modes model the release lock (9), the one-off modes the one-off lock (8).
case "$MODE:$1:${!#}" in
  lock-*:--timeout:9 | one-off-*:--timeout:8 | second-try-after-stale-withdrawal:--timeout:9)
    # The stale-withdrawal mode's first try times out on the release lock; its second try takes it.
    if [[ $MODE == second-try-after-stale-withdrawal && $RUN != 1 ]]; then exec /usr/bin/flock "$@"; fi
    printf 'attempt\n' >/lock-attempt
    if [[ $MODE == *-timeout || $MODE == second-try-after-stale-withdrawal ]]; then
      exec /usr/bin/flock --timeout 0.2 "${@:3}"
    fi
    if [[ $MODE == lock-error ]]; then exit 64; fi
    ;;
esac
exec /usr/bin/flock "$@"
SH
cat >/mock-bin/docker <<'SH'
#!/bin/bash
printf 'docker %s\n' "$*" >>/calls
if [[ $1 == login ]]; then cat >/dev/null; exit 0; fi
if [[ $1 == compose ]]; then
  environment= file=
  for (( index = 2; index < $#; index++ )); do
    next=$((index + 1))
    case ${!index} in
      --env-file) [[ -n $environment ]] || environment=${!next} ;;
      -f) [[ -n $file ]] || file=${!next} ;;
    esac
  done
  for name in $(sed -n 's/^# requires //p' "$file"); do
    grep -q "^$name=." "$environment" || { echo "required variable $name is missing a value" >&2; exit 94; }
  done
fi
# Compose hashes a service as rendered: its image, the secrets it gets and the paths it mounts.
service_hash() {
  case $1 in
    postgres) cat "$(sed -n 's/^DATABASE_ENV_FILE=//p' "$environment")" ;;
    rabbitmq) cat "$(sed -n 's/^BROKER_ENV_FILE=//p' "$environment")" ;;
    gateway) grep -E '^(GATEWAY_ROUTES|ORIGIN_PULL|ORIGIN_PULL_CA)=' "$environment" ;;
  esac | cat - <(grep "^${1^^}_IMAGE=" "$environment") | sha256sum | cut -d' ' -f1
}
# A container whose runtime secret the role's password does not match cannot connect.
connects() { cmp -s /role "$1/runtime.env" || exit 58; }
# A clean shutdown stopped PostgreSQL by hand; only starting its container brings it back.
if [[ -e /postgres-stopped ]]; then
  case "$*" in
    *' up '*' postgres') rm -f /postgres-stopped ;;
    *' python -c import django'* | *' migrate python -c '*check_release* | *' run --rm --no-deps migrate' | *'exec -T postgres'*) exit 1 ;;
  esac
fi
if [[ $MODE == frozen-* && $MODE != frozen-room && $MODE != frozen-image && $MODE != frozen-old ]]; then
  case "$*" in
    *"SELECT oid FROM pg_database WHERE datname='pyracast'"*) echo 42; exit 0 ;;
    *"SELECT oid FROM pg_database WHERE datname='pyracast_before'"*) test -f /before && echo 42; exit 0 ;;
    *' -d pyracast_before')
      [[ $MODE != frozen-dump || -e /retry ]] || exit 44
      grep -Fq 'pg_dump' || exit 45
      cat /before
      echo 'pyracast-counts {"django_migrations":40,"plants_plant":3}' >&2
      exit 0 ;;
    *'psql '*' -d postgres'|*'psql '*' -d postgres -v original=42')
      script=$(cat)
      case $script in
        *'STRATEGY FILE_COPY'*)
          [[ ! -e /app-running && -s /var/lib/pyracast/frozen.json ]] || exit 90
          mv /database.rows /before
          if [[ $MODE == frozen-copy ]]; then kill -KILL "$(cat /installer-pid)"; exit 1; fi
          if [[ $MODE == frozen-full ]]; then echo 'No space left on device' >&2; exit 1; fi
          cp /before /database.rows
          touch /backup-complete ;;
        *'RENAME TO pyracast_discard'*)
          [[ ! -e /app-running ]] || exit 93
          if [[ -e /before ]]; then mv /before /database.rows; fi
          if [[ $MODE == frozen-twice && ! -e /retry ]]; then kill -KILL "$PPID"; fi ;;
        *'RESET default_transaction_read_only'*)
          [[ $(readlink /opt/pyracast/current) == "$NEW_RELEASE" ]] || exit 96
          rm -f /fenced ;;
        *'DROP DATABASE pyracast_before'*)
          [[ -f /uploaded && -f /verified ]] || exit 97
          rm -f /before
          if [[ $MODE == frozen-drop && ! -e /retry ]]; then kill -KILL "$PPID"; fi ;;
      esac
      exit 0 ;;
    *'SET default_transaction_read_only = on') touch /fenced ;;
    *' exec -T api python -c '*'/health/ready/'*)
      [[ -e /fenced && -f /var/lib/pyracast/gateway-maintenance/notice.yml ]] || exit 94
      if [[ $MODE == frozen-health ]]; then exit 44; fi ;;
    *' run --rm --no-deps migrate')
      if [[ $RUN == 1 ]]; then echo migrated; else echo repaired; fi >>/database.rows
      if [[ $MODE == frozen-migrate || $MODE == frozen-twice ]]; then kill -KILL "$PPID"; fi ;;
    *' up --detach --wait --wait-timeout 180')
      if [[ $MODE == frozen-worker && $RUN == 1 ]]; then exit 44; fi ;;
    *' up -d --wait --wait-timeout 180 --scale background=0 --scale links=0')
      if [[ $RUN == 2 ]]; then exit 0; fi
      [[ ! -e /fenced && $(readlink /opt/pyracast/current) == "$NEW_RELEASE" ]] || exit 95
      echo committed >>/database.rows
      if [[ $MODE == frozen-worker ]]; then exit 44; fi
      if [[ $MODE == frozen-reopened ]]; then kill -KILL "$PPID"; fi ;;
    *pg_restore*)
      if [[ $MODE == frozen-restore && ! -e /retry ]]; then exit 44; fi
      touch /verified ;;
  esac
fi
# The database as rows: a rewind copies back the dump of the object the session names.
case "$*" in
  *pg_restore* | *'DROP DATABASE'*)
    object=$(sed -n 's/.*"object": "\([^"]*\)".*/\1/p' /var/lib/pyracast/reset/session.json 2>/dev/null)
    if [[ -n $object ]]; then cp "/database.rows.${object##*/}" /database.rows; fi
    ;;
esac
# The candidate's writers commit once its full stack starts.
if [[ $1 == compose && " $* " == *' up '* && ${!#} =~ ^(180|links=0)$ && ! -e /fenced && $(realpath -m "$file") == "$NEW_RELEASE/deploy/compose.yaml" ]]; then
  ups=$(( $(cat /candidate-ups 2>/dev/null || echo 0) + 1 ))
  echo "$ups" >/candidate-ups
  echo "written-by-candidate-$RUN-$ups" >>/database.rows
fi
if [[ "$*" == *' up -d --no-recreate --wait --wait-timeout 180 postgres' ]]; then
  test -f /var/lib/pyracast/release-blocked || exit 90
  touch /database-initialized
fi
if [[ "$*" == *' up -d postgres' || "$*" == *' up -d rabbitmq' ]]; then
  test -f /var/lib/pyracast/release-blocked || exit 90
  test -f /backup-complete || exit 91
  touch /support-changed
fi
# The installer holds the one-off lock to its end, so a one-off asked for while it migrates is refused.
if [[ "$*" == *' run --rm --no-deps migrate' ]]; then
  bash /fixture/deploy/one-off.sh pyracast replay_forecast_method 2>/dev/null
  (( $? == 75 )) || exit 98
fi
# Running api one-offs: a rehearsal probe, whose database is a throwaway, and one that the
# Compose command documented before deploy/one-off.sh started, which carries only Compose's labels.
case "$MODE:$*" in
  *' -T api pyracast hold')
    printf 'locked\n'
    read -r _
    ;;
  success:"$ONE_OFF_SCAN") echo 'pyracast-rehearsal-0123-probe true' ;;
  orphaned-one-off:"$ONE_OFF_SCAN") printf '%s\n' 'pyracast-rehearsal-0123-probe true' 'pyracast-api-run-0123456789ab ' ;;
  preflight:*' --profile release pull --quiet' | redeploy-preflight:*' --profile release pull --quiet') exit 41 ;;
  light*:*' --profile release pull --quiet')
    if [[ $MODE == light-preflight ]]; then exit 41; fi
    if [[ $MODE == light-gateway-stops ]]; then sed -i 's/^healthy/unhealthy/' /support/gateway-container; fi
    ;;
  metadata:*169.254.169.254*) exit 55 ;;
  release-check:*' migrate python -c '*check_release* | light-release-check:*' migrate python -c '*check_release*)
    echo 'CommandError: The migration ledger names unknown Pyracast migrations' >&2
    exit 1
    ;;
  resume-failed:*'current/deploy/compose.yaml up -d --wait --wait-timeout 180') exit 57 ;;
  drain:*' stop -t 660 worker background links notifications')
    if [[ ! -e /drain-refused ]]; then
      touch /drain-refused
      exit 47
    fi
    ;;
  stop-failed:*' stop -t 660 worker background links notifications') exit 47 ;;
  support-rabbit:*' up -d rabbitmq' | resume-unready:*' up -d rabbitmq') exit 42 ;;
  support-postgres:*' up -d postgres') exit 46 ;;
  migration:*' run --rm --no-deps migrate' | maintenance-migration:*' run --rm --no-deps migrate' | maintenance-replaced:*' run --rm --no-deps migrate' | maintenance-prepared:*' run --rm --no-deps migrate' | retry-*:*' run --rm --no-deps migrate') exit 43 ;;
  light-worker-unhealthy:*"$NEW_RELEASE"*' up '*' worker notifications') exit 44 ;;
  light-killed:*"$NEW_RELEASE"*' up '*' worker notifications' | light-retry:*"$NEW_RELEASE"*' up '*' worker notifications' | light-killed-promoted:*' up '*' dispatcher background links')
    if [[ $RUN == 1 ]]; then kill -KILL "$PPID"; fi
    ;;
  light-hash-unreadable:*' config --hash '*) exit 14 ;;
  *:*' exec -T postgres psql '*' -c SELECT count(*) FROM public.django_migrations') echo 40 ;;
  light-migration*:*' migrate python -c '*check_release* | frozen-upload:*' migrate python -c '*check_release*) exit 3 ;;
  light-migration-fails:*' run --rm --no-deps migrate') exit 43 ;;
  held-then-rebooted:*' run --rm --no-deps migrate') if [[ $RUN == 1 ]]; then exit 43; fi ;;
  stray-tempfail:*' run --rm --no-deps migrate') exit 75 ;;
  stray-overtaken:*' run --rm --no-deps migrate') exit 4 ;;
  killed-migration-locked:*' migrate python -c '*check_release*)
    if [[ $RUN == 2 ]]; then
      echo 'CommandError: Another Pyracast migration is running. Retry after it completes.' >&2
      exit 1
    fi
    ;;
  reboot-preflight-fails:*' migrate python -c '*check_release*) if [[ $RUN == 2 ]]; then exit 56; fi ;;
  killed-promoted-recovery-fails:*' up --detach --wait --wait-timeout 180 postgres rabbitmq') exit 1 ;;
  recovered:*' run --rm --no-deps migrate') if [[ $RUN == 1 ]]; then exit 43; fi ;;
  recovered:*'current/deploy/compose.yaml up -d --wait --wait-timeout 180') if [[ $RUN == 2 ]]; then exit 57; fi ;;
  health:*'releases/'*' up -d --wait --wait-timeout 180 --scale background=0 --scale links=0') exit 44 ;;
  cancelled:*' run --rm --no-deps migrate')
    touch /migration-entered
    for _ in $(seq 1 300); do
      if [[ -e /continue ]]; then break; fi
      sleep 0.1
    done
    test -e /continue || exit 70
    ;;
  killed:*' run --rm --no-deps migrate' | mixed-handoff:*' run --rm --no-deps migrate' | second-try-*:*' run --rm --no-deps migrate' | killed-migration-locked:*' run --rm --no-deps migrate' | reboot-preflight-fails:*' run --rm --no-deps migrate')
    test -f /var/lib/pyracast/release-blocked || exit 90
    touch /migration-entered
    if [[ $RUN == 1 ]]; then kill -KILL "$PPID"; fi
    ;;
  killed-recovery-cleanup:*' stop -t 660 worker background links notifications')
    if [[ -e /recovering ]]; then
      stops=$(( $(cat /recovery-stops 2>/dev/null || echo 0) + 1 ))
      echo "$stops" >/recovery-stops
      if (( stops == 6 )); then kill -KILL "$PPID"; fi
    fi
    ;;
esac
case "$*" in
  *' stop -t 100 api') rm -f /app-running ;;
  *'current/deploy/compose.yaml up -d --wait --wait-timeout 180')
    connects "$PREVIOUS_SECRETS"
    cp "$PREVIOUS_SECRETS/runtime.env" /resumed-with
    touch /app-running
    ;;
  *' up -d --wait --wait-timeout 180 --scale background=0 --scale links=0') connects "$RELEASE_SECRETS"; touch /app-running ;;
  *' up -d --no-deps --wait --wait-timeout 180 api web')
    if [[ -e /support-changed && ! -f /var/lib/pyracast/gateway-maintenance/notice.yml ]]; then exit 95; fi
    connects "$RELEASE_SECRETS"
    touch /app-running
    ;;
  *' up -d --wait --wait-timeout 180') test -f /var/lib/pyracast/gateway-maintenance/routes.yml || exit 95 ;;
  *' config --hash '*) printf '%s %s\n' "${!#}" "$(service_hash "${!#}")" ;;
  *' ps --quiet postgres' | *' ps --quiet rabbitmq' | *' ps --quiet gateway') printf '%s-container\n' "${!#}" ;;
  'inspect --format {{.Config.Image}} '*)
    service=${!#}
    service=${service%-container}
    sed -n "s/^${service^^}_IMAGE=//p" /opt/pyracast/current/deploy/release.env
    ;;
  'inspect --format {{.State.Health.Status}} '*)
    if [[ ! -e /support/${!#} ]]; then exit 1; fi
    cat "/support/${!#}"
    ;;
  *' run --rm --no-deps api python -c import django'*) connects "$RELEASE_SECRETS" ;;
  *' config --format json') printf '{"services": {"postgres": {"image": "postgres@sha256:fixture"}}}\n' ;;
  *' config --format json --no-env-resolution')
    broker=$(sed -n 's/^RABBITMQ_IMAGE=//p' "$environment")
    printf '{"services": {"postgres": {"image": "postgres@sha256:fixture"}, "rabbitmq": {"image": "%s"}}}\n' "$broker"
    ;;
  *' exec -T postgres postgres --version') printf 'postgres (PostgreSQL) %s\n' 8.4 ;;
  'run --rm --network none --entrypoint postgres '*)
    printf 'postgres (PostgreSQL) %s\n' "$([[ $MODE == postgres-major ]] && echo 9.0 || echo 8.5)"
    ;;
  *' ps --all --quiet rabbitmq') if [[ -s /broker-image ]]; then echo rabbitmq-container; fi ;;
  'inspect rabbitmq-container')
    printf '[{"Image": "id:%s", "Config": {"Labels": {"com.docker.compose.service": "rabbitmq", "com.docker.compose.oneoff": "False"}}}]\n' "$(cat /broker-image)"
    ;;
  'image inspect --format {{.Id}} '*) printf 'id:%s\n' "${!#}" ;;
  *query_to_xml*) printf 'django_migrations 40\nplants_plant 3\n' ;;
  *'FROM pg_roles WHERE rolname IN'*) printf '2\n' ;;
esac
if [[ $1 == compose && " $* " == *' up '* ]]; then
  case ${!#} in
    rabbitmq|180|links=0|-d)
      broker=$(sed -n 's/^RABBITMQ_IMAGE=//p' "$environment")
      printf '%s\n' "$broker" >/broker-image
      ;;
  esac
fi
SH
cat >/mock-bin/sync <<'SH'
#!/bin/bash
printf 'sync %s\n' "$*" >>/calls
if [[ $MODE == frozen-promote && $2 == /opt/pyracast ]]; then
  /usr/bin/sync "$@"
  kill -KILL "$PPID"
  exit 0
fi
exec /usr/bin/sync "$@"
SH
cat >/mock-bin/install <<'SH'
#!/bin/bash
# The container may not give a directory to another user.
if [[ $1 == -d && $2 == -o && $3 == 65532 ]]; then
  printf 'install %s\n' "$*" >>/calls
  exec /usr/bin/install -d "${@:6}"
fi
exec /usr/bin/install "$@"
SH
chmod 755 /mock-bin/*
export PATH=/mock-bin:$PATH
revision=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
repository=us-docker.pkg.dev/project/repo
backend_image=$repository/backend@sha256:0000000000000000000000000000000000000000000000000000000000000000
rebuilt_backend_image=$repository/backend@sha256:4444444444444444444444444444444444444444444444444444444444444444
retired_backend_image=$repository/backend@sha256:5555555555555555555555555555555555555555555555555555555555555555
web_image=$repository/web@sha256:2222222222222222222222222222222222222222222222222222222222222222
gateway_image=$repository/gateway@sha256:3333333333333333333333333333333333333333333333333333333333333333
postgres_image=$repository/postgres@sha256:1111111111111111111111111111111111111111111111111111111111111111
rabbitmq_image=$repository/rabbitmq@sha256:6666666666666666666666666666666666666666666666666666666666666666
rebuilt_gateway_image=$repository/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
rebuilt_postgres_image=$repository/postgres@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
rebuilt_rabbitmq_image=$repository/rabbitmq@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
retired_rabbitmq_image=$repository/rabbitmq@sha256:7777777777777777777777777777777777777777777777777777777777777777
previous_rabbitmq_image=$repository/rabbitmq@sha256:9999999999999999999999999999999999999999999999999999999999999999
public_broker=rabbitmq@sha256:8888888888888888888888888888888888888888888888888888888888888888
# Release directories are named <commit>-<image digest prefix>, as the installer names them.
old_release=/opt/pyracast/releases/1111111111111111111111111111111111111111-222222222222
older_release=/opt/pyracast/releases/3333333333333333333333333333333333333333-444444444444
release_run=$revision-77-1
helper_marker=0123456789abcdef0123456789abcdef
retry_refused="This maintenance is not this release's: an operator acted on it after the first try. The automatic retry changed nothing; release again by hand when the operator is done."
recovery_modes=" light-killed killed-backup killed killed-recovery-cleanup resume-after-broker-failed mixed-handoff "

release_directory() {
  printf '/opt/pyracast/releases/%s-%s' "$revision" "$(printf '%s\n' "$@" | sha256sum | cut -c1-12)"
}
usual_release=$(release_directory "$backend_image" "$web_image" "$gateway_image" "$postgres_image" "$rabbitmq_image")
rebuilt_gateway_release=$(release_directory "$backend_image" "$web_image" "$rebuilt_gateway_image" "$postgres_image" "$rabbitmq_image")
previous_build=$(release_directory "$rebuilt_backend_image" "$web_image" "$gateway_image" "$postgres_image" "$rabbitmq_image")

run_cancelled_release() {
  local stage=/run/pyracast-release-$revision-1-1-1 follower
  mkdir -p "$stage/bundle"
  cp -R /fixture/deploy "$stage/bundle/"
  cp /source/install-release.sh /source/release_unit.py "$stage/bundle/deploy/"
  cp /fixture/commits "$stage/bundle/"
  mv /migration.json "$stage/migration.json"
  /usr/local/bin/python3 "$stage/bundle/deploy/release_unit.py" start "$stage" "$revision" \
    "${images[@]}" >/follow-cancelled 2>&1 &
  follower=$!
  for _ in $(seq 1 300); do
    if [[ -e /migration-entered ]]; then break; fi
    sleep 0.1
  done
  [[ -e /migration-entered ]]
  kill -KILL "$follower"
  wait "$follower" || true
  touch /continue
  for _ in $(seq 1 600); do
    if [[ -e $stage/status ]]; then break; fi
    sleep 0.1
  done
  /usr/local/bin/python3 "$stage/bundle/deploy/release_unit.py" follow "$stage"
}

run_release() {
  if [[ $MODE == cancelled ]]; then
    run_cancelled_release
    return
  fi
  if [[ $MODE != lock-* && $MODE != one-off-* && ! ($MODE == second-try-after-stale-withdrawal && $RUN == 1) ]]; then
    bash -c 'printf "%s\n" "$$" >/installer-pid; exec bash /source/install-release.sh "$@"' installer \
      "$revision" "${images[@]}" /fixture /migration.json
    return
  fi
  /usr/local/bin/python3 - "$MODE" /source/install-release.sh "$revision" "${images[@]}" /fixture /migration.json <<'PY'
import os
import select
import subprocess
import sys

os.mkfifo('/lock-attempt')
attempt = os.open('/lock-attempt', os.O_RDWR | os.O_NONBLOCK)
# A one-off holds its lock through the docker client deploy/one-off.sh runs it with.
one_off = sys.argv[1].startswith('one-off-')
holder = subprocess.Popen(
    ['bash', '/source/one-off.sh', 'pyracast', 'hold'] if one_off else
    ['/usr/bin/flock', '/var/lib/pyracast/release.lock', 'bash', '-c', "printf 'locked\\n'; read -r release"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)
installer = None
try:
    assert holder.stdout is not None and holder.stdin is not None
    assert select.select([holder.stdout], [], [], 10)[0], 'Lock holder did not start'
    assert holder.stdout.readline() == 'locked\n'
    installer = subprocess.Popen(['bash', *sys.argv[2:]])
    assert select.select([attempt], [], [], 10)[0], 'Installer did not attempt the lock'
    assert os.read(attempt, 100) == b'attempt\n'
    if sys.argv[1] in ('lock-wait', 'one-off-wait'):
        try:
            status = installer.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        else:
            raise AssertionError(f'Installer exited while the shared lock was held: {status}')
        held = (
            'docker compose --env-file /source/release.env -f /source/compose.yaml'
            ' -f /source/compose.one-off.yaml run --rm --no-deps -T api pyracast hold\n'
        ) if one_off else ''
        with open('/calls') as calls:
            assert calls.read() == held, 'The installer acted before it held its locks'
        holder.stdin.write('release\n')
        holder.stdin.flush()
        assert holder.wait(timeout=5) == 0
    status = installer.wait(timeout=30)
finally:
    os.close(attempt)
    os.unlink('/lock-attempt')
    if installer is not None and installer.poll() is None:
        installer.kill()
        installer.wait(timeout=5)
    if holder.poll() is None:
        assert holder.stdin is not None
        holder.stdin.write('release\n')
        holder.stdin.flush()
        holder.wait(timeout=5)
raise SystemExit(status)
PY
}

absent() {
  if grep -q -- "$1" /calls; then
    echo "Unexpected call matching: $1" >&2
    return 1
  fi
}

units_untouched() {
  for unit in "${units[@]}"; do grep -Fxq 'previous unit' "/etc/systemd/system/$unit"; done
  absent daemon-reload
}

units_installed() {
  for unit in "${units[@]}"; do cmp "/source/systemd/$unit" "/etc/systemd/system/$unit"; done
  cmp /source/needrestart-pyracast.conf /etc/needrestart/conf.d/pyracast.conf
  grep -Fxq 'host-owned unit' /etc/systemd/system/pyracast.service
  grep -Fxq 'systemctl enable --now pyracast-backup.timer pyracast-content.timer pyracast-frozen.timer pyracast-rehearsal.timer pyracast-release-recovery.timer pyracast-watchdog.timer' /calls
}

no_prerelease_files() {
  if compgen -G '/var/lib/pyracast/reset/*-prerelease-*' >/dev/null; then
    ls -l /var/lib/pyracast/reset >&2
    return 1
  fi
}

# Under the path that created the containers: the link's path would change the gateway's mounts and replace it.
only_waited_for_health() {
  [[ $(grep -c ' up ' /calls) == 1 ]]
  grep -q " -f $new_release/deploy/compose.yaml up -d --wait --wait-timeout 180$" /calls
}

# The live release goes on writing after /rows-after was taken; it loses none of those rows.
rows_added_only() { cmp -n "$(stat -c %s /rows-after)" /rows-after /database.rows; }

# A maintenance neither stops nor replaces a container before a start under way has ended.
start_ended_first() {
  [[ "$(grep -n '^previous start ended$' /calls | cut -d: -f1)" -lt "$(grep -nE ' (stop -t|up) ' /calls | head -n 1 | cut -d: -f1)" ]]
}

maintenance_ended() {
  no_prerelease_files
  [[ ! -e /var/lib/pyracast/reset/session.json ]]
}

recovery_point_kept() {
  [[ -f /var/lib/pyracast/reset/fixture-prerelease-$1.dump ]]
  grep -Fq '"django_migrations": 40' "/var/lib/pyracast/reset/fixture-prerelease-$1.json"
}

next_run() {
  rm -f /migration-entered /backup-entered /backup-complete /support-changed /pull-entered
  printf '{"PGUSER":"owner","PGPASSWORD":"password"}\n' >/migration.json
  RUN=$1
  : >/calls
  if run_release >/result 2>&1; then
    result=0
  else
    result=$?
  fi
}

recover() {
  local command
  command=$(sed -n "s/^.*[Rr]ecover with: \(python3 \/opt\/pyracast\/current\/deploy\/reset_database.py .*\)$/\1/p" /result)
  [[ $command == "$tool $1" ]]
  bash -c "$command" >/recovered 2>&1 || { cat /recovered >&2; return 1; }
  [[ ! -e /var/lib/pyracast/release-blocked ]]
  [[ ! -e /var/lib/pyracast/reset/session.json ]]
  [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
}

# The recovery timer's run, from the helpers of the release in /opt/pyracast/current.
run_recovery() {
  : >/calls
  if python3 /opt/pyracast/current/deploy/release_recovery.py /etc/pyracast/host.json "$@" >/recovery-run 2>&1; then
    recovery_result=0
  else
    recovery_result=$?
  fi
}

tool='python3 /opt/pyracast/current/deploy/reset_database.py /etc/pyracast/host.json'
session=/var/lib/pyracast/reset/session.json
# The maintenance session holds the marker's identity and names $1 as the database's recovery point;
# $2 is quiet when nothing served since that dump, unproven otherwise (the field is then absent).
session_names() {
  /usr/local/bin/python3 - "$session" /var/lib/pyracast/release-blocked "$1" "${old_release##*/}" "${new_release##*/}" "$2" <<'PY'
import json
import sys
from pathlib import Path
session = json.loads(Path(sys.argv[1]).read_text())
marker = Path(sys.argv[2]).read_text().strip()
assert marker, 'The marker holds no identity'
assert sys.argv[6] in {'quiet', 'unproven'}, sys.argv[6]
expected = {
    'marker': marker, 'object': sys.argv[3], 'release': sys.argv[4], 'replaced': True,
    'target': sys.argv[5],
}
if sys.argv[6] == 'quiet':
    expected['quiet_since_dump'] = True
assert session == expected, session
PY
}
# Once a broker image other than current's opened the broker data, the printed recovery is a
# release: abort and restore would start current's broker on that data.
release_printed() {
  grep -Fq 'Release the same revision or a forward fix.' "${1:-/result}"
  if grep -q 'reset_database.py' "${1:-/result}"; then return 1; fi
}
broker_reads='^docker (compose .* (config --format json --no-env-resolution|ps --all --quiet rabbitmq)|inspect rabbitmq-container|image inspect --format \{\{\.Id\}\} .*)$'
# The broker record names this maintenance's marker, the release in current when the broker
# data was opened, and the candidate's broker image only.
broker_opened_by_candidate() {
  /usr/local/bin/python3 - /var/lib/pyracast/broker-opened.json /var/lib/pyracast/release-blocked "$rabbitmq_image" "${old_release##*/}" <<'PY'
import hashlib
import json
import sys
from pathlib import Path
record = json.loads(Path(sys.argv[1]).read_text())
marker = hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest()
assert record == {'marker': marker, 'release': sys.argv[4], 'images': [sys.argv[3]]}, record
PY
}
# Before the first promotion no current exists, so the record counts for every later release.
broker_opened_for_every_release() {
  /usr/local/bin/python3 - /var/lib/pyracast/broker-opened.json "$rabbitmq_image" <<'PY'
import json
import sys
from pathlib import Path
record = json.loads(Path(sys.argv[1]).read_text())
assert set(record) == {'marker', 'images'} and record['images'] == [sys.argv[2]], record
PY
}
# The attempt that created the marker recorded its revision and when the block began, in UTC.
marker_records() {
  /usr/local/bin/python3 - /var/lib/pyracast/release-blocked "$revision" <<'PY'
import datetime
import json
import sys
from pathlib import Path
record = json.loads(Path(sys.argv[1]).read_text())
assert record['revision'] == sys.argv[2], record
began = datetime.datetime.fromisoformat(record['started_at'])
assert began.utcoffset() == datetime.timedelta(0), record
PY
}
# The files a refused or held try must leave byte-identical.
held_files() {
  local file
  for file in /var/lib/pyracast/release-blocked "$session" /var/lib/pyracast/release-run /var/lib/pyracast/reset/*.dump; do
    if [[ -e $file ]]; then printf '%s %s\n' "$file" "$(sha256sum <"$file")"; else printf '%s absent\n' "$file"; fi
  done
  readlink /opt/pyracast/current || echo "no current release"
}
run_entries() {
  if [[ -e /run/pyracast ]]; then stat -c %a /run/pyracast; ls -A /run/pyracast; else echo absent; fi
}
already_live="Release $revision with these images is already live; its units, service and readiness are checked."
host_finishes="Release $revision is serving, but a step after promotion failed. The host finishes the units and the service at its next recovery run, 60 seconds after this release ends; pyracast_release_recovered in the operations log confirms it. See the line above."
seeded_rows() { printf '%s\n' tenant issued-figure sent-mail-marker paid-call-count "$@"; }
no_rewind() {
  absent pg_restore
  absent 'DROP DATABASE'
}
# Every row of /rows-before is still there, in order.
rows_kept() { grep -Fxf /rows-before /database.rows | cmp - /rows-before; }
# A clean reboot empties /run and leaves PostgreSQL stopped by hand; the job's second try then
# carries the same release forward on the database as the first try left it.
forward_after_reboot() {
  rm -rf /run/pyracast
  touch /postgres-stopped
  cp /database.rows /rows-before
  RELEASE_AUTOMATIC=1 PYRACAST_RELEASE_TRY=2 next_run 2
  [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked && ! -e /postgres-stopped ]]
  [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
  grep -q ' run --rm --no-deps migrate$' /calls
  maintenance_ended
  local started verified
  started=$(grep -n ' up -d --no-recreate --wait --wait-timeout 180 postgres$' /calls | head -n 1 | cut -d: -f1)
  verified=$(grep -n ' exec -T postgres postgres --version$' /calls | head -n 1 | cut -d: -f1)
  [[ -n $started && -n $verified && $started -lt $verified ]]
  rows_kept
  grep -q '^written-by-candidate-2-' /database.rows
  if cmp -s /database.rows /database.rows.fixture-prerelease-1.dump; then return 1; fi
  no_rewind
  cp /database.rows /rows-after
  RELEASE_AUTOMATIC=1 PYRACAST_RELEASE_RUN=$revision-78-1 PYRACAST_RELEASE_TRY=1 next_run 3
  [[ "$result" == 0 ]]
  grep -Fxq "$already_live" /result
  only_waited_for_health
  rows_added_only
}
# The serving release beside which a release is light: host.json's secrets, the same support folders,
# and support containers that carry the hashes of its configuration. Most modes break one condition.
unchanged_support() {
  local service files hash
  printf 'PGUSER=new-runtime\n' >"$PREVIOUS_SECRETS/runtime.env"
  printf 'RABBITMQ_DEFAULT_PASS=new-password\n' >"$PREVIOUS_SECRETS/broker.env"
  printf 'POSTGRES_PASSWORD=new-password\n' >"$PREVIOUS_SECRETS/database.env"
  if [[ $MODE == light-secret* ]]; then printf 'PGUSER=old-runtime\n' >"$PREVIOUS_SECRETS/runtime.env"; fi
  cp "$PREVIOUS_SECRETS/runtime.env" /role
  cp -R /source/gateway /source/postgres /source/rabbitmq /source/routes.yml /source/origin-pull-off.pem "$live/deploy/"
  case $MODE in
    light-routes) echo '# serving' >>"$live/deploy/routes.yml" ;;
    light-gateway) echo '# serving' >>"$live/deploy/gateway/Dockerfile" ;;
    light-dispatch) sed -i "s#^POSTGRES_IMAGE=.*#POSTGRES_IMAGE=$rebuilt_postgres_image#" "$live/deploy/release.env" ;;
  esac
  files=$(/usr/local/bin/python3 - "$live/deploy" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, '/fixture')
from deploy import release_environment
files = release_environment.gateway_files(Path(sys.argv[1]), '')
folder = release_environment.gateway_folder(release_environment.GATEWAY_FILES, files)
release_environment.store_gateway_files(folder, files)
print(folder)
PY
)
  printf '%s\n' ORIGIN_PULL=off "GATEWAY_ROUTES=$files/routes.yml" "ORIGIN_PULL_CA=$files/origin-pull-ca.pem" \
    "DATABASE_ENV_FILE=$PREVIOUS_SECRETS/database.env" "BROKER_ENV_FILE=$PREVIOUS_SECRETS/broker.env" \
    >>"$live/deploy/release.env"
  cp "$live/deploy/release.env" /live-release.env
  mkdir /support
  for service in postgres rabbitmq gateway; do
    hash=$(MODE=serving docker compose --env-file "$live/deploy/release.env" -f "$live/deploy/compose.yaml" config --hash "$service")
    echo "healthy ${hash#* }" >"/support/$service-container"
  done
  if [[ $MODE == light-unhealthy ]]; then sed -i 's/^healthy/unhealthy/' /support/rabbitmq-container; fi
  local boot applied=40
  boot=$(cat /proc/sys/kernel/random/boot_id)
  case $MODE in
    light-young-backup|light-migration-young-backup) ;;
    light-earlier-boot) boot=an-earlier-boot ;;
    light-backup-before-migration) applied=39 ;;
    *) return 0 ;;
  esac
  printf '{"mark": {"boot_id": "%s", "uptime_seconds": %s}, "counts": {"django_migrations": %s}}\n' \
    "$boot" "$(cut -d' ' -f1 /proc/uptime)" "$applied" >/var/lib/pyracast/last-backup.json
}
# The previous release serves from its own files, and nothing holds the site.
previous_serves() {
  [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
  [[ ! -e /var/lib/pyracast/release-blocked && ! -e "$session" ]]
  cmp /live-release.env /opt/pyracast/current/deploy/release.env
  cmp /role "$PREVIOUS_SECRETS/runtime.env"
  no_rewind
}
for MODE in frozen-copy frozen-full frozen-migrate frozen-twice frozen-health frozen-promote frozen-reopened frozen-worker frozen-dump frozen-upload frozen-restore frozen-drop frozen-success frozen-room frozen-image frozen-old killed-recovery-cleanup resume-after-broker-failed mixed-handoff interrupted-restore postgres-major low-disk preflight release-check secrets units-invalid metadata image public-broker live-artifact redeploy-preflight drain backup support-postgres support-rabbit resume-failed resume-unready stop-failed switch maintenance-backup migration health tls response success prune first-success first-stale-notice redeploy final-start first-backup killed-backup killed lock-wait lock-timeout maintenance-success maintenance-migration maintenance-replaced maintenance-prepared maintenance-record-invalid record-invalid retry-migration retry-held retry-backup recovered cancelled origin-pull origin-pull-edge origin-pull-challenge first-origin-pull first-origin-pull-edge lock-error stray-tempfail stray-overtaken killed-before-swap killed-migration-locked reboot-preflight-fails second-try-after-reset second-try-after-restore second-try-after-stale-withdrawal second-try-operator-marker second-try-after-prepare held-then-rebooted killed-promoted killed-promoted-retry-first killed-promoted-recovery-fails killed-promoted-after-reset units-fail-after-promotion units-fail-after-promotion-uuid finished-unacknowledged finished-unacknowledged-unready invalid-try one-off-wait one-off-timeout orphaned-one-off older-than-production light light-preflight light-release-check light-backup light-killed-dump light-migration-fails light-unready light-worker-unhealthy light-killed light-killed-promoted light-retry light-unhealthy light-hash-unreadable light-routes light-gateway light-gateway-stops light-units light-secret light-migration light-dispatch light-young-backup light-earlier-boot light-backup-before-migration light-migration-young-backup; do
  export MODE RUN=1
  pending=/var/lib/pyracast/frozen-backup.json
  rm -f /var/lib/pyracast/frozen.json "$pending" /before /fenced /retry /uploaded /verified
  new_release=$usual_release
  if [[ $MODE == light-gateway ]]; then new_release=$rebuilt_gateway_release; fi
  export NEW_RELEASE=$new_release
  rm -rf /opt/pyracast/gateway-files /support /unready /var/lib/pyracast/last-backup.json
  cp /host.json /etc/pyracast/host.json
  if [[ $MODE == *origin-pull* ]]; then
    /usr/local/bin/python3 - /etc/pyracast/host.json /source/origin-pull-off.pem <<'PY'
import json
import sys
from pathlib import Path
host = Path(sys.argv[1])
authority = Path(sys.argv[2]).read_text()
host.write_text(json.dumps({**json.loads(host.read_text()), 'origin_pull_ca': authority}))
PY
  fi
  rm -rf /opt/pyracast/current /opt/pyracast/current.next /opt/pyracast/releases/* /run/pyracast /var/lib/pyracast/reset
  rm -f /var/lib/pyracast/release-blocked /var/lib/pyracast/release-state.json /migration-entered /backup-entered /backup-complete /support-changed /pull-entered /database-initialized
  rm -f /etc/needrestart/conf.d/pyracast.conf
  rm -f /role /app-running /resumed-with /switched-while-running /first-session.json /first-marker
  rm -rf /var/lib/pyracast/gateway-maintenance
  if [[ $MODE == first-stale-notice ]]; then
    mkdir /var/lib/pyracast/gateway-maintenance
    cp /source/notice.yml /var/lib/pyracast/gateway-maintenance/
    touch /var/lib/pyracast/release-blocked
  fi
  rm -f /seeded-session.json
  rm -rf /units /continue /follow-cancelled /run/pyracast-release-*
  rm -f /broker-image /recovering /recovery-stops /recovery-run /var/lib/pyracast/release-recovery.json
  rm -f /var/lib/pyracast/broker-opened.json /var/lib/pyracast/release-run
  rm -f /candidate-ups /database.rows.* /postgres-stopped /installer-pid /promotion-killed /units-failed
  rm -f /final-start-failed /rows-before /rows-after /held-before /run-before /starting
  seeded_rows >/database.rows
  unset PYRACAST_RELEASE_RUN PYRACAST_RELEASE_TRY RELEASE_AUTOMATIC
  # Modes that model a try of the Release job; the others run the installer as by hand.
  case $MODE in
    light*|killed|killed-before-swap|killed-migration-locked|reboot-preflight-fails|second-try-*|killed-promoted*|units-fail-after-promotion*|stray-tempfail|stray-overtaken|one-off-timeout|orphaned-one-off)
      export PYRACAST_RELEASE_RUN=$release_run PYRACAST_RELEASE_TRY=1
      ;;
    invalid-try)
      export PYRACAST_RELEASE_RUN=$release_run PYRACAST_RELEASE_TRY=0
      ;;
  esac
  if [[ $MODE == second-try-operator-marker ]]; then PYRACAST_RELEASE_TRY=2; fi
  # An operator's abort or restore, completed before this run, withdrew another run's claim.
  if [[ $MODE == second-try-after-stale-withdrawal ]]; then
    printf 'withdrawn %s\n' "$revision-76-1" >/var/lib/pyracast/release-run
  fi
  if [[ $MODE == killed-promoted || $MODE == killed-promoted-retry-first || $MODE == killed-promoted-recovery-fails ]]; then
    export RELEASE_AUTOMATIC=1
  fi
  if [[ $MODE == light* && $MODE != light-dispatch ]]; then export RELEASE_AUTOMATIC=1; fi
  mkdir /units
  # deploy/reset_database.py leaves its session identity in the marker and the site stopped.
  if [[ $MODE == maintenance-* ]]; then printf 'reset-session\n' >/var/lib/pyracast/release-blocked; fi
  if [[ $MODE == maintenance-replaced || $MODE == maintenance-prepared ]]; then
    mkdir -p /var/lib/pyracast/reset
    replaced=false
    if [[ $MODE == maintenance-replaced ]]; then replaced=true; fi
    printf '{"marker": "reset-session", "object": "postgres/reset-archive.dump", "release": "%s", "replaced": %s, "restoring": false}\n' "${old_release##*/}" "$replaced" \
      >"$session"
    cp "$session" /seeded-session.json
  fi
  # The reset helper's uuid marker with the session prepare or reset leaves.
  case $MODE in
    second-try-after-reset|second-try-after-prepare|second-try-operator-marker|killed-promoted-after-reset|units-fail-after-promotion-uuid)
      mkdir -p /var/lib/pyracast/reset
      replaced=true
      if [[ $MODE == second-try-after-prepare || $MODE == second-try-operator-marker ]]; then replaced=false; fi
      printf '%s\n' "$helper_marker" >/var/lib/pyracast/release-blocked
      printf 'reset archive\n' >/var/lib/pyracast/reset/20261118T090000Z-prereset-kept.dump
      cp /database.rows /database.rows.20261118T090000Z-prereset-kept.dump
      printf '{"marker": "%s", "object": "postgres/20261118T090000Z-prereset-kept.dump", "release": "%s", "replaced": %s}\n' \
        "$helper_marker" "${old_release##*/}" "$replaced" >"$session"
      if [[ $MODE == second-try-operator-marker ]]; then printf 'withdrawn\n' >/var/lib/pyracast/release-run; fi
      ;;
  esac
  # An operator's restore was interrupted after it claimed the maintenance.
  if [[ $MODE == interrupted-restore ]]; then
    mkdir -p /var/lib/pyracast/reset
    printf 'reset-session\n' >/var/lib/pyracast/release-blocked
    printf 'restore archive\n' >/var/lib/pyracast/reset/restore-archive.dump
    printf '{"marker": "reset-session", "object": "postgres/restore-archive.dump", "release": "%s", "replaced": true, "restoring": true}\n' "${old_release##*/}" \
      >"$session"
  fi
  mkdir -p "$old_release/deploy" /run/pyracast
  if [[ $MODE == prune ]]; then
    mkdir -p "$older_release/deploy" "/run/pyracast/releases/${older_release##*/}"
    printf 'BACKEND_IMAGE=%s\nWEB_IMAGE=%s\nRABBITMQ_IMAGE=%s\n' "$retired_backend_image" \
      "$web_image" "$retired_rabbitmq_image" >"$older_release/deploy/release.env"
  fi
  # The commits the release contains; only the last mode's production runs one it does not.
  printf '%s\n' "$revision" bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb >/fixture/commits
  if [[ $MODE != older-than-production ]]; then
    basename -a "$old_release" "$older_release" | cut -d- -f1 >>/fixture/commits
  fi
  live=$old_release
  case "$MODE" in
    first-*) live= ;;
    redeploy*|light-dispatch) live=$previous_build ;;
    live-artifact) live=$new_release ;;
  esac
  export RELEASE_SECRETS=/run/pyracast/releases/${new_release##*/}
  export PREVIOUS_SECRETS=/run/pyracast/releases/${live##*/}
  if [[ -n $live ]]; then
    mkdir -p "$live/deploy" "$PREVIOUS_SECRETS"
    printf 'BACKEND_IMAGE=%s\nWEB_IMAGE=%s\nGATEWAY_IMAGE=%s\nPOSTGRES_IMAGE=%s\n' \
      "$rebuilt_backend_image" "$web_image" "$gateway_image" "$postgres_image" >"$live/deploy/release.env"
    # The release $old_release runs another broker image than the candidate, until a release starts
    # that one. In mode recovered both run the same, so the printed recovery may restore.
    live_rabbitmq_image=$rabbitmq_image
    if [[ $live == "$old_release" && $MODE != recovered && $MODE != light* && $MODE != frozen-* ]]; then
      live_rabbitmq_image=$previous_rabbitmq_image
    fi
    printf 'RABBITMQ_IMAGE=%s\n' "$live_rabbitmq_image" >>"$live/deploy/release.env"
    printf '%s\n' "$live_rabbitmq_image" >/broker-image
    cp /fixture/deploy/compose.yaml "$live/deploy/compose.yaml"
    printf 'SITE_ADDRESS=example.com\nACME_EMAIL=ops@example.com\n' >>"$live/deploy/release.env"
    cp "$live/deploy/release.env" /live-release.env
    touch "$live/deploy/runtime_secrets.py"
    ln -s "$live" /opt/pyracast/current
    if [[ $MODE == recovered ]]; then
      # The serving release's real helper: deploy/reset_database.py is unchanged since main.
      cp /source/__init__.py /source/backup.py /source/offsite.py /source/host.py /source/operations_log.py \
        /source/reset_database.py /source/bootstrap.sql "$live/deploy/"
    fi
    if [[ $recovery_modes == *" $MODE "* || $MODE == frozen-* ]]; then
      # The serving release's real recovery; its runtime secrets helper is the python3 mock.
      cp /source/__init__.py /source/backup.py /source/offsite.py /source/host.py /source/operations_log.py \
        /source/reset_database.py /source/release_record.py /source/release_recovery.py /source/frozen.py \
        /source/bootstrap_database.py /source/bootstrap.sql "$live/deploy/"
      printf 'import os\nimport sys\nos.execvp("python3", ["python3", *sys.argv])\n' \
        >"$live/deploy/runtime_secrets.py"
    fi
    printf 'PGUSER=old-runtime\n' >"$PREVIOUS_SECRETS/runtime.env"
    printf 'RABBITMQ_DEFAULT_PASS=old-password\n' >"$PREVIOUS_SECRETS/broker.env"
    printf 'POSTGRES_PASSWORD=old-password\n' >"$PREVIOUS_SECRETS/database.env"
    cp "$PREVIOUS_SECRETS/runtime.env" /role
    if [[ $MODE != maintenance-* && ! -e /var/lib/pyracast/release-blocked ]]; then touch /app-running; fi
    if [[ $MODE == light* || $MODE == frozen-* ]]; then unchanged_support; fi
    if [[ $MODE == frozen-old ]]; then rm "$live/deploy/frozen.py"; fi
    if [[ $MODE == frozen-image ]]; then
      sed -i "s#^POSTGRES_IMAGE=.*#POSTGRES_IMAGE=$rebuilt_postgres_image#" "$live/deploy/release.env"
    fi
    # The no-marker already-live branch runs the live release's own unit installer.
    if [[ $MODE == live-artifact ]]; then cp -a /fixture/deploy/. "$live/deploy/"; fi
  fi
  for unit in "${units[@]}"; do
    if [[ $MODE == redeploy || ($MODE == light* && $MODE != light-units) ]]; then
      cp "/source/systemd/$unit" "/etc/systemd/system/$unit"
    else
      printf 'previous unit\n' >"/etc/systemd/system/$unit"
    fi
  done
  printf 'host-owned unit\n' >/etc/systemd/system/pyracast.service
  images=("$backend_image" "$web_image" "$gateway_image" "$postgres_image" "$rabbitmq_image")
  if [[ $MODE == image ]]; then images[2]=$web_image; fi
  if [[ $MODE == public-broker ]]; then images[4]=$public_broker; fi
  # Every build has new digests; $new_release names those of the serving support images.
  if [[ $MODE == light* && $MODE != light-dispatch ]]; then
    images[2]=$rebuilt_gateway_image images[3]=$rebuilt_postgres_image images[4]=$rebuilt_rabbitmq_image
  fi
  printf '{"PGUSER":"owner","PGPASSWORD":"password"}\n' >/migration.json
  held_files >/held-before
  run_entries >/run-before
  : >/calls
  # The previous release's start passed its look for a marker and is still under way.
  case $MODE in
    light|migration)
      flock /var/lib/pyracast/start.lock bash -c '
        touch /starting
        until [[ -e /var/lib/pyracast/release-blocked ]]; do sleep 0.05; done
        sleep 0.5
        echo "previous start ended" >>/calls' &
      until [[ -e /starting ]]; do sleep 0.05; done
      ;;
  esac
  if run_release >/result 2>&1; then
    result=0
  else
    result=$?
  fi
  if [[ $MODE == frozen-* ]]; then
    case "$MODE" in
      frozen-room|frozen-image|frozen-old)
        [[ $result == 0 && -f /backup-entered && ! -e /var/lib/pyracast/frozen.json ]]
        grep -q pg_restore /calls
        if [[ $MODE == frozen-room ]]; then grep -q -- --allow-copy /calls; else absent --allow-copy; fi
        ;;
      frozen-*)
        absent '--kind prerelease'
        [[ -s /var/lib/pyracast/frozen.json || -s $pending ]]
        case $MODE in
          frozen-copy|frozen-full|frozen-migrate|frozen-twice|frozen-health)
            [[ $result != 0 && -e /var/lib/pyracast/release-blocked ]]
            [[ $(readlink /opt/pyracast/current) == "$old_release" ]]
            seeded_rows | cmp - /before
            run_recovery
            if [[ $MODE == frozen-twice ]]; then
              [[ $recovery_result == 137 && -e /var/lib/pyracast/frozen.json ]]
              touch /retry
              run_recovery
            fi
            [[ $recovery_result == 0 && ! -e /var/lib/pyracast/release-blocked ]]
            [[ $(readlink /opt/pyracast/current) == "$old_release" ]]
            seeded_rows | cmp - /database.rows
            ;;
          *)
            [[ $(readlink /opt/pyracast/current) == "$new_release" ]]
            if [[ $MODE == frozen-worker ]]; then
              [[ $result == 44 && -s $pending ]]
              for _ in 1 2 3; do
                run_recovery
                [[ $recovery_result == 1 ]]
              done
              run_recovery
              grep -q attempts_spent /recovery-run
              revision=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb RELEASE_AUTOMATIC=1 next_run 2
              [[ $result == 0 && -e /backup-entered ]]
              absent --allow-copy
            elif [[ $MODE == frozen-reopened || $MODE == frozen-promote ]]; then
              [[ $result == 137 ]]
              run_recovery
              [[ $recovery_result == 0 ]]
            else
              [[ $result == 0 ]]
            fi
            [[ ! -e /var/lib/pyracast/release-blocked ]]
            if [[ $MODE == frozen-promote ]]; then
              [[ ! -e /fenced ]]
              grep -Fxq migrated /database.rows
            else
              grep -Fxq committed /database.rows
            fi
            seeded_rows | cmp - /before
            [[ -s $pending && ! -e /var/lib/pyracast/frozen.json ]]
            cp /database.rows /rows-before
            run_recovery prove-frozen
            case $MODE in
              frozen-dump|frozen-upload|frozen-restore|frozen-drop)
                [[ $recovery_result != 0 && -s $pending ]]
                if [[ $MODE != frozen-drop ]]; then
                  grep -q pyracast_backup_failed /recovery-run
                  seeded_rows | cmp - /before
                fi
                if [[ $MODE == frozen-upload ]]; then
                  run_recovery prove-frozen
                  [[ $recovery_result == 1 && -s $pending ]]
                  revision=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb RELEASE_AUTOMATIC=1 next_run 2
                  [[ $result == 0 && -e /backup-entered ]]
                  grep -q pg_restore /calls
                  absent --allow-copy
                  rows_kept
                  cp /database.rows /rows-before
                fi
                touch /retry
                run_recovery prove-frozen ;;
            esac
            [[ $recovery_result == 0 && -e /verified ]]
            seeded_rows | cmp - /uploaded
            cmp /rows-before /database.rows ;;
        esac
        [[ ! -e /before && ! -e $pending && ! -e /var/lib/pyracast/frozen.json && ! -e /var/lib/pyracast/reset/frozen.reserve ]]
        ;;
    esac
    echo "Release regression passed: $MODE (status $result)"
    continue
  fi
  case "$MODE" in
    interrupted-restore)
      for automatic in '' 1; do
        RELEASE_AUTOMATIC=$automatic next_run 1
        # The refusal reads only the broker evidence that chooses its next step.
        [[ "$result" == 2 ]]
        if grep -Eqv "$broker_reads" /calls; then exit 1; fi
        grep -Fq 'An interrupted restore holds this maintenance; a release now would start on a partly restored database.' /result
        grep -Fq "Run $tool restore --confirm postgres/restore-archive.dump again first." /result
        grep -Fxq reset-session /var/lib/pyracast/release-blocked
        grep -Fxq 'restore archive' /var/lib/pyracast/reset/restore-archive.dump
        grep -Fq '"restoring": true' "$session"
        [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
        run_entries | cmp - /run-before
      done
      continue
      ;;
    invalid-try)
      for PYRACAST_RELEASE_TRY in 0 01 1x ''; do
        next_run 1
        [[ "$result" == 2 && ! -s /calls ]]
        grep -Fxq 'Invalid release try; expected a positive whole number.' /result
        held_files | cmp - /held-before
        run_entries | cmp - /run-before
      done
      continue
      ;;
    older-than-production)
      [[ "$result" == 4 && ! -s /calls ]]
      serving=$(basename "$old_release" | cut -d- -f1)
      grep -Fxq "Production runs $serving, which this release does not contain; nothing was changed." /result
      held_files | cmp - /held-before
      run_entries | cmp - /run-before
      continue
      ;;
    light-young-backup|light-earlier-boot|light-backup-before-migration)
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq "$LIGHT" /result
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      maintenance_ended
      no_prerelease_files
      if [[ $MODE == light-young-backup ]]; then
        grep -Fxq 'no dump: a recent backup stands' /calls
      else
        absent '^no dump: '
      fi
      continue
      ;;
    light-migration-young-backup)
      # A recent backup spares no release that changes the database its own dump of the closed site.
      grep -Fxq 'Full release: a migration is due.' /result
      [[ "$result" == 0 && "$(grep -c ' --kind prerelease$' /calls)" == 1 ]]
      absent '--unless-verified-within'
      continue
      ;;
    light)
      [[ "$result" == 0 ]]
      start_ended_first
      grep -Fxq "$LIGHT" /result
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" && ! -e /var/lib/pyracast/release-blocked ]]
      [[ ! -e "$RELEASE_SECRETS/migration.env" && ! -e /migration.json ]]
      maintenance_ended
      for kept in "GATEWAY_IMAGE=$gateway_image" "POSTGRES_IMAGE=$postgres_image" "RABBITMQ_IMAGE=$rabbitmq_image"; do
        grep -Fxq "$kept" "$new_release/deploy/release.env"
      done
      units_installed
      absent daemon-reload
      # From the marker on no call names a support service, the migration or a recovery point.
      sed '1,/^sync -f \/var\/lib\/pyracast\/release-blocked$/d' /calls >/after-marker
      if grep -Ew 'postgres|rabbitmq|gateway|migrate|bootstrap_database.py|opening-broker|record|serving' /after-marker; then exit 1; fi
      [[ "$(grep -c ' --kind prerelease ' /calls)" == 1 ]]
      [[ "$(grep -c ' run --rm ' /calls)" == 2 ]]
      awk '
        /bootstrap_database\.py converge / { converged=NR }
        / migrate python -c .*check_release/ { if (!converged) exit 1; checked=NR }
        /bootstrap_database\.py runtime-current / { if (!checked) exit 1; opened=NR }
        / --kind prerelease --unless-verified-within 3600$/ { if (!opened) exit 1; dumped=NR }
        /^sync -f \/var\/lib\/pyracast\/release-blocked$/ { if (!dumped) exit 1; marked=NR }
        / up -d --no-deps --wait --wait-timeout 180 maintenance$/ { if (!marked) exit 1; notice=NR }
        / stop -t 660 background links$/ { if (!notice) exit 1; background=NR }
        / stop -t 660 worker$/ { if (!background) exit 1; jobs=NR }
        / stop -t 660 dispatcher notifications$/ { if (!jobs) exit 1; mail=NR }
        / run --rm --no-deps dispatcher pyracast publish_market_rules$/ { if (!mail) exit 1; rates=NR }
        / up -d --no-deps --wait --wait-timeout 180 api web$/ { if (!rates) exit 1; site=NR }
        /^curl / { if (!site) exit 1; ready=NR }
        / up -d --no-deps --wait --wait-timeout 180 worker notifications$/ { if (!ready) exit 1; workers=NR }
        /^sync -f \/opt\/pyracast$/ { if (!workers) exit 1; promoted=NR }
        / up -d --no-deps --wait --wait-timeout 180 dispatcher background links$/ { if (!promoted) exit 1; publishing=NR }
        /^systemctl start pyracast.service$/ { if (!publishing) exit 1; finished=NR }
        END { if (!finished) exit 1 }
      ' /calls
      [[ "$(grep -c ' up ' /calls)" == 4 ]]
      continue
      ;;
    light-preflight|light-release-check|light-backup)
      # Refused with the site open: nothing stopped or started, and the dump left nothing behind.
      case $MODE in
        light-preflight) [[ "$result" == 41 ]] ;;
        light-release-check) [[ "$result" == 1 ]] ;;
        light-backup) [[ "$result" == 45 ]] ;;
      esac
      if [[ $MODE != light-backup ]]; then absent backup.py; fi
      if [[ $MODE == light-release-check ]]; then grep -Fq "Release $revision refused before maintenance: the preflight exited 1;" /result; fi
      if grep -Eq '^(Light|Full) release: ' /result; then exit 1; fi
      previous_serves
      no_prerelease_files
      [[ -e /app-running && ! -e /migration.json && ! -e "$RELEASE_SECRETS/migration.env" ]]
      absent ' stop '
      absent ' up '
      absent 'switch-runtime'
      continue
      ;;
    light-killed-dump)
      [[ "$result" == 137 && -e /app-running ]]
      previous_serves
      PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq "$LIGHT" /result
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      maintenance_ended
      continue
      ;;
    light-migration-fails)
      # The recovery point predates any migration writes.
      absent 'stop -t 30 web$'
      cmp /source/notice.yml /var/lib/pyracast/gateway-maintenance/notice.yml
      [[ "$result" == 43 && -f /var/lib/pyracast/release-blocked ]]
      grep -Fxq 'Full release: a migration is due.' /result
      [[ "$(grep -c ' --kind prerelease' /calls)" == 1 ]]
      session_names postgres/fixture-prerelease-1.dump quiet
      recovery_point_kept 1
      grep -Fq "$tool restore --confirm postgres/fixture-prerelease-1.dump" /result
      continue
      ;;
    light-unready|light-worker-unhealthy)
      if [[ $MODE == light-unready ]]; then [[ "$result" == 22 ]]; else [[ "$result" == 44 ]]; fi
      grep -Fxq "$LIGHT" /result
      grep -Fq "Release $revision failed before migrate; the previous release $old_release serves again" /result
      previous_serves
      [[ -e /app-running ]]
      no_prerelease_files
      absent ' up .* dispatcher background links$'
      absent ' run --rm --no-deps migrate$'
      absent daemon-reload
      continue
      ;;
    light-killed|light-killed-promoted)
      [[ "$result" == 137 && -f /var/lib/pyracast/release-blocked && ! -e "$session" ]]
      [[ ! -e "$RELEASE_SECRETS/migration.env" ]]
      grep -Fxq "$LIGHT" /result
      # A power loss empties /run; the host then recovers without an operator.
      rm -rf /run/pyracast
      run_recovery
      [[ "$recovery_result" == 0 ]]
      grep -Fq '"recovery": "database_unchanged"' /recovery-run
      grep -Fxq 'systemctl start pyracast.service' /calls
      if [[ $MODE == light-killed ]]; then
        previous_serves
        continue
      fi
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq "Release recovery: release ${new_release##*/} serves again on its unchanged database; the marker is removed." /recovery-run
      # The second try keeps the same images, so it finds its own release and only checks it.
      PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 0 ]]
      grep -Fxq "$already_live" /result
      only_waited_for_health
      continue
      ;;
    light-retry)
      [[ "$result" == 137 && -f /var/lib/pyracast/release-blocked ]]
      PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq 'Full release: a maintenance was already open.' /result
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      grep -q ' run --rm --no-deps migrate$' /calls
      continue
      ;;
    stray-tempfail|stray-overtaken)
      [[ "$result" == 1 && -f /var/lib/pyracast/release-blocked ]]
      grep -Fq 'Release failed during maintenance.' /result
      continue
      ;;
    killed-before-swap)
      [[ "$result" == 137 && -f /var/lib/pyracast/release-blocked ]]
      [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
      seeded_rows written-by-candidate-1-1 | cmp - /database.rows
      if cmp -s /database.rows /database.rows.fixture-prerelease-1.dump; then exit 1; fi
      forward_after_reboot
      continue
      ;;
    killed-migration-locked|reboot-preflight-fails)
      [[ "$result" == 137 && -f /migration-entered ]]
      if [[ $MODE == reboot-preflight-fails ]]; then
        rm -rf /run/pyracast
        touch /postgres-stopped
      fi
      held_files >/held-before
      RELEASE_AUTOMATIC=1 PYRACAST_RELEASE_TRY=2 next_run 2
      held_files | cmp - /held-before
      if grep -Fq 'Release failed during maintenance' /result; then exit 1; fi
      no_rewind
      if [[ $MODE == killed-migration-locked ]]; then
        [[ "$result" == 1 ]]
        grep -Fq 'Another Pyracast migration is running. Retry after it completes.' /result
        absent backup.py
      else
        [[ "$result" == 56 ]]
        grep -q ' up -d --no-recreate --wait --wait-timeout 180 postgres$' /calls
      fi
      continue
      ;;
    second-try-after-reset|second-try-after-prepare)
      [[ "$result" == 137 ]]
      grep -Fxq "$release_run" /var/lib/pyracast/release-run
      if [[ $MODE == second-try-after-prepare ]]; then
        [[ -f /backup-entered ]]
        grep -Fq '"replaced": false' "$session"
      else
        [[ -f /migration-entered ]]
      fi
      rm -rf /run/pyracast
      PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked && ! -e "$session" ]]
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      [[ -f /var/lib/pyracast/reset/20261118T090000Z-prereset-kept.dump ]]
      continue
      ;;
    second-try-after-restore)
      [[ "$result" == 137 && -f /migration-entered ]]
      # A completed restore withdraws this run's claim and removes the marker and the session.
      printf 'withdrawn %s\n' "$release_run" >/var/lib/pyracast/release-run
      rm -f /var/lib/pyracast/release-blocked "$session"
      rm -rf /run/pyracast
      run_entries >/run-before
      PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 2 && ! -s /calls ]]
      grep -Fxq "$retry_refused" /result
      [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
      run_entries | cmp - /run-before
      continue
      ;;
    second-try-after-stale-withdrawal)
      [[ "$result" == 75 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq 'Timed out waiting for another release, backup or watchdog operation; the site was not touched.' /result
      grep -Fxq "withdrawn $revision-76-1" /var/lib/pyracast/release-run
      RELEASE_AUTOMATIC=1 PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq "$release_run" /var/lib/pyracast/release-run
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      continue
      ;;
    second-try-operator-marker)
      [[ "$result" == 2 && ! -s /calls ]]
      grep -Fxq "$retry_refused" /result
      held_files | cmp - /held-before
      run_entries | cmp - /run-before
      # The same marker admits a first try, as any release after prepare.
      PYRACAST_RELEASE_RUN=$revision-78-1 PYRACAST_RELEASE_TRY=1 next_run 2
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      continue
      ;;
    held-then-rebooted)
      [[ "$result" == 43 && -f /var/lib/pyracast/release-blocked ]]
      held_files >/held-before
      for try in 1 2; do
        if [[ $try == 2 ]]; then rm -rf /run/pyracast; fi
        run_entries >/run-before
        RELEASE_AUTOMATIC=1 PYRACAST_RELEASE_RUN=$release_run PYRACAST_RELEASE_TRY=$try next_run 2
        [[ "$result" == 3 && ! -s /calls ]]
        grep -Fxq "Release $revision was not installed: production is blocked by an earlier release or a reset session (/var/lib/pyracast/release-blocked). Nothing was changed. Recover it as the release log of that attempt says, then dispatch Release or re-run this run." /result
        held_files | cmp - /held-before
        run_entries | cmp - /run-before
      done
      continue
      ;;
    killed-promoted|killed-promoted-retry-first|killed-promoted-recovery-fails)
      [[ "$result" == 137 && -f /var/lib/pyracast/release-blocked ]]
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      if grep -Fq 'is serving' /result; then exit 1; fi
      seeded_rows written-by-candidate-1-1 | cmp - /database.rows
      cp /database.rows /rows-before
      rm -rf /run/pyracast
      if [[ $MODE == killed-promoted ]]; then
        run_recovery
        [[ "$recovery_result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
        grep -Fq '"recovery": "promoted"' /recovery-run
        units_installed
        grep -Fxq 'systemctl start pyracast.service' /calls
        cp /database.rows /rows-after
      fi
      RELEASE_AUTOMATIC=1 PYRACAST_RELEASE_TRY=2 next_run 2
      if [[ $MODE == killed-promoted-recovery-fails ]]; then
        [[ "$result" == 2 && -f /var/lib/pyracast/release-blocked ]]
        grep -Fxq "Release $revision with these images is already live, but the site is still in maintenance and the host did not finish it; see 'A release that fails during maintenance' in the deployment guide." /result
        continue
      fi
      [[ "$result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fxq "$already_live" /result
      grep -Fxq 'systemctl start pyracast.service' /calls
      if cmp -s /database.rows /database.rows.fixture-prerelease-1.dump; then exit 1; fi
      rows_kept
      if [[ $MODE == killed-promoted ]]; then rows_added_only; fi
      no_rewind
      continue
      ;;
    killed-promoted-after-reset)
      [[ "$result" == 137 && -f /var/lib/pyracast/release-blocked ]]
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      grep -Fxq "$release_run" /var/lib/pyracast/release-run
      rm -rf /run/pyracast
      touch /postgres-stopped
      held_files >/held-before
      PYRACAST_RELEASE_TRY=2 next_run 2
      [[ "$result" == 2 ]]
      grep -Fxq "Release $revision with these images is already live, but the site is still in maintenance and the host did not finish it; see 'A release that fails during maintenance' in the deployment guide." /result
      held_files | cmp - /held-before
      absent ' up '
      absent 'enable --now'
      absent 'systemctl start'
      continue
      ;;
    units-fail-after-promotion|units-fail-after-promotion-uuid)
      [[ "$result" == 1 && -f /var/lib/pyracast/release-blocked ]]
      [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
      if [[ $MODE == units-fail-after-promotion-uuid ]]; then
        grep -Fxq "Release $revision is serving, but a step after promotion failed; the maintenance is an operator's, so finish it as 'A release that fails during maintenance' says ('current' moved)." /result
        if grep -Fq "$host_finishes" /result; then exit 1; fi
        continue
      fi
      grep -Fxq "$host_finishes" /result
      run_recovery
      [[ "$recovery_result" == 0 && ! -e /var/lib/pyracast/release-blocked ]]
      grep -Fq '"recovery": "promoted"' /recovery-run
      units_installed
      continue
      ;;
    finished-unacknowledged|finished-unacknowledged-unready)
      [[ "$result" == 0 ]]
      rm /var/lib/pyracast/gateway-maintenance/routes.yml
      next_run 2
      if [[ $MODE == finished-unacknowledged-unready ]]; then
        [[ "$result" == 1 ]]
        grep -Fxq "Release $revision with these images is already live, but the readiness probe failed; see the line above." /result
        continue
      fi
      [[ "$result" == 0 ]]
      grep -Fxq "$already_live" /result
      grep -Fxq 'systemctl enable --now pyracast-backup.timer pyracast-content.timer pyracast-frozen.timer pyracast-rehearsal.timer pyracast-release-recovery.timer pyracast-watchdog.timer' /calls
      [[ "$(grep -n '^systemctl reset-failed pyracast.service$' /calls | cut -d: -f1)" -lt "$(grep -n '^systemctl start pyracast.service$' /calls | cut -d: -f1)" ]]
      grep -q '^curl .*https://example.com:8443/health/ready/' /calls
      only_waited_for_health
      continue
      ;;
    killed-recovery-cleanup)
      [[ "$result" == 137 && -f /var/lib/pyracast/release-blocked ]]
      rm -rf /run/pyracast
      touch /recovering
      for _ in 1 2; do
        run_recovery
        [[ "$recovery_result" == 1 ]]
        grep -Fq 'Release recovery: start_failed. The host retries;' /recovery-run
      done
      run_recovery
      [[ "$recovery_result" == 137 && -f /var/lib/pyracast/release-blocked ]]
      run_recovery
      [[ "$recovery_result" == 0 && -f /var/lib/pyracast/release-blocked ]]
      grep -q ' stop -t 660 dispatcher$' /calls
      grep -q ' stop -t 660 worker background links notifications$' /calls
      grep -q ' stop -t 30 web$' /calls
      grep -q ' stop -t 100 api$' /calls
      absent ' up '
      grep -Fq 'Release recovery: attempts_spent.' /recovery-run
      continue
      ;;
    resume-after-broker-failed)
      [[ "$result" == 1 && -f /var/lib/pyracast/release-blocked && ! -e "$session" ]]
      grep -Fxq "$previous_rabbitmq_image" /broker-image
      broker_opened_by_candidate
      release_printed
      run_recovery
      [[ "$recovery_result" == 0 && -f /var/lib/pyracast/release-blocked ]]
      absent ' up '
      grep -Fq 'Release recovery: support_changed.' /recovery-run
      continue
      ;;
    mixed-handoff)
      [[ "$result" == 137 && -f /migration-entered ]]
      session_names postgres/fixture-prerelease-1.dump quiet
      # The session as a newer installer writes it, with fields this release does not declare.
      /usr/local/bin/python3 - "$session" "${new_release##*/}" <<'PY'
import json
import sys
from pathlib import Path
path = Path(sys.argv[1])
path.write_text(json.dumps(json.loads(path.read_text()) | {'target': sys.argv[2], 'later': {'field': 1}}))
PY
      rm -rf /run/pyracast
      run_recovery
      [[ "$recovery_result" == 0 && -f /var/lib/pyracast/release-blocked ]]
      absent ' up '
      grep -Fq 'Release recovery: migration_may_have_started.' /recovery-run
      if grep -Fq unreadable /recovery-run; then exit 1; fi
      continue
      ;;
  esac
  if [[ $MODE == retry-* ]]; then
    # The first run failed in migrate; a second release runs in the same maintenance.
    [[ "$result" == 43 ]]
    session_names postgres/fixture-prerelease-1.dump quiet
    cp "$session" /first-session.json
    marker_records
    cp /var/lib/pyracast/release-blocked /first-marker
    touch -d @946684800 /var/lib/pyracast/release-blocked
    if [[ $MODE == retry-held ]]; then
      # An automatic release never installs while production is blocked, and changes nothing.
      revision=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb RELEASE_AUTOMATIC=1 next_run 2
      [[ "$result" == 3 ]]
      grep -Fxq 'Release bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb was not installed: production is blocked by an earlier release or a reset session (/var/lib/pyracast/release-blocked). Nothing was changed. Recover it as the release log of that attempt says, then dispatch Release or re-run this run.' /result
      cmp /first-session.json "$session"
      cmp /first-marker /var/lib/pyracast/release-blocked
      [[ "$(stat -c %Y /var/lib/pyracast/release-blocked)" == 946684800 ]]
      [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
      [[ ! -e /migration-entered && ! -e /backup-entered && ! -s /calls ]]
      printf '%s\n' "$release_run" >/var/lib/pyracast/release-run
      revision=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb RELEASE_AUTOMATIC=1 \
        PYRACAST_RELEASE_RUN=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-79-1 PYRACAST_RELEASE_TRY=1 next_run 2
      [[ "$result" == 3 && ! -s /calls ]]
      grep -Fxq "$release_run" /var/lib/pyracast/release-run
    fi
    next_run 2
  elif [[ $MODE == recovered ]]; then
    # A release fails in migrate and the printed restore brings the data back from the archive
    # kept on the host; the container has no network, so no bucket download is possible.
    [[ "$result" == 43 ]]
    recovery_point_kept 1
    recover 'restore --confirm postgres/fixture-prerelease-1.dump'
    grep -Fq 'postgres/fixture-prerelease-1.dump is restored and the previous release serves again' /recovered
    recovery_point_kept 1
    next_run 2
    [[ "$result" == 45 ]]
    # The restore removed the first block's marker; this attempt began a new block.
    marker_records
    no_prerelease_files
    recover abort
    grep -Fq 'The previous release serves again and the marker is removed.' /recovered
    printf 'reset archive\n' >/var/lib/pyracast/reset/20261118T090000Z-prereset-kept.dump
    next_run 3
    [[ -f /var/lib/pyracast/reset/20261118T090000Z-prereset-kept.dump ]]
  fi
  [[ ! -e /switched-while-running ]]
  if [[ $MODE == lock-timeout || $MODE == lock-error || $MODE == one-off-timeout || $MODE == orphaned-one-off ]]; then
    case $MODE in
      lock-timeout)
        [[ "$result" == 75 ]]
        grep -Fxq 'Timed out waiting for another release, backup or watchdog operation; the site was not touched.' /result
        ;;
      lock-error)
        [[ "$result" == 1 ]]
        grep -Fxq 'The release lock could not be taken; the site was not touched.' /result
        ;;
      one-off-timeout)
        [[ "$result" == 75 ]]
        grep -Fxq 'Timed out waiting for a one-off container to end; the site was not touched.' /result
        ;;
      orphaned-one-off)
        [[ "$result" == 2 ]]
        grep -Fxq 'An api one-off container still runs: pyracast-api-run-0123456789ab. Let it end or stop it, then release again; the site was not touched.' /result
        ;;
    esac
    [[ ! -e /var/lib/pyracast/release-blocked ]]
    # A try of a Release run refused here leaves only its claim, which a retry or the next run takes.
    case $MODE in
      one-off-timeout | orphaned-one-off) grep -Fxq "$release_run" /var/lib/pyracast/release-run ;;
    esac
    [[ -f /migration.json ]]
    # Only the running one-off's docker client, the run's claim, or the installer's look for one-offs.
    claimed=$'sync -f /var/lib/pyracast/release-run\nsync -f /var/lib/pyracast'
    case $MODE in
      one-off-timeout) [[ "$(cat /calls)" == $'docker compose --env-file /source/release.env -f /source/compose.yaml -f /source/compose.one-off.yaml run --rm --no-deps -T api pyracast hold\n'"$claimed" ]] ;;
      orphaned-one-off) [[ "$(cat /calls)" == "$claimed"$'\n'"docker $ONE_OFF_SCAN" ]] ;;
      *) [[ ! -s /calls ]] ;;
    esac
    [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
  elif [[ $MODE == image || $MODE == public-broker ]]; then
    [[ "$result" == 2 ]]
    refused=gateway
    if [[ $MODE == public-broker ]]; then refused=rabbitmq; fi
    grep -Fxq "Invalid $refused image reference; expected an Artifact Registry digest." /result
    [[ ! -s /calls ]]
    [[ $(ls /opt/pyracast/releases) == "${old_release##*/}" ]]
  elif [[ $MODE == killed || $MODE == killed-backup ]]; then
    [[ "$result" == 137 ]]
    if [[ $MODE == killed ]]; then
      [[ -f /migration-entered ]]
      # The session names this run's dump before migrate starts.
      session_names postgres/fixture-prerelease-1.dump quiet
      recovery_point_kept 1
      # The candidate's broker opened the broker data, so no helper command is printed.
      /usr/local/bin/python3 "$new_release/deploy/release_recovery.py" /etc/pyracast/host.json advice >/recovery
      release_printed /recovery
    else
      [[ -f /backup-entered ]]
      [[ ! -e /support-changed ]]
      [[ ! -e "$session" ]]
    fi
    [[ -f /var/lib/pyracast/release-blocked ]]
    [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
    # The switch preceded the kill; the serving release's own staged files are still the earlier ones.
    cmp /role "$RELEASE_SECRETS/runtime.env"
    grep -Fxq 'PGUSER=old-runtime' "$PREVIOUS_SECRETS/runtime.env"
    # SIGKILL bypasses EXIT cleanup, so safety must already be durable before migration.
    [[ -f /migration.json ]]
    [[ -f "$RELEASE_SECRETS/migration.env" ]]
    if [[ $MODE == killed ]]; then
      opened=$(grep -n "^python3 $new_release/deploy/release_recovery.py /etc/pyracast/host.json opening-broker $rabbitmq_image$" /calls | cut -d: -f1)
      broker=$(grep -n "$new_release/deploy/compose.yaml up -d rabbitmq$" /calls | cut -d: -f1)
      [[ -n $opened && -n $broker && $opened -lt $broker ]]
      broker_opened_by_candidate
    fi
    # A reboot empties /run; the host's recovery then assesses the maintenance by itself.
    marker=$(cat /var/lib/pyracast/release-blocked)
    rm -rf /run/pyracast
    run_recovery
    [[ "$recovery_result" == 0 ]]
    if [[ $MODE == killed ]]; then
      [[ "$(cat /var/lib/pyracast/release-blocked)" == "$marker" ]]
      absent ' up '
      grep -Fq 'Release recovery: migration_may_have_started.' /recovery-run
      # The kill came before the candidate's first full start: the rows are the first try's dump.
      cmp /database.rows /database.rows.fixture-prerelease-1.dump
      forward_after_reboot
    else
      [[ ! -e /var/lib/pyracast/release-blocked ]]
      [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
      grep -Fxq 'PGUSER=new-runtime' "$PREVIOUS_SECRETS/runtime.env"
      cmp /role "$PREVIOUS_SECRETS/runtime.env"
      grep -q "^docker compose --env-file /opt/pyracast/current/deploy/release.env -f /opt/pyracast/current/deploy/compose.yaml up --detach --wait --wait-timeout 180$" /calls
      grep -Fxq 'systemctl start pyracast.service' /calls
      grep -Fxq "Release recovery: release ${old_release##*/} serves again on its unchanged database; the marker is removed." /recovery-run
      run_recovery
      [[ "$recovery_result" == 0 && ! -s /calls ]]
    fi
  else
    [[ ! -e /migration.json ]]
    [[ ! -e "$RELEASE_SECRETS/migration.env" ]]
    [[ ! -e /run/pyracast/migration.env ]]
    case "$MODE" in
      live-artifact)
        [[ "$result" == 0 ]]
        grep -Fxq "$already_live" /result
        grep -Fxq 'systemctl start pyracast.service' /calls
        only_waited_for_health
        [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
        cmp /live-release.env "$new_release/deploy/release.env"
        [[ ! -e /var/lib/pyracast/release-blocked ]]
        ;;
      low-disk|preflight|release-check|secrets|units-invalid|metadata|postgres-major|redeploy-preflight)
        case "$MODE" in
          low-disk) [[ "$result" == 53 ]] ;;
          preflight|redeploy-preflight) [[ "$result" == 41 ]] ;;
          metadata) [[ "$result" == 55 ]] ;;
          release-check)
            [[ "$result" == 1 ]]
            grep -Fq 'unknown Pyracast migrations' /result
            grep -Fq "Release $revision refused before maintenance: the preflight exited 1;" /result
            ;;
          postgres-major)
            [[ "$result" == 2 ]]
            grep -Fq 'but the database runs on 8.4; its data must be carried over first.' /result
            absent 'bootstrap_database.py'
            ;;
          secrets) [[ "$result" == 52 ]] ;;
          units-invalid) [[ "$result" == 54 ]] ;;
        esac
        [[ "$(readlink /opt/pyracast/current)" == "$live" ]]
        cmp /live-release.env "$live/deploy/release.env"
        [[ "$new_release" != "$live" ]]
        [[ ! -e /var/lib/pyracast/release-blocked ]]
        grep -Fxq "POSTGRES_IMAGE=$postgres_image" "$new_release/deploy/release.env"
        grep -Fxq "RABBITMQ_IMAGE=$rabbitmq_image" "$new_release/deploy/release.env"
        # Nothing the serving release reads changed: its staged files, the role's password, its containers.
        grep -Fxq 'PGUSER=old-runtime' "$PREVIOUS_SECRETS/runtime.env"
        grep -Fxq 'RABBITMQ_DEFAULT_PASS=old-password' "$PREVIOUS_SECRETS/broker.env"
        grep -Fxq 'POSTGRES_PASSWORD=old-password' "$PREVIOUS_SECRETS/database.env"
        cmp /role "$PREVIOUS_SECRETS/runtime.env"
        [[ -e /app-running ]]
        [[ ! -e /backup-entered ]]
        absent ' stop '
        absent '--kind prerelease'
        absent 'current/deploy/'
        absent 'switch-runtime'
        units_untouched
        ;;
      drain|backup|record-invalid|support-postgres|support-rabbit|origin-pull-edge|origin-pull-challenge)
        case "$MODE" in
          drain) [[ "$result" == 47 ]] ;;
          backup) [[ "$result" == 45 ]] ;;
          support-postgres) [[ "$result" == 46 ]] ;;
          support-rabbit) [[ "$result" == 42 ]] ;;
          record-invalid|origin-pull-edge) [[ "$result" == 1 ]] ;;
          origin-pull-challenge) [[ "$result" == 3 ]] ;;
        esac
        if [[ $MODE == origin-pull-* ]]; then
          gated=$(grep -n "^python3 $new_release/deploy/edge_gate.py example.com ${new_release##*/}$" /calls | cut -d: -f1)
          edge=$(grep -n "$new_release/deploy/compose.yaml up -d --no-deps --wait --wait-timeout 180 maintenance gateway$" /calls | head -n 1 | cut -d: -f1)
          [[ "$gated" -gt "$edge" ]]
          [[ "$gated" -lt "$(grep -n 'switch-runtime' /calls | cut -d: -f1)" ]]
          absent '--kind prerelease'
        fi
        [[ ! -e /var/lib/pyracast/release-blocked ]]
        [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
        # The previous release runs as a service start would run it: host.json's secret, which the
        # runtime role's password matches.
        grep -Fxq 'PGUSER=new-runtime' /resumed-with
        cmp /role "$PREVIOUS_SECRETS/runtime.env"
        cmp /role "$RELEASE_SECRETS/runtime.env"
        [[ "$(grep -c 'switch-runtime' /calls)" == 1 ]]
        stopped=$(grep -n ' stop -t 100 api$' /calls | tail -n 1 | cut -d: -f1)
        rendered=$(grep -n 'current/deploy/runtime_secrets.py /etc/pyracast/host.json$' /calls | cut -d: -f1)
        resumed=$(grep -n 'current/deploy/compose.yaml up -d --wait --wait-timeout 180$' /calls | cut -d: -f1)
        [[ "$stopped" -lt "$rendered" ]]
        [[ "$rendered" -lt "$resumed" ]]
        # A dump the session calls quiet stops being so before the previous release serves again.
        cleared=$(grep -n "^python3 $new_release/deploy/release_record.py /etc/pyracast/host.json serving$" /calls | tail -n 1 | cut -d: -f1)
        [[ -n "$cleared" && "$cleared" -lt "$rendered" ]]
        [[ "$(grep -n '^curl ' /calls | tail -n 1 | cut -d: -f1)" -gt "$resumed" ]]
        # The previous release serves again from its own files, with its own broker image, also after
        # this release's broker started.
        cmp /live-release.env /opt/pyracast/current/deploy/release.env
        grep -Fxq "$previous_rabbitmq_image" /broker-image
        if [[ $MODE == record-invalid ]]; then
          broker=$(grep -n "$new_release/deploy/compose.yaml up -d rabbitmq$" /calls | cut -d: -f1)
          [[ -n "$broker" && "$broker" -lt "$resumed" ]]
        fi
        if grep -q 'reset_database.py' /result; then exit 1; fi
        absent ' run --rm --no-deps migrate$'
        absent 'release_state.py'
        [[ ! -e "$session" ]]
        no_prerelease_files
        [[ ! -e /record-injected ]]
        if grep -Fq 'record-injected' /result; then exit 1; fi
        units_untouched
        ;;
      first-backup|resume-failed|resume-unready|stop-failed|switch|maintenance-backup|maintenance-record-invalid|migration|maintenance-migration|maintenance-replaced|maintenance-prepared|health|tls|response|retry-*|first-origin-pull-edge)
        case "$MODE" in
          first-backup|resume-failed|maintenance-backup|retry-backup) [[ "$result" == 45 ]] ;;
          first-origin-pull-edge)
            [[ "$result" == 1 ]]
            gated=$(grep -n "^python3 $new_release/deploy/edge_gate.py example.com ${new_release##*/}$" /calls | cut -d: -f1)
            [[ "$gated" -gt "$(grep -n '^curl ' /calls | tail -n 1 | cut -d: -f1)" ]]
            ;;
          maintenance-record-invalid)
            [[ "$result" == 1 ]]
            [[ ! -e /record-injected ]]
            if grep -Fq 'record-injected' /result; then exit 1; fi
            ;;
          resume-unready) [[ "$result" == 42 ]] ;;
          stop-failed) [[ "$result" == 47 ]] ;;
          switch) [[ "$result" == 59 ]] ;;
          migration)
            [[ "$result" == 43 ]]
            start_ended_first
            ;;
          maintenance-migration|maintenance-replaced|maintenance-prepared|retry-migration|retry-held) [[ "$result" == 43 ]] ;;
          health) [[ "$result" == 44 ]] ;;
          tls) [[ "$result" == 60 ]] ;;
          response) [[ "$result" == 1 ]] ;;
        esac
        [[ -f /var/lib/pyracast/release-blocked ]]
        [[ ! -e /app-running ]]
        # The recovery is the one the session of this maintenance gives; exactly one is printed.
        case "$MODE" in
          first-*)
            grep -Fq 'No release served before this one' /result
            if grep -q 'reset_database.py' /result; then exit 1; fi
            ;;
          maintenance-replaced)
            # A session already marked replaced keeps its fields and gains the release it guards.
            /usr/local/bin/python3 - /seeded-session.json "$session" "${new_release##*/}" <<'PY'
import json
import sys
from pathlib import Path
seeded = json.loads(Path(sys.argv[1]).read_text())
del seeded['restoring']
assert json.loads(Path(sys.argv[2]).read_text()) == seeded | {'target': sys.argv[3]}
PY
            release_printed
            no_prerelease_files
            ;;
          maintenance-prepared)
            # The seeded session never claimed a quiet dump, and the installer adds no such claim.
            session_names postgres/reset-archive.dump unproven
            release_printed
            no_prerelease_files
            ;;
          migration|maintenance-migration|health|tls|response|retry-*)
            # Only a dump no application served after catches up; the installer clears that before serving.
            if [[ $MODE =~ ^(health|tls|response)$ ]]; then
              session_names postgres/fixture-prerelease-1.dump unproven
              served=$(grep -n "^python3 $new_release/deploy/release_record.py /etc/pyracast/host.json serving$" /calls | cut -d: -f1)
              started=$(grep -n "$new_release/deploy/compose.yaml up -d --wait --wait-timeout 180 --scale background=0 --scale links=0$" /calls | head -n 1 | cut -d: -f1)
              [[ -n $served && -n $started && $served -lt $started ]]
            else
              session_names postgres/fixture-prerelease-1.dump quiet
            fi
            release_printed
            recovery_point_kept 1
            [[ ! -e /var/lib/pyracast/reset/fixture-prerelease-2.dump ]]
            ;;
          resume-unready|maintenance-record-invalid)
            [[ ! -e "$session" ]]
            release_printed
            no_prerelease_files
            ;;
          *)
            [[ ! -e "$session" ]]
            grep -Fxq "The database is unchanged in this maintenance. Recover with: $tool abort" /result
            [[ "$(grep -c 'reset_database.py' /result)" == 1 ]]
            no_prerelease_files
            ;;
        esac
        if [[ $MODE == retry-* ]]; then
          # The second run kept the first run's recovery point; the helper refuses the second dump.
          cmp /first-session.json "$session"
          # It also kept the first run's record and file time, so the block counts from its start.
          cmp /first-marker /var/lib/pyracast/release-blocked
          [[ "$(stat -c %Y /var/lib/pyracast/release-blocked)" == 946684800 ]]
          refused=0
          /usr/local/bin/python3 "$new_release/deploy/reset_database.py" /etc/pyracast/host.json \
            restore --confirm postgres/fixture-prerelease-2.dump 2>/refused || refused=$?
          [[ "$refused" == 2 ]]
          # The candidate's broker opened the data, so the refusal names a release, not the restore.
          grep -Fq "only postgres/fixture-prerelease-1.dump holds the data" /refused
          release_printed /refused
          cmp /first-session.json "$session"
        fi
        case "$MODE" in
          stop-failed|switch)
            # A failed stop leaves the password alone; a failed switch leaves it as it was.
            grep -Fxq 'PGUSER=old-runtime' /role
            grep -Fxq 'PGUSER=old-runtime' "$PREVIOUS_SECRETS/runtime.env"
            if [[ $MODE == stop-failed ]]; then absent 'switch-runtime'; fi
            ;;
          *) cmp /role "$RELEASE_SECRETS/runtime.env" ;;
        esac
        case "$MODE" in
          resume-failed|resume-unready)
            grep -q 'current/deploy/compose.yaml up -d --wait --wait-timeout 180$' /calls
            cmp /role "$PREVIOUS_SECRETS/runtime.env"
            ;;
          *)
            absent 'current/deploy/compose.yaml up -d --wait'
            absent 'current/deploy/runtime_secrets.py'
            ;;
        esac
        grep -q "$new_release/deploy/compose.yaml up -d --no-deps --wait --wait-timeout 180 maintenance gateway$" /calls
        grep -q 'stop -t 660 dispatcher' /calls
        grep -q 'stop -t 660 worker background links notifications' /calls
        case $MODE in
          migration|maintenance-*|switch|retry-*)
            cmp /source/notice.yml /var/lib/pyracast/gateway-maintenance/notice.yml
            absent 'stop -t 30 web$'
            ;;
          *) grep -q 'stop -t 30 web$' /calls ;;
        esac
        grep -q 'stop -t 100 api$' /calls
        absent 'stop .*gateway'
        if [[ $MODE == stop-failed ]]; then
          grep -Fxq 'The maintenance notice runs; the gateway shows it once api and web stop.' /result
          if grep -Fxq 'The gateway shows the maintenance notice for the application.' /result; then exit 1; fi
        else
          grep -Fxq 'The gateway shows the maintenance notice for the application.' /result
        fi
        if [[ $MODE == first-* ]]; then
          [[ ! -e /opt/pyracast/current ]]
          [[ -f /database-initialized ]]
        else
          [[ "$(readlink /opt/pyracast/current)" == "$old_release" ]]
        fi
        if [[ $MODE == maintenance-* ]]; then grep -Fxq reset-session /var/lib/pyracast/release-blocked; fi
        if [[ $MODE == first-backup || $MODE == maintenance-backup ]]; then
          [[ ! -e /support-changed ]]
        fi
        absent 'release_state.py'
        units_untouched
        if [[ $MODE == stop-failed ]]; then
          # The printed command sets the password from durable files only, as after a reboot.
          command=$(sed -n 's/^.*Once no application container runs, set it with: //p' /result)
          [[ -n "$command" ]]
          rm -rf /run/pyracast
          bash -c "$command"
          cmp /role "$RELEASE_SECRETS/runtime.env"
          grep -Fxq 'PGUSER=new-runtime' /role
        fi
        ;;
      final-start)
        [[ "$result" == 1 ]]
        [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
        [[ ! -e /var/lib/pyracast/release-blocked ]]
        [[ "$(grep -c ' stop -t ' /calls)" == 3 ]]
        grep -Fxq "$host_finishes" /result
        units_installed
        grep -Fq '"phase": "starting"' /var/lib/pyracast/release-recovery.json
        run_recovery
        [[ "$recovery_result" == 0 ]]
        printf '%s\n' 'systemctl is-active --quiet pyracast.service' \
          'systemctl reset-failed pyracast.service' 'systemctl start pyracast.service' | cmp - /calls
        grep -Fq '"phase": "done"' /var/lib/pyracast/release-recovery.json
        [[ "$(grep -c '"event": "pyracast_release_recovered"' /recovery-run)" == 1 ]]
        grep -Fq '"recovery": "unit_start_unfinished"' /recovery-run
        run_recovery
        [[ "$recovery_result" == 0 && ! -s /calls ]]
        ;;
      success|prune|first-success|first-stale-notice|redeploy|lock-wait|one-off-wait|maintenance-success|recovered|cancelled|origin-pull|first-origin-pull|light-*)
        [[ "$result" == 0 ]]
        reason=
        case $MODE in
          first-success|first-stale-notice) reason='no release serves yet' ;;
          success) reason='postgres is not running and healthy' ;;
          light-unhealthy) reason='rabbitmq is not running and healthy' ;;
          light-hash-unreadable|light-dispatch) reason='the postgres container changes' ;;
          light-routes|light-gateway) reason='the gateway container changes' ;;
          light-gateway-stops) reason='gateway is not running and healthy' ;;
          light-units) reason='a systemd unit changes' ;;
          light-secret) reason='the staged runtime secret does not open the database' ;;
          light-migration) reason='a migration is due' ;;
        esac
        if [[ -n $reason ]]; then grep -Fxq "Full release: $reason." /result; fi
        if [[ $MODE == light-gateway ]]; then grep -Fxq "GATEWAY_IMAGE=$rebuilt_gateway_image" "$new_release/deploy/release.env"; fi
        maintenance_ended
        if [[ $MODE == *origin-pull ]]; then
          grep -Fxq 'ORIGIN_PULL=required' "$new_release/deploy/release.env"
          cmp /source/origin-pull-off.pem "$(sed -n 's/^ORIGIN_PULL_CA=//p' "$new_release/deploy/release.env")"
          mapfile -t gates < <(grep -n "^python3 $new_release/deploy/edge_gate.py example.com ${new_release##*/}$" /calls | cut -d: -f1)
          [[ "${#gates[@]}" == 1 ]]
          readiness=$(grep -n '^curl ' /calls | tail -n 1 | cut -d: -f1)
          if [[ $MODE == origin-pull ]]; then
            edge=$(grep -n ' up -d --no-deps --wait --wait-timeout 180 maintenance gateway$' /calls | cut -d: -f1)
            [[ "${gates[0]}" -gt "$edge" ]]
            [[ "${gates[0]}" -lt "$(grep -n '^notice$' /calls | cut -d: -f1)" ]]
          else
            [[ "${gates[0]}" -gt "$readiness" ]]
            [[ "${gates[0]}" -lt "$(grep -n '^systemctl enable --now ' /calls | cut -d: -f1)" ]]
          fi
        else
          absent 'edge_gate.py'
        fi
        if [[ $MODE == cancelled ]]; then
          if grep -Fq "Release $revision is healthy." /follow-cancelled; then exit 1; fi
          grep -Fxq "Release $revision is healthy." /result
          [[ -e "/units/pyracast-release-$revision-1-1-1.service.ended" ]]
          [[ ! -e "/run/pyracast-release-$revision-1-1-1/migration.json" ]]
          grep -Fxq 0 "/run/pyracast-release-$revision-1-1-1/status"
        fi
        [[ "$(readlink /opt/pyracast/current)" == "$new_release" ]]
        [[ ! -e /var/lib/pyracast/release-blocked ]]
        if [[ $MODE == first-* ]]; then broker_opened_for_every_release; fi
        grep -Fxq "POSTGRES_IMAGE=$postgres_image" "$new_release/deploy/release.env"
        grep -Fxq "RABBITMQ_IMAGE=$rabbitmq_image" "$new_release/deploy/release.env"
        # The release it replaced stays unchanged, to return to.
        if [[ $live == "$old_release" ]]; then cmp /live-release.env "$live/deploy/release.env"; fi
        for name in runtime broker database migration; do
          grep -Fxq "${name^^}_ENV_FILE=$RELEASE_SECRETS/$name.env" "$new_release/deploy/release.env"
        done
        grep -Fxq 'PGUSER=new-runtime' "$RELEASE_SECRETS/runtime.env"
        cmp /role "$RELEASE_SECRETS/runtime.env"
        [[ ! -e "$RELEASE_SECRETS/migration.env" ]]
        # In mode recovered the second run's failed resume and the printed abort rendered the
        # previous release's files from host.json.
        if [[ -n $live && $MODE != recovered && $MODE != light-* ]]; then grep -Fxq 'PGUSER=old-runtime' "$PREVIOUS_SECRETS/runtime.env"; fi
        kept=$live
        /usr/local/bin/python3 - "$new_release" "$kept" <<'PY'
import json
import sys
with open('/var/lib/pyracast/release-state.json') as stream:
    state = json.load(stream)
previous = sys.argv[2].rsplit('/', 1)[-1] if sys.argv[2] else None
assert state == {'current': sys.argv[1].rsplit('/', 1)[-1], 'previous': previous}, state
PY
        if [[ -n $kept ]]; then [[ -d "$kept/deploy" ]]; fi
        if [[ $MODE == prune ]]; then
          [[ ! -e $older_release ]]
          [[ ! -e /run/pyracast/releases/${older_release##*/} ]]
          grep -Fxq "docker image rm $retired_backend_image" /calls
          grep -Fxq "docker image rm $retired_rabbitmq_image" /calls
          absent "docker image rm $web_image"
          absent "docker image rm $rabbitmq_image"
        else
          absent 'docker image rm'
        fi
        grep -q 'curl .*https://example.com:8443/health/ready/' /calls
        absent 'current/deploy/runtime_secrets.py'
        absent 'current/deploy/compose.yaml up -d --wait'
        units_installed
        if [[ $live == "$previous_build" ]]; then cmp /live-release.env "$previous_build/deploy/release.env"; fi
        if [[ $MODE == redeploy || ($MODE == light-* && $MODE != light-units) ]]; then
          absent daemon-reload
        else
          grep -Fxq 'systemctl daemon-reload' /calls
        fi
        if [[ $MODE != prune ]]; then [[ "$(tail -n 1 /calls)" == 'systemctl start pyracast.service' ]]; fi
        awk -v first="$([[ $MODE == first-* ]] && echo 1 || echo 0)" '
          /^systemd-analyze verify / { verified=NR }
          /^systemctl enable pyracast.service$/ { enabled=NR }
          /^systemctl reset-failed pyracast.service$/ { if (!enabled) exit 1; if (installed) finished=NR; else reset=NR }
          / up -d --no-recreate --wait --wait-timeout 180 postgres$/ { if (!verified || !reset) exit 1 }
          / stop -t 660 dispatcher$/ { if (!verified || !reset) exit 1; producer=NR }
          / stop -t 660 worker background links notifications$/ { if (!producer) exit 1; workers=NR }
          / up -d --no-deps --wait --wait-timeout 180 maintenance gateway$/ { if (!workers) exit 1; edge=NR }
          / stop -t 30 web$/ { exit 1 }
          /^notice$/ { if (!edge || first) exit 1; site=NR }
          / stop -t 100 api$/ { if (!site) exit 1; drained=NR }
          /169\.254\.169\.254/ { if (!verified) exit 1; guarded=NR }
          /bootstrap_database\.py converge / {
            if (!converged) { if (producer || backup) exit 1; converged=NR }
            else { if (!checked) exit 1; reconverged=NR }
          }
          / run --rm --no-deps migrate python -c .*check_release/ { if (!converged || producer) exit 1; secrets=NR }
          /bootstrap_database\.py switch-runtime / { if (!secrets || (!first && !drained) || backup) exit 1; switched=NR }
          # Before the drain this probe and this dump belong to a release that may still be light.
          / run --rm --no-deps api python -c import django/ { if (!producer && !first) next; if (!switched) exit 1; probed=NR }
          / --kind prerelease$/ { if (!producer && !first) next; if (!probed || !guarded || (!first && !drained)) exit 1; backup=NR }
          / up -d postgres$/ { if (!backup) exit 1; postgres=NR }
          / up -d rabbitmq$/ { if (!postgres) exit 1; broker=NR }
          / run --rm --no-deps migrate$/ { if (!broker) exit 1; migration=NR }
          / migrate pyracast migrate --check$/ { if (!migration) exit 1; checked=NR }
          / run --rm --no-deps dispatcher pyracast publish_market_rules$/ { if (!reconverged) exit 1; rates=NR }
          /^curl / { if (!rates) exit 1; ready=NR }
          / up -d --no-deps --wait --wait-timeout 180 background links$/ { if (!ready) exit 1; background=NR }
          /^systemctl enable --now / { if (!background) exit 1; installed=NR }
          /^systemctl start pyracast.service$/ { if (!installed || !finished) exit 1 }
          END { if (!reset || !postgres || !switched || !backup || !broker || !migration || !ready || !installed || !reconverged) exit 1 }
        ' /calls
        ;;
    esac
  fi
  echo "Release regression passed: $MODE (status $result)"
done
