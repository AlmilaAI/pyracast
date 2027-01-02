#!/usr/bin/env bash
set -euo pipefail

# pyracast.service and the Docker drop-in stay with the startup script, so a release can never
# rewrite the unit that enforces the release block.
if [[ $# != 2 || ! $1 =~ ^(verify|unchanged|install)$ || ! -d $2/deploy/systemd ]]; then
  echo 'Usage (root): install-units.sh verify|unchanged|install RELEASE_DIRECTORY' >&2
  exit 2
fi
shipped=$2/deploy/systemd
installed=/etc/systemd/system
units=(pyracast-backup.service pyracast-backup.timer pyracast-content.service pyracast-content.timer pyracast-frozen.service pyracast-frozen.timer pyracast-rehearsal.service pyracast-rehearsal.timer pyracast-release-recovery.service pyracast-release-recovery.timer pyracast-watchdog.service pyracast-watchdog.timer)
if [[ $1 == unchanged ]]; then
  for unit in "${units[@]}"; do cmp -s "$shipped/$unit" "$installed/$unit" || exit 1; done
  exit 0
fi
systemd-analyze verify "${units[@]/#/$shipped/}"
if [[ $1 == verify ]]; then exit 0; fi
changed=0
for unit in "${units[@]}"; do
  if ! cmp -s "$shipped/$unit" "$installed/$unit"; then
    install -m 0644 "$shipped/$unit" "$installed/.$unit.next"
    mv -f "$installed/.$unit.next" "$installed/$unit"
    changed=1
  fi
done
if (( changed )); then systemctl daemon-reload; fi
restart_source=$2/deploy/needrestart-pyracast.conf
restart_conf=/etc/needrestart/conf.d/pyracast.conf
if [[ ! -e $restart_source ]]; then
  rm -f "$restart_conf"
elif [[ -L $restart_conf ]] || ! cmp -s "$restart_source" "$restart_conf" \
  || [[ $(stat -c '%u:%g:%a' "$restart_conf") != 0:0:644 ]]; then
  mkdir -p "${restart_conf%/*}"
  install -o root -g root -m 0644 "$restart_source" "$restart_conf.next"
  mv -fT "$restart_conf.next" "$restart_conf"
fi
systemctl enable --now pyracast-backup.timer pyracast-content.timer pyracast-frozen.timer pyracast-rehearsal.timer pyracast-release-recovery.timer pyracast-watchdog.timer
