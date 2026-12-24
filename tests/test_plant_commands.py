import re
from datetime import date
from io import StringIO
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.metering.models import EpiasConnection
from pyracast.plants.capacity import plant_capacity
from pyracast.plants.models import (
    Plant,
)
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.domain import NOW, make_system
from tests.support.metering import PROVIDER_PLANT, connect
from tests.support.plant_operations import (
    make_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_operator_workflow_and_permissions() -> None:
    system = make_system(approved=True)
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
