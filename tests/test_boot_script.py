import re
from pathlib import Path

from deploy import host, runtime_secrets

ROOT = Path(__file__).resolve().parents[1]
TERRAFORM = ROOT / "infra" / "terraform"
TEMPLATE = (TERRAFORM / "templates" / "startup.sh.tftpl").read_text(encoding="utf-8")
PLACEHOLDERS = {"host_config_base64", "network_guard_base64", "data_device_name"}


def block(opening: str) -> str:
    start = TEMPLATE.index(opening)
    end = TEMPLATE.index("\nfi\n", start)
    return TEMPLATE[start:end]


def unit(path: str) -> dict[str, list[str]]:
    match = re.search(
        rf"write_if_changed {re.escape(path)} 0644 <<'EOF'\n(.*?)\nEOF", TEMPLATE, re.S
    )
    assert match, path
    values: dict[str, list[str]] = {}
    for line in match[1].splitlines():
        if "=" in line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            values.setdefault(key, []).append(value)
    return values


def test_terraform_renders_the_boot_script_from_its_named_placeholders_only() -> None:
    main = (TERRAFORM / "main.tf").read_text(encoding="utf-8")
    passed = re.search(
        r'templatefile\("\$\{path\.module\}/templates/startup\.sh\.tftpl", \{\n(.*?)\n    \}\)',
        main,
        re.S,
    )

    assert set(re.findall(r"\$\{([^}]*)\}", TEMPLATE)) == PLACEHOLDERS
    assert "%{" not in TEMPLATE
    assert passed
    assert set(re.findall(r"^      ([a-z_0-9]+)\s*=", passed[1], re.M)) == PLACEHOLDERS
    assert re.search(r"^      data_device_name\s+= local\.data_device_name$", passed[1], re.M)
    assert re.search(r"^    device_name = local\.data_device_name$", main, re.M)


def test_an_unsupported_host_is_refused_before_anything_changes() -> None:
    check = TEMPLATE.index("if [[ $ID != ubuntu || $VERSION_ID != 24.04 ||")

    assert ". /etc/os-release\n" in TEMPLATE
    assert "$(dpkg --print-architecture) != amd64" in TEMPLATE
    assert check < TEMPLATE.index("write_if_changed /")
    assert check < TEMPLATE.index("install -d")
    assert check < TEMPLATE.index("apt-get")


def test_the_host_configuration_is_written_before_packages_and_only_when_it_changed() -> None:
    written = TEMPLATE.index('write_if_changed /etc/pyracast/host.json 0600 <<<"$host_json"')

    assert "host_json=$(printf '%s' '${host_config_base64}' | base64 --decode)" in TEMPLATE
    assert written < TEMPLATE.index("apt-get")
    assert ">/etc/pyracast/host.json" not in TEMPLATE
    assert not re.search(r"cat >/(etc|usr)/", TEMPLATE)


def test_files_are_replaced_atomically_and_only_when_their_content_differs() -> None:
    function = TEMPLATE[TEMPLATE.index("write_if_changed() {") :]
    function = function[: function.index("\n}\n")]

    assert 'if [[ -f $1 && $(cat "$1") == "$content" ]]; then' in function
    assert 'staged=$(mktemp "$1.XXXXXX")' in function
    assert 'mv -f "$staged" "$1"' in function
    assert "changed=1" in function


def test_packages_are_installed_only_while_a_pinned_version_is_missing() -> None:
    install = block("if ! pinned_packages_installed; then")
    offsite = block(
        "if [[ -f /var/lib/pyracast/offsite-store.json ]] &&\n"
        "   [[ -z $(installed_version age) || -z $(installed_version python3-boto3) ]]; then"
    )
    assert "apt-get install --yes --no-install-recommends age python3-boto3" in offsite
    outside = TEMPLATE.replace(install, "").replace(offsite, "")

    assert "apt-get" not in outside
    assert "docker-ce=5:29.9.3-1~ubuntu.24.04~noble" in TEMPLATE
    assert install.index("apt-get update") < install.index("apt-get install")
    assert "apt-mark hold docker-ce docker-ce-cli containerd.io docker-compose-plugin" in install


def test_the_docker_repository_key_is_trusted_only_with_its_published_fingerprint() -> None:
    install = block("if ! pinned_packages_installed; then")
    verified = install.index("!= 9DC858229FC7DD38854AE2D88D81803C0EBFCD88 ]]; then")

    assert "gpg --show-keys --with-colons" in install
    assert verified < install.index("/etc/apt/keyrings/docker.asc")


def test_the_repository_keyring_must_hold_exactly_one_primary_key_and_leaves_no_copy() -> None:
    install = block("if ! pinned_packages_installed; then")
    downloaded = install.index("key=$(mktemp)\n  trap 'rm -f -- \"$key\"' EXIT\n")

    assert '$1 == "pub" || $1 == "sec" { keys++' in install
    assert "END { if (keys == 1) print primary }" in install
    assert downloaded < install.index("curl --fail")
    assert install.index("curl --fail") < install.index("gpg --show-keys")


def test_the_network_guard_runs_once_its_packages_are_installed_and_until_it_succeeded() -> None:
    pending = "/etc/pyracast/network-guard-pending"
    guard = "/usr/local/sbin/pyracast-network-guard"
    written = TEMPLATE.index(f'write_if_changed {guard} 0755 <<<"$guard"\n')
    run = block(f"if [[ -e {pending} ]]; then")
    packages = TEMPLATE.index(block("if ! pinned_packages_installed; then"))

    assert f"if (( changed )); then touch {pending}; fi\n" in TEMPLATE[written:packages]
    assert TEMPLATE.index(run) > packages
    assert run.index(f"  {guard}\n") < run.index(f"rm -f {pending}")
    assert not re.search(rf"^\s*(if .*then )?{re.escape(guard)}", TEMPLATE[:packages], re.M)


def test_the_release_lock_is_private_to_root_whoever_creates_it_first() -> None:
    lock = host.RELEASE_LOCK.as_posix()
    created = TEMPLATE.index(f"release_lock={lock}\n")
    narrowed = TEMPLATE.index('(umask 077 && : >>"$release_lock")\nchmod 0600 "$release_lock"\n')

    assert created < narrowed < TEMPLATE.index("flock --nonblock")
    assert TEMPLATE.index("mountpoint --quiet") < created


def test_the_pinned_packages_change_only_while_no_release_runs() -> None:
    install = block("if ! pinned_packages_installed; then")
    probe = install.index('if ! flock --nonblock "$release_lock" true; then')

    assert probe < install.index("apt-get")
    assert "The pinned packages changed while the release lock was held" in install


def test_docker_restarts_only_for_its_own_changed_configuration_while_no_release_runs() -> None:
    pending = "/etc/docker/pyracast-restart-pending"
    restart = block(f"if [[ -e {pending} ]]; then")
    lock = host.RELEASE_LOCK.as_posix()

    assert f"if (( docker_changed )); then touch {pending}; fi\n" in TEMPLATE
    assert TEMPLATE.count("systemctl restart") == 1
    assert "systemctl restart docker.service" in restart
    assert f"release_lock={lock}\n" in TEMPLATE
    assert restart.index('flock --nonblock "$release_lock" true') < restart.index(
        "systemctl restart"
    )
    assert restart.index("systemctl restart") < restart.index(f"rm -f {pending}")
    assert "restart pyracast" not in TEMPLATE


def test_systemd_is_reloaded_only_after_a_unit_or_the_mount_table_changed() -> None:
    assert TEMPLATE.count("systemctl daemon-reload") == 1
    assert "if (( units_changed || docker_changed || mounts_changed )); then" in TEMPLATE


def test_the_data_disk_mounts_without_blocking_boot_and_services_still_require_it() -> None:
    entry = 'entry="UUID=$data_uuid /var/lib/pyracast ext4 defaults,nodev,nosuid,nofail 0 2"'

    assert entry in TEMPLATE
    assert '!($1 == uuid && $2 == "/var/lib/pyracast")' in TEMPLATE
    assert unit("/etc/systemd/system/docker.service.d/pyracast-data.conf")["RequiresMountsFor"] == [
        "/var/lib/pyracast"
    ]
    application = unit("/etc/systemd/system/pyracast.service")
    assert "var-lib-pyracast.mount" in application["After"][0].split()
    assert application["ExecStartPre"][0] == "/usr/bin/mountpoint --quiet /var/lib/pyracast"


def test_only_a_disk_without_any_signature_and_with_a_zeroed_head_is_formatted() -> None:
    formatting = block("if [[ -z $filesystem ]]; then")

    assert "wipefs --no-act --noheadings --output TYPE" in formatting
    assert 'cmp --silent --bytes=1048576 "$data_device" /dev/zero' in formatting
    assert formatting.index("cmp --silent") < formatting.index("mkfs.ext4")


def test_a_failed_start_of_the_application_is_tried_again_without_end_in_growing_pauses() -> None:
    application = unit("/etc/systemd/system/pyracast.service")

    assert application["Restart"] == ["on-failure"]
    assert application["StartLimitIntervalSec"] == ["0"]
    assert application["RestartSec"] == ["30s"]
    assert int(application["RestartSteps"][0]) > 0
    assert application["RestartMaxDelaySec"] == ["300s"]
    assert int(application["TimeoutStartSec"][0]) >= runtime_secrets.RETRY_SECONDS + 180 + 30


def test_nothing_that_is_late_at_boot_keeps_the_application_from_being_tried_again() -> None:
    application = unit("/etc/systemd/system/pyracast.service")
    late = {"docker.service", "var-lib-pyracast.mount"}

    # systemd never tries a start again whose requirement failed.
    assert not {"Requires", "BindsTo", "Requisite", "RequiresMountsFor"} & application.keys()
    assert late <= set(application["Wants"][0].split())
    assert late <= set(application["After"][0].split())
    # A restart of Docker still restarts the application.
    assert application["PartOf"] == ["docker.service"]
    # A container that is slow to turn healthy is the watchdog's to heal, not a failed start.
    assert application["ExecStart"][0].endswith(" up --detach'")


def test_every_try_reads_the_disk_and_the_marker_and_keeps_the_staged_secrets() -> None:
    application = unit("/etc/systemd/system/pyracast.service")
    marker = host.RELEASE_BLOCKED.as_posix()
    (start,) = application["ExecStart"]

    # systemd checks a unit's conditions only before the first try, so the tries do.
    assert marker not in " ".join(application["ConditionPathExists"])
    assert application["ExecStartPre"][:2] == [
        "/usr/bin/mountpoint --quiet /var/lib/pyracast",
        f"/usr/bin/test ! -e {marker}",
    ]
    assert start.startswith(
        f"/usr/bin/flock /var/lib/pyracast/start.lock /bin/sh -c 'test ! -e {marker} "
        "&& cd -P /opt/pyracast/current && exec "
    )
    assert application["RuntimeDirectoryPreserve"] == ["yes"]


def test_a_failure_names_the_line_it_stopped_at() -> None:
    assert "trap 'echo \"Pyracast boot configuration stopped at line $LINENO" in TEMPLATE
