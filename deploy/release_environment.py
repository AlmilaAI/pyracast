import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import backup, host_contract
from deploy.host_contract import HostConfig

# Compose reads release.env literally; a value outside this set could break or extend it.
VALUE = re.compile(r"[a-zA-Z0-9@.:/_+%-]+")
ROUTES = "routes.yml"
ORIGIN_PULL_CA = "origin-pull-ca.pem"
# Compose recreates the gateway when the path of a mounted file changes, not when its content does:
# each content has its own folder, outside the releases, whose directories are pruned.
GATEWAY_FILES = Path("/opt/pyracast/gateway-files")


def gateway_files(deploy: Path, origin_pull_ca: str) -> dict[str, str]:
    return {
        ROUTES: (deploy / ROUTES).read_text(encoding="utf-8"),
        ORIGIN_PULL_CA: origin_pull_ca
        or (deploy / "origin-pull-off.pem").read_text(encoding="utf-8"),
    }


def gateway_folder(store: Path, files: Mapping[str, str]) -> Path:
    return store / hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def store_gateway_files(folder: Path, files: Mapping[str, str]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        stored = folder / name
        # A running gateway mounts it.
        if not stored.exists():
            backup.write_atomically(stored, content)
        # The gateway reads the bind-mounted file as its own unprivileged user.
        stored.chmod(0o644)


def render(
    config: HostConfig, secrets: str, images: Sequence[str], gateway: Path
) -> dict[str, str]:
    values = {
        **dict(zip(host_contract.IMAGE_KEYS, images, strict=True)),
        "SITE_ADDRESS": config.domain,
        "ACME_EMAIL": config.acme_email,
        **{key: f"{secrets}/{name}" for key, name in host_contract.SECRET_FILES.items()},
        "ORIGIN_PULL": "required" if config.origin_pull_ca else "off",
        "GATEWAY_ROUTES": (gateway / ROUTES).as_posix(),
        "ORIGIN_PULL_CA": (gateway / ORIGIN_PULL_CA).as_posix(),
    }
    if any(not VALUE.fullmatch(value) for value in values.values()):
        raise ValueError("Invalid nonsecret deployment configuration.")
    return values


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("host_config", type=Path)
    parser.add_argument("release_env", type=Path)
    parser.add_argument("secrets")
    parser.add_argument("images", nargs=5)
    options = parser.parse_args(arguments)
    try:
        config = host_contract.load(options.host_config)
        files = gateway_files(options.release_env.parent, config.origin_pull_ca)
        folder = gateway_folder(GATEWAY_FILES, files)
        values = render(config, options.secrets, options.images, folder)
    except ValueError as error:
        print(f"Release refused before maintenance: {error}", file=sys.stderr)
        return 2
    store_gateway_files(folder, files)
    with open(options.release_env, "w", encoding="utf-8", newline="\n") as stream:
        stream.write("".join(f"{key}={value}\n" for key, value in values.items()))
        stream.flush()
        os.fsync(stream.fileno())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
