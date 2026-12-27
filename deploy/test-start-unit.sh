#!/usr/bin/env bash
# Starts pyracast.service under this machine's systemd, with the disk missing, a start that fails and a
# maintenance marker in turn: it must come up by itself once nothing is in its way.
set -euo pipefail

if [[ ${CI:-} != true || $EUID != 0 ]]; then
  echo 'Runs only as root on a throwaway CI runner.' >&2
  exit 2
fi
source=$(cd "$(dirname "$0")" && pwd)
unit=pyracast.service
data=/var/lib/pyracast
tries=/run/start-tries
fails=/run/start-fails
marker=$data/release-blocked
trap 'journalctl -u "$unit" --no-pager -o cat | tail -n 20 >&2' ERR

state() { systemctl show --property=ActiveState --value "$unit"; }
count() { wc -l <"$tries"; }
becomes() {
  for _ in {1..60}; do
    if [[ $(state) == "$1" ]]; then return 0; fi
    sleep 0.5
  done
  echo "$unit is $(state) instead of $1." >&2
  return 1
}

sed -n "\|^write_if_changed /etc/systemd/system/$unit 0644 <<'EOF'\$|,/^EOF\$/p" \
  "$source/../infra/terraform/templates/startup.sh.tftpl" | sed -e 1d | head -n -1 >"/etc/systemd/system/$unit"
install -d "/etc/systemd/system/$unit.d" /opt/pyracast/current/deploy
cp "$source/compose.yaml" /opt/pyracast/current/deploy/
# The commands and the length of the pauses are the test's; everything else is the unit's.
cat >"/etc/systemd/system/$unit.d/test.conf" <<UNIT
[Service]
RestartSec=200ms
RestartMaxDelaySec=1s
ExecStartPre=
ExecStart=
ExecStart=/bin/sh -c 'echo try >>$tries; test ! -e $fails'
ExecStop=
UNIT
printf '[Mount]\nWhat=/dev/disk/by-id/absent\nWhere=%s\nType=ext4\n' "$data" >/etc/systemd/system/var-lib-pyracast.mount
systemctl daemon-reload
systemd-analyze verify "$unit"
[[ $(systemctl show --property=RestartSteps --value "$unit") == 4 ]]
umount "$data" 2>/dev/null || true
: >"$tries"
touch "$fails"

systemctl start --no-block "$unit"
sleep 5
[[ $(state) == activating && $(count) == 0 ]]
echo 'Without the data disk nothing starts, and the unit goes on trying.'

mount -t tmpfs tmpfs "$data"
sleep 10
[[ $(state) == activating && $(count) -gt 5 ]]
echo 'A start that fails is tried again more often than five times.'

touch "$marker"
becomes inactive
tried=$(count)
sleep 3
[[ $(count) == "$tried" ]]
echo 'A maintenance marker ends the tries.'

rm "$marker"
systemctl start --no-block "$unit"
sleep 2
rm "$fails"
becomes active
echo 'The unit came up by itself once its cause was gone.'
systemctl stop "$unit"
umount "$data"
