#!/usr/bin/env bash
# Starts pyracast.service under this machine's systemd with the disk missing, a start that fails and a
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
# Waits until the unit is in a state after more than a number of tries.
reaches() {
  for _ in {1..60}; do
    if [[ $(state) == "$1" && $(count) -gt $2 ]]; then return 0; fi
    sleep 0.5
  done
  echo "$unit is $(state) after $(count) tries instead of $1 after more than $2." >&2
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
$(grep -E '^ExecStartPre=/usr/bin/(mountpoint|test) ' "/etc/systemd/system/$unit")
ExecStart=
ExecStart=/bin/sh -c 'echo try >>$tries; test ! -e $fails'
ExecStop=
UNIT
[[ $(grep -c '^ExecStartPre=/usr' "/etc/systemd/system/$unit.d/test.conf") == 2 ]]
# A mount that fails at once; an absent device would hold each try for the 90 s systemd waits for it.
printf '[Mount]\nWhat=/absent\nWhere=%s\nOptions=bind\n' "$data" >/etc/systemd/system/var-lib-pyracast.mount
systemctl daemon-reload
systemd-analyze verify "$unit"
[[ $(systemctl show --property=RestartSteps --value "$unit") == 4 ]]
umount "$data" 2>/dev/null || true
: >"$tries"
touch "$fails"

systemctl start --no-block "$unit"
sleep 5
reaches activating -1
[[ $(count) == 0 ]]
echo 'Without the data disk nothing starts, and the unit goes on trying.'

mount -t tmpfs tmpfs "$data"
install -d /run/pyracast/releases
touch /run/pyracast/releases/staged
reaches activating 6
[[ -e /run/pyracast/releases/staged ]]
echo 'A start that fails is tried again more often than five times and keeps what a release staged.'

touch "$marker"
sleep 2
tried=$(count)
sleep 5
[[ $(state) == activating && $(count) == "$tried" ]]
echo 'Nothing starts while the maintenance marker stands.'

rm "$marker" "$fails"
reaches active "$tried"
echo 'The unit came up by itself once nothing was in its way.'
systemctl stop "$unit"
umount "$data"
