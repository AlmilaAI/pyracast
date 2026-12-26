#!/usr/bin/env bash
# Starts the shipped content unit, sandbox included, against a package served on this machine.
set -euo pipefail

if [[ ${CI:-} != true || $EUID != 0 ]]; then
  echo 'Runs only as root on a throwaway CI runner.' >&2
  exit 2
fi
source=$(cd "$(dirname "$0")" && pwd)
unit=pyracast-content.service
content=/var/lib/pyracast/content
port=8099
work=$(mktemp -d)
server=''
trap '[[ -z $server ]] || kill "$server"; rm -rf "$work"' EXIT

install -d /opt/pyracast/current "$content" "$work"/package/media \
  "$work"/releases/download/content-live "$work"/releases/download/content-1
cp -R "$source" /opt/pyracast/current/
echo '{"schemaVersion": 1, "articles": [], "ruleData": {"rules": {}, "sources": {}}}' >"$work/package/bundle.json"
echo '<svg xmlns="http://www.w3.org/2000/svg"/>' >"$work/package/media/picture.svg"
archive=$work/releases/download/content-1/content-1.tar.gz
tar --sort=name --owner=0 --group=0 --numeric-owner -czf "$archive" -C "$work/package" .
printf '{"sequence": 1, "schemaVersion": 1, "commit": "%040d", "sha256": "%s", "size": %d, "publishedAt": "2026-12-26T00:00:00Z"}\n' \
  0 "$(sha256sum "$archive" | cut -d' ' -f1)" "$(stat --format=%s "$archive")" \
  >"$work/releases/download/content-live/manifest.json"
python3 -m http.server "$port" --bind 127.0.0.1 --directory "$work" >/dev/null 2>&1 &
server=$!

install -m 0644 "$source/systemd/$unit" "/etc/systemd/system/$unit"
install -d "/etc/systemd/system/$unit.d"
cat >"/etc/systemd/system/$unit.d/local-package.conf" <<UNIT
[Service]
ExecStart=
ExecStart=/usr/bin/python3 /opt/pyracast/current/deploy/content_sync.py --base-url http://127.0.0.1:$port sync
UNIT
systemctl daemon-reload
for round in install unchanged; do
  if ! systemctl start "$unit"; then
    echo "The content unit failed in round $round." >&2
    journalctl -u "$unit" --no-pager -o cat | tail -n 20 >&2
    exit 1
  fi
done
cmp "$work/package/bundle.json" "$content/current/bundle.json"
cmp "$work/package/media/picture.svg" "$content/current/media/picture.svg"
if find "$content/.tmp" "$content/releases" -mindepth 1 -maxdepth 1 ! -name 1 | grep .; then
  echo 'The sync left temporary files behind.' >&2
  exit 1
fi
