#!/usr/bin/env bash
set -euo pipefail
umask 077

[[ $# -gt 0 && $EUID == 0 ]] || {
  echo 'Usage (root): one-off.sh COMMAND [ARGUMENT...] runs it in a one-off api container of this release.' >&2
  exit 2
}
deploy=$(dirname "$(realpath "$0")")
# A release holds this lock alone from its start to its end; docker inherits the shared hold here.
exec 8>>/var/lib/pyracast/one-off.lock
flock --shared --nonblock 8 || {
  echo 'A release is running; run this again once it has ended. Nothing was started.' >&2
  exit 75
}
if [[ -e /var/lib/pyracast/release-blocked ]]; then
  echo 'Maintenance is open. Nothing was started.' >&2
  exit 75
fi
exec docker compose --env-file "$deploy/release.env" -f "$deploy/compose.yaml" \
  -f "$deploy/compose.one-off.yaml" run --rm --no-deps -T api "$@"
