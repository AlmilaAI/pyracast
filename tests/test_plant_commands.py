import re
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.metering.models import EpiasConnection
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.capacity import plant_capacity
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    Plant,
    PlantEvent,
    ProductionObservation,
)
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.calibration_automation import import_fit_history
from tests.support.domain import NOW, make_system
from tests.support.metering import PROVIDER_PLANT, connect
from tests.support.plant_operations import make_plant, ready_run, request_run, saved_actuals

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("command", "choice"),
    [
        ("activate_calibration", "calibration"),
        ("activate_calibration", "baseline"),
        ("calibrate_plant", "request"),
        ("calibration_automation", "on"),
        ("calibration_automation", "off"),
    ],
)
@pytest.mark.parametrize(
    "role", ["administrator", "viewer", "inactive-staff", "superuser", "platform"]
)
def test_calibration_commands_are_reserved_for_platform_administrators(
    monkeypatch: pytest.MonkeyPatch, command: str, choice: str, role: str
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    next_check = NOW + timedelta(days=1)
    if choice == "off":
        Plant.objects.filter(pk=plant.pk).update(
            automatic_calibration_enabled=True,
            automatic_calibration_enabled_by=system.member,
            next_calibration_check_at=next_check,
        )
    if role == "platform":
        actor = system.admin
    elif role == "administrator":
        actor = system.member
    else:
        actor = User.objects.create_user(
            role,
            is_active=role != "inactive-staff",
            is_staff=role == "inactive-staff",
            is_superuser=role != "viewer",
        )
        if role == "viewer":
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
    options = {
        "calibration": ["--calibration-id", str(run.pk)],
        "baseline": ["--baseline"],
        "request": [
            "--configuration-id",
            str(plant.current_configuration_id),
            "--start-date",
            "2026-10-01",
            "--end-date",
            "2026-10-07",
        ],
        "on": ["--on"],
        "off": ["--off"],
    }[choice]
    args = [command, "--username", actor.username, "--plant-id", str(plant.pk), *options]
    output = StringIO()
    disabled_events = PlantEvent.objects.filter(
        plant=plant, action="calibration_automation_disabled"
    )
    previous_disabled = set(disabled_events.values_list("pk", flat=True))
    if role == "platform":
        call_command(*args, stdout=output)
        if choice in {"calibration", "baseline"}:
            activation = CalibrationActivation.objects.get(plant=plant)
            assert activation.actor_id == actor.pk
            selected = activation.calibration_id or "baseline"
            line = f"Activation {activation.pk}; calibration {selected}."
        elif choice == "request":
            requested = CalibrationRun.objects.exclude(pk=run.pk).get(plant=plant)
            assert requested.requested_by_id == actor.pk
            line = f"Calibration {requested.pk}: pending; assessment: pending."
        else:
            line = f"Automatic calibration {choice} for plant {plant.pk}."
            plant.refresh_from_db()
            if choice == "on":
                assert plant.automatic_calibration_enabled
                assert plant.automatic_calibration_enabled_by_id == actor.pk
            else:
                assert not plant.automatic_calibration_enabled
                assert plant.automatic_calibration_enabled_by_id is None
                assert plant.next_calibration_check_at is None
                disabled = disabled_events.exclude(pk__in=previous_disabled).get()
                assert (disabled.details["cause"], disabled.actor_id) == ("toggle", actor.pk)
        assert output.getvalue().strip() == line
    else:
        before = list(PlantEvent.objects.filter(plant=plant).values())
        with pytest.raises(CommandError) as refusal:
            call_command(*args, stdout=output)
        assert str(refusal.value) == f"User {actor.username} may not change plant {plant.pk}."
        assert output.getvalue() == ""
        assert list(PlantEvent.objects.filter(plant=plant).values()) == before
        assert not CalibrationActivation.objects.filter(plant=plant).exists()
        assert list(CalibrationRun.objects.filter(plant=plant).values_list("pk", flat=True)) == [
            run.pk
        ]
        plant.refresh_from_db()
        assert plant.automatic_calibration_enabled is (choice == "off")
        assert plant.automatic_calibration_enabled_by_id == (
            system.member.pk if choice == "off" else None
        )
        assert plant.next_calibration_check_at == (next_check if choice == "off" else None)


def test_calibrate_plant_run_reports_the_result_when_automation_promotes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    set_calibration_automation(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, enabled=True
    )
    import_fit_history(system, plant)
    run = CalibrationRun.objects.get(plant=plant)
    output = StringIO()

    call_command(
        "calibrate_plant",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--configuration-id",
        str(run.configuration_id),
        "--start-date",
        run.window_start.isoformat(),
        "--end-date",
        run.window_end.isoformat(),
        "--run",
        stdout=output,
    )

    assert CalibrationActivation.objects.get(plant=plant).calibration_id == run.pk
    assert output.getvalue() == f"Calibration {run.pk}: ready; assessment: evaluated.\n"


def test_calibrate_plant_run_refuses_to_fit_before_the_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = request_run(system, plant)
    CalibrationRun.objects.filter(pk=run.pk).update(cutoff_at=NOW + timedelta(minutes=1))
    output = StringIO()

    with pytest.raises(
        CommandError,
        match=rf"^Calibration {run.pk} is held by another worker or waits for its cutoff\.$",
    ):
        call_command(
            "calibrate_plant",
            username=system.admin.username,
            plant_id=plant.pk,
            configuration_id=run.configuration_id,
            start_date=run.window_start.isoformat(),
            end_date=run.window_end.isoformat(),
            run=True,
            stdout=output,
        )

    run.refresh_from_db()
    assert (run.status, run.attempts) == ("pending", 0)
    assert output.getvalue() == ""


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ([], "one of the arguments --on --off is required"),
        (["--on", "--off"], "argument --off: not allowed with argument --on"),
    ],
)
def test_calibration_automation_requires_exactly_one_switch(
    monkeypatch: pytest.MonkeyPatch, options: list[str], error: str
) -> None:
    system, plant = make_plant(monkeypatch)
    with pytest.raises(CommandError) as refusal:
        call_command(
            "calibration_automation",
            "--username",
            system.admin.username,
            "--plant-id",
            str(plant.pk),
            *options,
        )
    assert error in str(refusal.value)


def test_operator_workflow_and_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system = make_system(approved=True)
    saved_actuals(system, date(2020, 1, 1))
    monkeypatch.chdir(tmp_path)
    out = StringIO()
    call_command(
        "configure_plant",
        production_start=date(2020, 1, 1),
        mounting_type="tracking",
        username="member",
        region_id=system.region.pk,
        name="Plant",
        dc_capacity_mw=1.0,
        export_limit_mw=1.0,
        capacities_from=date(2020, 1, 1),
        stdout=out,
    )
    plant = Plant.objects.get()
    initial_configuration = plant.current_configuration
    assert initial_configuration is not None
    assert plant_capacity(plant)[1][0].arrays[0].mount == "single_axis"
    assert initial_configuration.eic == ""
    assert f"Plant {plant.pk}" in out.getvalue()
    assert plant.current_configuration_id is not None
    call_command(
        "configure_plant",
        production_start=date(2020, 1, 1),
        username="member",
        region_id=system.region.pk,
        plant_id=plant.pk,
        name="Revised",
        inverter_capacity_mw=2.0,
        mounting_type="fixed",
        eic="40W0000000000014",
        stdout=out,
    )
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    revised_row = plant_capacity(plant)[1][0]
    assert revised_row.inverter_capacity_mw == 2
    assert revised_row.arrays[0].mount == "fixed"
    assert plant.current_configuration.eic == ""
    from pyracast.metering.models import PlantCodeProposal

    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    assert proposal.eic == "40W0000000000014"
    config_id = plant.current_configuration_id
    assert config_id is not None
    csv_path = tmp_path / "meter.csv"
    csv_path.write_text(
        "\ufeffstarts_at,ends_at,energy,source\n2020-01-01T09:00:00Z,2020-01-01T09:30:00Z,500,meter\n",
        encoding="utf-8",
    )
    params = dict(
        username="member",
        plant_id=plant.pk,
        configuration_id=config_id,
        unit="kWh",
        file=csv_path,
        stdout=out,
    )
    call_command("import_production", **params)
    call_command("import_production", **params)
    assert ProductionObservation.objects.get().energy_mwh == 0.5
    assert "existing 1" in out.getvalue()
    csv_path.write_text(
        "starts_at,ends_at,energy\n2020-01-01T10:00:00Z,2020-01-01T10:30:00Z,5\n2020-01-01T09:00:00Z,2020-01-01T09:30:00Z,999\n",
        encoding="utf-8",
    )
    with pytest.raises(CommandError):
        call_command("import_production", **params)
    assert ProductionObservation.objects.count() == 1
    end = timezone.now().date() - timedelta(days=2)
    dates = dict(start_date=(end - timedelta(days=6)).isoformat(), end_date=end.isoformat())
    with pytest.raises(CommandError):
        call_command(
            "calibrate_plant",
            username=system.admin.username,
            plant_id=plant.pk,
            configuration_id=config_id,
            start_date="invalid",
            end_date=end.isoformat(),
        )
    call_command(
        "calibrate_plant",
        username=system.admin.username,
        plant_id=plant.pk,
        configuration_id=config_id,
        stdout=out,
        **dates,
    )
    assert CalibrationRun.objects.get().status == "pending"
    call_command(
        "calibrate_plant",
        username=system.admin.username,
        plant_id=plant.pk,
        configuration_id=config_id,
        run=True,
        stdout=out,
        **dates,
    )
    assert CalibrationRun.objects.get().status == "insufficient"
    assert not CalibrationActivation.objects.exists()
    with pytest.raises(CommandError):
        call_command(
            "activate_calibration",
            username=system.admin.username,
            plant_id=plant.pk,
            calibration_id=CalibrationRun.objects.get().pk,
        )
    call_command(
        "activate_calibration",
        username=system.admin.username,
        plant_id=plant.pk,
        baseline=True,
        stdout=out,
    )
    assert CalibrationActivation.objects.get().calibration_id is None
    User.objects.create_user(username="intruder", is_superuser=True)
    with pytest.raises(CommandError, match="unknown or inaccessible record"):
        call_command(
            "configure_plant",
            production_start=date(2025, 10, 23),
            mounting_type="tracking",
            username="intruder",
            region_id=system.region.pk,
            name="No",
            dc_capacity_mw=1.0,
            export_limit_mw=1.0,
        )
    with pytest.raises(CommandError):
        call_command("activate_calibration", username="intruder", plant_id=plant.pk, baseline=True)


def test_csv_path_and_header_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system = make_system(approved=True)
    call_command(
        "configure_plant",
        production_start=date(2025, 10, 23),
        mounting_type="tracking",
        username="member",
        region_id=system.region.pk,
        name="Plant",
        dc_capacity_mw=1.0,
        export_limit_mw=1.0,
    )
    plant = Plant.objects.get()
    monkeypatch.chdir(tmp_path)
    params = dict(
        username="member",
        plant_id=plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
    )
    outside = tmp_path.parent / f"{tmp_path.name}.csv"
    outside.write_text("starts_at,ends_at,energy\n", encoding="utf-8")
    with pytest.raises(CommandError):
        call_command("import_production", file=outside, **params)
    not_csv = tmp_path / "bad.txt"
    not_csv.write_text("starts_at,ends_at,energy\n", encoding="utf-8")
    with pytest.raises(CommandError):
        call_command("import_production", file=not_csv, **params)
    path = tmp_path / "bad.csv"
    for content in (
        "starts_at,ends_at,energy,energy\n",
        "starts_at,ends_at,energy,unknown\n",
        "starts_at,ends_at,energy\n2020-01-01T09:00:00,2020-01-01T09:30:00,1\n",
        "starts_at,ends_at,energy\n2020-01-01T09:00:00Z,2020-01-01T09:30:00Z,nan\n",
    ):
        path.write_text(content, encoding="utf-8")
        with pytest.raises(CommandError):
            call_command("import_production", file=path, **params)
    assert not ProductionObservation.objects.exists()
    path.write_text("x" * (2 * 1024 * 1024 + 1), encoding="utf-8")
    with pytest.raises(CommandError):
        call_command("import_production", file=path, **params)
    path.write_text(
        "starts_at,ends_at,energy\n" + "2020-01-01T09:00:00Z,2020-01-01T09:30:00Z,1\n" * 2001,
        encoding="utf-8",
    )
    with pytest.raises(CommandError):
        call_command("import_production", file=path, **params)


def test_production_import_reports_the_specific_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = make_system(approved=True)
    saved_actuals(system, date(2020, 1, 1))
    call_command(
        "configure_plant",
        production_start=date(2020, 1, 1),
        mounting_type="tracking",
        username="member",
        region_id=system.region.pk,
        name="Plant",
        dc_capacity_mw=1.0,
        export_limit_mw=1.0,
        capacities_from=date(2020, 1, 1),
    )
    plant = Plant.objects.get()
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "meter.csv"
    path.write_text(
        "starts_at,ends_at,energy\n2020-01-01T09:00:00Z,2020-01-01T09:30:00Z,1\n",
        encoding="utf-8",
    )
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant)
    params = dict(plant_id=plant.pk, configuration_id=plant.current_configuration_id, file=path)
    with pytest.raises(CommandError, match="Only the workspace administrator can do this"):
        call_command("import_production", username="viewer", unit="MWh", **params)
    call_command("import_production", username="member", unit="MWh", stdout=StringIO(), **params)
    path.write_text(
        "starts_at,ends_at,energy\n2020-01-01T09:00:00Z,2020-01-01T09:30:00Z,2\n",
        encoding="utf-8",
    )
    with pytest.raises(CommandError, match="Some values overlap in time"):
        call_command("import_production", username="member", unit="MWh", **params)
    assert ProductionObservation.objects.get().energy_mwh == 1


@pytest.mark.parametrize("start", ["2020-02-30T09:00:00+03:00", "2020-01-01T09:00:00"])
def test_production_import_names_the_row_whose_date_or_time_is_not_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    system = make_system(approved=True)
    call_command(
        "configure_plant",
        production_start=date(2025, 10, 23),
        mounting_type="tracking",
        username="member",
        region_id=system.region.pk,
        name="Plant",
        dc_capacity_mw=1.0,
        export_limit_mw=1.0,
    )
    plant = Plant.objects.get()
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "meter.csv"
    path.write_text(
        "starts_at,ends_at,energy\n"
        "2020-01-01T08:00:00Z,2020-01-01T08:30:00Z,1\n"
        f"{start},2020-01-01T09:30:00Z,1\n",
        encoding="utf-8",
    )
    with pytest.raises(
        CommandError, match=r"^Observation import failed: Row 3: the date or time is not valid\.$"
    ):
        call_command(
            "import_production",
            username="member",
            unit="MWh",
            plant_id=plant.pk,
            configuration_id=plant.current_configuration_id,
            file=path,
        )
    assert not ProductionObservation.objects.exists()


def test_the_host_command_refuses_a_mistyped_plant_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)

    with pytest.raises(CommandError) as refusal:
        call_command(
            "configure_plant",
            production_start=date(2025, 10, 23),
            mounting_type="tracking",
            username=system.member.username,
            region_id=system.region.pk,
            name="Plant",
            dc_capacity_mw=1.0,
            export_limit_mw=1.0,
            eic="40W0000000000015",
        )

    assert str(refusal.value) == (
        "Plant configuration failed: This code looks mistyped. Check each character."
    )
    assert not Plant.objects.exists()


def test_p12_configure_plant_code_binding_and_hidden_platform_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    conn = connect(plant, system.admin)
    code_b = "40W000000000123R"
    code_c = "40W000000000788C"
    cfg_before = plant.current_configuration_id

    base_args = [
        "--username",
        system.member.username,
        "--region-id",
        str(system.region.pk),
        "--plant-id",
        str(plant.pk),
        "--production-start",
        "2025-10-23",
        "--mounting-type",
        "fixed",
    ]

    # Omitted --eic keeps code, proposal and connection untouched.
    out = StringIO()
    call_command("configure_plant", *base_args, "--name", "Renamed without eic", stdout=out)
    conn.refresh_from_db()
    plant.refresh_from_db()
    assert conn.enabled is True
    assert plant.current_configuration_id == cfg_before

    model_name = "PlantCodeProposal"
    proposals: Any = apps.get_model("metering", model_name)._default_manager

    # --eic B proposes without making a configuration and prints id, state, version.
    out_b = StringIO()
    call_command(
        "configure_plant",
        *base_args,
        "--name",
        "Renamed without eic",
        "--eic",
        code_b,
        stdout=out_b,
    )
    plant.refresh_from_db()
    assert plant.current_configuration_id == cfg_before
    prop_b = proposals.get(plant=plant, retired_at__isnull=True)
    assert prop_b.eic == code_b
    output_b = out_b.getvalue()
    assert str(prop_b.pk) in output_b
    assert "checking" in output_b
    ver_match = re.search(r"[0-9a-f]{64}", output_b)
    assert ver_match is not None
    ver_b = ver_match.group(0)

    # --eic C while B is open refuses printing B's id, code, state and version.
    with pytest.raises(CommandError) as open_err:
        call_command(
            "configure_plant",
            *base_args,
            "--name",
            "Should not save",
            "--eic",
            code_c,
        )
    msg = str(open_err.value)
    assert str(prop_b.pk) in msg
    assert code_b in msg
    assert "checking" in msg
    assert ver_b in msg
    plant.refresh_from_db()
    assert plant.name == "Renamed without eic"

    # Stale --code-version refuses with conflict text and rolls back technical save.
    with pytest.raises(CommandError) as stale_err:
        call_command(
            "configure_plant",
            *base_args,
            "--name",
            "Stale name",
            "--eic",
            code_c,
            "--replace-proposal",
            str(prop_b.pk),
            "--code-version",
            "0" * 64,
        )
    assert "The EIC code details changed. Check them before continuing." in str(stale_err.value)
    plant.refresh_from_db()
    assert plant.name == "Renamed without eic"
    assert proposals.get(pk=prop_b.pk).retired_at is None

    # R5: --replace-proposal with matching --code-version succeeds.
    out_c = StringIO()
    call_command(
        "configure_plant",
        *base_args,
        "--name",
        "Replaced name",
        "--eic",
        code_c,
        "--replace-proposal",
        str(prop_b.pk),
        "--code-version",
        ver_b,
        stdout=out_c,
    )
    assert proposals.get(pk=prop_b.pk).resolution == "replaced"
    prop_c = proposals.get(plant=plant, retired_at__isnull=True)
    assert prop_c.eic == code_c

    # --code-version without --replace-proposal refused by parser.
    with pytest.raises(CommandError):
        call_command(
            "configure_plant",
            *base_args,
            "--name",
            "Bad args",
            "--code-version",
            ver_b,
        )

    # Viewer refused.
    viewer = User.objects.create_user(username="p12-viewer")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    with pytest.raises(CommandError):
        call_command(
            "configure_plant",
            "--username",
            viewer.username,
            "--region-id",
            str(system.region.pk),
            "--plant-id",
            str(plant.pk),
            "--production-start",
            "2025-10-23",
            "--mounting-type",
            "fixed",
            "--name",
            "Viewer edit",
            "--eic",
            code_b,
        )

    # Held code refuses and rolls back technical save.
    console_client, _ = verified_admin()
    system_held, plant_held = make_plant(monkeypatch, label="p12-held")
    EpiasConnection.objects.filter(plant=plant).update(enabled=False, reconnect_required=False)
    connect(plant_held, system_held.admin)
    held_url = reverse("admin:workspace_plant", args=(plant_held.region_id,))
    assert (
        console_client.post(
            held_url, form_fields(console_client.get(held_url).content, "epias_disconnect")
        ).status_code
        == 302
    )
    assert PROVIDER_PLANT.eic is not None
    with pytest.raises(CommandError) as held_err:
        call_command(
            "configure_plant",
            "--username",
            system_held.member.username,
            "--region-id",
            str(system_held.region.pk),
            "--plant-id",
            str(plant_held.pk),
            "--production-start",
            "2025-10-23",
            "--mounting-type",
            "fixed",
            "--name",
            "Rollback held",
            "--eic",
            PROVIDER_PLANT.eic,
        )
    assert "Pyracast stopped this code's connection." in str(held_err.value)
    plant_held.refresh_from_db()
    assert plant_held.name != "Rollback held"

    # Confirm ruling 1: hidden platform manual_only check on own enabled code counts as no open
    # proposal for configure_plant --eic, and proposing retires it as replaced.
    system2, plant2 = make_plant(monkeypatch, label="p12-hidden")
    EpiasConnection.objects.filter(plant=plant_held).update(enabled=False, reconnect_required=False)
    connect(plant2, system2.admin)
    url2 = reverse("admin:workspace_plant", args=(plant2.region_id,))
    assert (
        console_client.post(
            url2, form_fields(console_client.get(url2).content, "epias_reconnect")
        ).status_code
        == 302
    )
    hidden = proposals.get(plant=plant2, retired_at__isnull=True)
    assert hidden.manual_only is True
    out_hidden = StringIO()
    call_command(
        "configure_plant",
        "--username",
        system2.member.username,
        "--region-id",
        str(system2.region.pk),
        "--plant-id",
        str(plant2.pk),
        "--production-start",
        "2025-10-23",
        "--mounting-type",
        "fixed",
        "--name",
        plant2.name,
        "--eic",
        code_b,
        stdout=out_hidden,
    )
    hidden.refresh_from_db()
    assert hidden.resolution == "replaced"
    open2 = proposals.get(plant=plant2, retired_at__isnull=True)
    assert open2.eic == code_b
