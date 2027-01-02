# ruff: noqa: S603, S607 -- Fixed executables. Credentials travel through private files and stdin.
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from deploy import offsite

BUCKET = "pyracast-nightly"
ACCOUNT = re.compile(r"[a-f0-9]{32}")
PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
ZONE = re.compile(r"[a-z]+-[a-z]+[0-9]+-[a-z]")
VM = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
PERMISSION = "Workers R2 Storage Bucket Item Write"
INSTALL = """set -eu
mountpoint -q /var/lib/pyracast
sudo test -f /opt/pyracast/current/deploy/offsite.py
sudo apt-get update </dev/null
sudo apt-get install -y --no-install-recommends age python3-boto3 </dev/null
sudo sh -c '
set -eu
cd /var/lib/pyracast
umask 077
tmp=$(mktemp .offsite.XXXXXXXX)
trap "rm -f $tmp" EXIT
cat >"$tmp"
test -s "$tmp"
if test -e offsite-store.json; then
    cmp -s "$tmp" offsite-store.json
else
    mv "$tmp" offsite-store.json
fi
systemctl start pyracast-backup.service
test -s offsite.json
'
"""


def cf(*arguments: str) -> Any:
    result = subprocess.run(["cf", *arguments], capture_output=True, check=True)
    return json.loads(result.stdout)


def create_store(account: str) -> dict[str, str]:
    groups = cf("accounts", "tokens", "permission-groups", "list", "--name", PERMISSION)
    (group,) = [item["id"] for item in groups if item["name"] == PERMISSION]
    cf("r2", "buckets", "create", "--name", BUCKET, "--location-hint", "weur")
    policy = {
        "effect": "allow",
        "resources": {f"com.cloudflare.edge.r2.bucket.{account}_default_{BUCKET}": "*"},
        "permission_groups": [{"id": group}],
    }
    token = cf("accounts", "tokens", "create", "--name", BUCKET, "--policies", json.dumps([policy]))
    return {
        "ENDPOINT": f"https://{account}.r2.cloudflarestorage.com",
        "BUCKET": BUCKET,
        "ACCESS_KEY_ID": token["id"],
        "SECRET_ACCESS_KEY": hashlib.sha256(token["value"].encode()).hexdigest(),
    }


def configure(directory: Path) -> bytes:
    accounts = cf("accounts", "list")
    if len(accounts) != 1:
        raise ValueError("Use a Cloudflare profile with access to exactly one account.")
    account = accounts[0]["id"]
    if not ACCOUNT.fullmatch(account):
        raise ValueError("Invalid Cloudflare account ID.")
    os.environ["CLOUDFLARE_ACCOUNT_ID"] = account

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = directory / "identity"
    store = directory / "store.json"
    if not identity.exists() and not store.exists():
        subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.check_output(
        ["age-keygen", "-y", "--", str(identity)], text=True
    ).strip()
    if not store.exists():
        settings = create_store(account)
        settings["RECIPIENT"] = recipient
        with store.open("x") as stream:
            json.dump(settings, stream)
    config = offsite.settings(store)
    if (config["BUCKET"], config["ENDPOINT"], config["RECIPIENT"]) != (
        BUCKET,
        f"https://{account}.r2.cloudflarestorage.com",
        recipient,
    ):
        raise ValueError("Existing offsite settings do not match.")
    return store.read_bytes()


def main() -> None:
    parser = argparse.ArgumentParser(description="Enable nightly R2 copies and monthly recovery.")
    for name in ("project", "zone", "vm"):
        parser.add_argument(name)
    args = parser.parse_args()
    if not PROJECT.fullmatch(args.project):
        raise ValueError("Invalid project.")
    if not ZONE.fullmatch(args.zone):
        raise ValueError("Invalid zone.")
    if not VM.fullmatch(args.vm):
        raise ValueError("Invalid VM.")
    root = Path.home() / ".local/share/pyracast-offsite"
    if not root.samefile(Path.cwd()):
        parser.error(f"Run from the dedicated checkout at {root}.")
    os.umask(0o077)
    settings = configure(offsite.WORKSTATION)
    subprocess.run(
        [
            "gcloud",
            "compute",
            "ssh",
            args.vm,
            "--project",
            args.project,
            "--zone",
            args.zone,
            "--tunnel-through-iap",
            "--ssh-flag=-T",
            "--command",
            INSTALL,
        ],
        input=settings,
        check=True,
    )
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    for unit in (root / "deploy/workstation").glob("pyracast-offsite.*"):
        shutil.copyfile(unit, units / unit.name)
    subprocess.run(["loginctl", "enable-linger"], check=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "start", "pyracast-offsite.service"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "pyracast-offsite.timer"], check=True)


if __name__ == "__main__":
    main()
