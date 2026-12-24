from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from io import StringIO
from math import copysign
from threading import Barrier
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DataError, IntegrityError, close_old_connections, connection, transaction
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecasts.validation import validate_binding
from pyracast.method_forecasts.capacity_save import (
    revise_pending_declaration,
    revise_plant_declaration,
)
from pyracast.plants.approval import decide_review, fingerprint_of, resubmit_region
from pyracast.plants.capacity import (
    Values,
    assumed_array_for_mounting,
    capacity_rows,
    current_capacity,
)
from pyracast.plants.management.commands.configure_plant import Command as ConfigurePlant
from pyracast.plants.models import (
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
    PlantEvent,
    PlantSubmission,
)
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.serializers import PlantInput, PlantParametersInput, PlantRevisionInput
from pyracast.plants.site_api import SiteInput
from pyracast.platform_admin.read_models import recent_activity_context
from pyracast.regions.models import AuditEvent, Region
from pyracast.regions.operations import configure_binding
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import (
    NOW,
    FakeAdapter,
    System,
    declared_start,
    make_system,
    plant_today,
    with_provider_site,
)
from tests.support.method_issues import capacity_of
from tests.support.plant_api import layout_codes

pytestmark = pytest.mark.django_db(transaction=True)

START = date(2025, 10, 23)
PARAM_VALUES: dict[str, Any] = {
    "name": "Plant",
    "production_start": START,
}
VALUES: dict[str, Any] = {
    **PARAM_VALUES,
    "inverter_capacity_mw": 130,
    "mounting_type": "fixed",
}
CAPACITY = Values(100, 130, date(2025, 11, 1), mounting_type="fixed", inverter_capacity_mw=130)
SITE: dict[str, Any] = {
    "name": "New plant",
    "latitude": 41.5,
    "longitude": 33.5,
    "mount_card": "ground_fixed",
    "direction": "south",
    "licence_choice": "licensed",
    "seller": "self",
    "dc_capacity_mw": 130,
    "permitted_power_mw": 100,
    "production_start": START,
    "site_equipment": "none",
}
INF, NAN = float("inf"), float("nan")


def declared_plant(*, approved: bool) -> tuple[System, Plant]:
    system = make_system(approved=approved)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(**PARAM_VALUES),
        CAPACITY,
    )
    assert (plant.current_configuration_id is not None) is approved
    return system, plant


def session(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def plant_url(system: System, plant: Plant) -> str:
    return f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"


def listed(client: Client, system: System) -> dict[str, Any]:
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/")
    assert response.status_code == 200, response.content
    row: dict[str, Any] = response.json()["results"][0]
    return row


def save(client: Client, system: System, plant: Plant, **body: Any) -> Any:
    return client.put(plant_url(system, plant), {**VALUES, **body}, content_type="application/json")


def declarations(plant: Plant) -> int:
    return (
        PlantConfiguration.objects.filter(plant=plant).count()
        + PlantEvent.objects.filter(plant=plant, action="submission_saved").count()
    )


@pytest.mark.parametrize("approved", [False, True], ids=["pending", "approved"])
def test_a_save_from_an_older_revision_is_refused_with_the_current_plant(approved: bool) -> None:
    system, plant = declared_plant(approved=approved)
    first, second = session(system.member), session(system.member)
    seen = listed(first, system)["parameters_revision"]
    assert listed(second, system)["parameters_revision"] == seen

    saved = save(first, system, plant, inverter_capacity_mw=140, expected_revision=seen)
    assert saved.status_code == 200, saved.content
    assert saved.json()["parameters_revision"] == seen + 1
    written = declarations(plant)

    refused = save(second, system, plant, mounting_type="tracking", expected_revision=seen)
    assert refused.status_code == 409, refused.content
    body = refused.json()
    assert body["code"] == "plant_parameters_changed"
    assert body["current"]["parameters_revision"] == seen + 1
    assert body["current"]["parameters"]["inverter_capacity_mw"] == 140
    assert body["current"]["parameters"]["mounting_type"] == "fixed"
    assert declarations(plant) == written

    retried = save(
        second,
        system,
        plant,
        inverter_capacity_mw=140,
        mounting_type="tracking",
        expected_revision=seen + 1,
    )
    assert retried.status_code == 200, retried.content
    assert retried.json()["parameters_revision"] == seen + 2
    assert retried.json()["parameters"]["mounting_type"] == "tracking"


def test_two_sessions_saving_from_one_revision_at_once_let_exactly_one_win() -> None:
    system, plant = declared_plant(approved=True)
    seen = listed(session(system.member), system)["parameters_revision"]
    barrier = Barrier(2)

    def submit(capacity: float) -> int:
        close_old_connections()
        try:
            client = session(User.objects.get(pk=system.member.pk))
            barrier.wait(timeout=10)
            response = save(
                client, system, plant, inverter_capacity_mw=capacity, expected_revision=seen
            )
            return int(response.status_code)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(submit, (140, 150)))
    assert codes == [200, 409]
    assert PlantCapacity.objects.filter(plant=plant).count() == 2
    plant.refresh_from_db()
    assert plant.parameters_revision == seen + 1


def test_an_unchanged_save_from_an_older_revision_keeps_the_current_revision() -> None:
    system, plant = declared_plant(approved=True)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]
    assert (
        save(client, system, plant, inverter_capacity_mw=140, expected_revision=seen).status_code
        == 200
    )
    written = declarations(plant)

    replayed = save(client, system, plant, inverter_capacity_mw=140, expected_revision=seen)

    assert replayed.status_code == 200, replayed.content
    assert replayed.json()["parameters_revision"] == seen + 1
    assert declarations(plant) == written


CHANGES: dict[str, dict[str, Any]] = {
    "name": {"name": "Renamed"},
    "inverter_capacity_mw": {"inverter_capacity_mw": 120},
    "measurement_basis": {"measurement_basis": "ac_generation"},
    "mounting_type": {"mounting_type": "tracking"},
    "production_start": {"production_start": date(2025, 10, 24)},
}


@pytest.mark.parametrize("approved", [False, True], ids=["pending", "approved"])
@pytest.mark.parametrize("field", CHANGES)
def test_a_change_of_any_declared_value_advances_the_revision(approved: bool, field: str) -> None:
    system, plant = declared_plant(approved=approved)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]

    response = save(client, system, plant, **CHANGES[field], expected_revision=seen)

    assert response.status_code == 200, response.content
    assert response.json()["parameters_revision"] == seen + 1
    assert save(client, system, plant, expected_revision=seen).status_code == 409


@pytest.mark.parametrize("approved", [False, True], ids=["pending", "approved"])
def test_a_parameter_edit_refuses_a_production_start_after_today(approved: bool) -> None:
    system, plant = declared_plant(approved=approved)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]
    written = declarations(plant)

    refused = save(
        client,
        system,
        plant,
        production_start=plant_today() + timedelta(days=1),
        expected_revision=seen,
    )

    assert refused.status_code == 400, refused.content
    assert refused.json()["fields"] == {"production_start": "Choose today or an earlier day."}
    assert listed(client, system)["parameters_revision"] == seen
    assert declared_start(plant) == START
    assert declarations(plant) == written


def test_a_plant_rejected_after_returning_to_review_keeps_an_edit_for_its_next_approval() -> None:
    plain, plant = declared_plant(approved=True)
    system = with_provider_site(plain)
    replacement = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="replacement",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    decide_review(system.admin, system.region.pk, "reject", reason="Check the export limit.")

    revise_plant_declaration(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**{**PARAM_VALUES, "measurement_basis": "ac_generation"}),
        inverter_capacity_mw=90,
    )

    client = session(system.member)
    edited = listed(client, system)
    assert edited["parameters"]["inverter_capacity_mw"] == 90
    assert edited["parameters"]["measurement_basis"] == "ac_generation"
    assert edited["current_configuration"]["measurement_basis"] == "net_export"
    region = Region.objects.get(pk=system.region.pk)
    resubmit_region(
        Member(system.member), system.tenant.pk, region.pk, expected_revision=region.revision
    )
    validate_binding(system.admin, replacement.pk, FakeAdapter(), NOW)
    approve_region(system.admin, region.pk, replacement.pk, NOW, verified_market_code=False)
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    assert (configuration.binding_id, configuration.measurement_basis) == (
        replacement.pk,
        "ac_generation",
    )
    assert capacity_rows(current_capacity(plant.pk))[0].inverter_capacity_mw == 90
    assert listed(client, system)["parameters"]["inverter_capacity_mw"] == 90


FIELD_ERRORS: list[tuple[dict[str, Any], str]] = [
    ({"name": " "}, "name"),
    ({"name": "x" * 201}, "name"),
    ({"name": "Plant\x00A"}, "name"),
    ({"inverter_capacity_mw": INF}, "inverter_capacity_mw"),
    ({"measurement_basis": "dc"}, "measurement_basis"),
    ({"mounting_type": "dual_axis"}, "mounting_type"),
    ({"mounting_type": "unknown"}, "mounting_type"),
]


@pytest.mark.parametrize(("arguments", "field"), FIELD_ERRORS)
def test_a_refused_plant_value_names_its_field(arguments: dict[str, Any], field: str) -> None:
    system = make_system()
    cap_args = {
        k: v for k, v in arguments.items() if k in ("inverter_capacity_mw", "mounting_type")
    }
    param_args = {k: v for k, v in arguments.items() if k not in cap_args}
    with pytest.raises(DomainError) as error:
        create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(**{**PARAM_VALUES, **param_args}),
            Values(
                100,
                130,
                date(2025, 11, 1),
                mounting_type=cap_args.get("mounting_type", "fixed"),
                inverter_capacity_mw=cap_args.get("inverter_capacity_mw", 130),
            ),
        )
    assert (error.value.code, error.value.field) == ("invalid_request", field)
    assert not Plant.objects.exists()


def test_the_plant_command_reports_why_a_value_was_refused() -> None:
    system = make_system(approved=True)
    with pytest.raises(CommandError, match="Enter a value above 0"):
        call_command(
            "configure_plant",
            production_start=START,
            mounting_type="fixed",
            username="member",
            region_id=system.region.pk,
            name="Plant",
            dc_capacity_mw=0.0,
            export_limit_mw=100.0,
        )


def test_the_plant_command_help_says_a_revision_replaces_every_value_without_a_check() -> None:
    parser = ConfigurePlant().create_parser("manage.py", "configure_plant")
    text = " ".join(parser.format_help().split())
    assert "replaces technical values" in text
    assert "Without --expected-revision it overwrites" in text


def revise_by_command(system: System, plant: Plant, **options: Any) -> str:
    out = StringIO()
    call_command(
        "configure_plant",
        production_start=START,
        mounting_type="fixed",
        username="member",
        region_id=system.region.pk,
        plant_id=plant.pk,
        name="Plant",
        inverter_capacity_mw=140.0,
        stdout=out,
        **options,
    )
    return out.getvalue().strip()


def test_the_plant_command_refuses_a_revision_other_than_the_expected_one() -> None:
    system, plant = declared_plant(approved=True)
    revise_plant_declaration(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(**PARAM_VALUES),
        inverter_capacity_mw=90,
    )
    written = declarations(plant)

    with pytest.raises(CommandError, match="The technical details changed after you opened them"):
        revise_by_command(system, plant, expected_revision=1)

    plant.refresh_from_db()
    assert plant.parameters_revision == 2
    assert declarations(plant) == written
    assert plant.current_configuration is not None
    assert capacity_rows(current_capacity(plant.pk))[0].inverter_capacity_mw == 90


@pytest.mark.parametrize("expected", [{"expected_revision": 1}, {}], ids=["checked", "unchecked"])
def test_the_plant_command_prints_the_revision_before_and_after(expected: dict[str, int]) -> None:
    system, plant = declared_plant(approved=True)

    printed = revise_by_command(system, plant, **expected)

    plant.refresh_from_db()
    assert plant.parameters_revision == 2
    assert printed == (
        f"Plant {plant.pk}, configuration {plant.current_configuration_id}, "
        "parameters revision 1 to 2."
    )


def test_the_plant_command_says_when_a_revision_changed_nothing() -> None:
    system, plant = declared_plant(approved=True)
    revise_by_command(system, plant)

    printed = revise_by_command(system, plant, expected_revision=2)

    plant.refresh_from_db()
    assert plant.parameters_revision == 2
    assert printed == (
        f"Plant {plant.pk}, configuration {plant.current_configuration_id}, "
        "parameters revision 2 unchanged."
    )


@pytest.mark.parametrize(
    ("inverter_capacity_mw", "printed"),
    [(140, "parameters revision 2 unchanged."), (90, "parameters revision 2 to 3.")],
    ids=["same_values_saved_meanwhile", "other_values_saved_meanwhile"],
)
def test_the_plant_command_prints_the_revision_it_started_from_under_the_plant_lock(
    inverter_capacity_mw: float, printed: str
) -> None:
    system, plant = declared_plant(approved=True)

    def save_meanwhile() -> None:
        revise_plant_declaration(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                production_start=declared_start(plant),
                name="Plant",
            ),
            mounting_type="fixed",
            inverter_capacity_mw=inverter_capacity_mw,
        )

    _, output = behind_open_transaction(save_meanwhile, lambda: revise_by_command(system, plant))

    plant.refresh_from_db()
    assert output == (
        f"Plant {plant.pk}, configuration {plant.current_configuration_id}, {printed}"
    )


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"expected_revision": 1}, "--expected-revision requires --plant-id"),
        ({"expected_revision": 0, "with_plant": True}, "--expected-revision must be at least 1"),
        ({"expected_revision": -1, "with_plant": True}, "--expected-revision must be at least 1"),
    ],
    ids=["without_a_plant", "zero", "negative"],
)
def test_the_plant_command_refuses_an_unusable_expected_revision_before_writing(
    options: dict[str, Any], message: str
) -> None:
    system = make_system(approved=True)
    plant_id = None
    if options.pop("with_plant", False):
        plant_id = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(production_start=plant_today(), name="Plant"),
            Values(100, 140, mounting_type="fixed"),
        ).pk
    events = PlantEvent.objects.count()

    with pytest.raises(CommandError, match=message):
        call_command(
            "configure_plant",
            production_start=START,
            mounting_type="fixed",
            username="member",
            region_id=system.region.pk,
            plant_id=plant_id,
            name="Plant",
            **({"dc_capacity_mw": 140.0, "export_limit_mw": 100.0} if plant_id is None else {}),
            **options,
        )

    assert Plant.objects.count() == (0 if plant_id is None else 1)
    assert PlantEvent.objects.count() == events
    assert all(plant.parameters_revision == 1 for plant in Plant.objects.all())


NUMERIC_FIELDS = ("inverter_capacity_mw",)


def _declared_hash(inverter_capacity_mw: Any) -> str:
    plant = Plant(pk=1, name="P")
    row = {
        "entry": 1,
        "first_day": "2026-01-10",
        "export_limit_mw": 40.0,
        "dc_capacity_mw": 52.0,
        "inverter_capacity_mw": inverter_capacity_mw,
        "inverter_station_count": None,
        "arrays": [],
        "stations": [],
        "storage_present": None,
        "storage_power_mw": None,
        "storage_energy_mwh": None,
        "storage_coupling": None,
        "storage_charges_from_grid": None,
        "storage_in_licence": None,
        "storage_in_market_unit": None,
        "other_generation_present": None,
        "other_generation_kind": "",
        "other_generation_power_mw": None,
        "other_generation_in_licence": None,
        "other_generation_in_market_unit": None,
        "provenance": {},
    }
    vars(plant)["capacity_version"] = {"revision": 1, "rows": [row]}
    return fingerprint_of([(plant, PlantSubmission(production_start=START))])


@pytest.mark.parametrize(
    ("field", "integer", "number"),
    [
        ("inverter_capacity_mw", 4, 4.0),
    ],
    ids=repr,
)
def test_an_integer_and_the_equal_float_are_one_plant_value_and_one_hash(
    field: str, integer: int, number: float
) -> None:
    typed = Values(100, 130, mounting_type="fixed", inverter_capacity_mw=integer)
    value = getattr(typed, field)

    assert type(value) is float
    assert copysign(1, value) == 1
    assert typed == Values(100, 130, mounting_type="fixed", inverter_capacity_mw=number)
    assert _declared_hash(integer) == _declared_hash(number)


@pytest.mark.parametrize("field", NUMERIC_FIELDS)
def test_a_boolean_stays_refused_as_a_plant_number_and_hashes_apart_from_one(field: str) -> None:
    with pytest.raises(DomainError) as refused:
        Values(100, 130, mounting_type="fixed", inverter_capacity_mw=True)

    assert refused.value.field == field
    assert _declared_hash(True) != _declared_hash(1.0)


DECLARED = {
    "measurement_basis": "net_export",
    "production_start": START,
}
PROBES: list[dict[str, Any]] = [
    *({"measurement_basis": value} for value in ("net_export", "ac_generation", "dc")),
]


class _UndoneError(Exception):
    pass


def _stored(create: Any) -> bool:
    try:
        with transaction.atomic():
            create()
            raise _UndoneError
    except _UndoneError:
        return True
    except IntegrityError:
        return False


def _accepted_by_the_operation(system: System, plant: Plant, values: dict[str, Any]) -> bool:
    try:
        with transaction.atomic():
            revise_plant(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                PlantParameters(name="P", **values),
            )
            raise _UndoneError
    except _UndoneError:
        return True
    except ValidationError:
        return False


@pytest.mark.parametrize("probe", PROBES, ids=repr)
def test_stored_checks_the_input_and_the_operation_accept_the_same_plant_values(
    probe: dict[str, Any],
) -> None:
    system, plant = declared_plant(approved=True)
    values = {**DECLARED, **probe}
    accepted = {
        "submission": _stored(
            lambda: PlantSubmission.objects.create(
                plant=plant, submitted_by=system.member, **values
            )
        ),
        "configuration": _stored(
            lambda: PlantConfiguration.objects.create(
                plant=plant,
                region=system.region,
                region_revision=system.region.revision,
                latitude=system.region.latitude,
                longitude=system.region.longitude,
                timezone=system.region.timezone,
                revision=99,
                created_by=system.member,
                **values,
            )
        ),
        "input": PlantParametersInput(
            data={"name": "P", "mounting_type": "fixed", **values}
        ).is_valid(),
        "operation": _accepted_by_the_operation(system, plant, values),
    }
    assert len(set(accepted.values())) == 1, accepted


def _accepted_by_values(kwargs: dict[str, Any]) -> bool:
    try:
        Values(100, 130, **kwargs)
    except DomainError:
        return False
    return True


def _accepted_by_declaration_revision(system: System, plant: Plant, kwargs: dict[str, Any]) -> bool:
    try:
        with transaction.atomic():
            revise_plant_declaration(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                PlantParameters(name="P", measurement_basis="net_export", production_start=START),
                **kwargs,
            )
            raise _UndoneError
    except _UndoneError:
        return True
    except ValidationError:
        return False


@pytest.mark.parametrize(
    "value",
    [None, 0, 1e-9, 4, 4.0, float("inf")],
    ids=repr,
)
def test_stored_checks_inputs_values_and_operation_accept_the_same_inverter_ac(
    value: float | None,
) -> None:
    system, plant = declared_plant(approved=True)
    capacity = current_capacity(plant.pk)

    def store_row() -> None:
        row = PlantCapacityRow.objects.create(
            capacity=capacity,
            entry=99,
            first_day=date(2026, 6, 1),
            dc_capacity_mw=130,
            export_limit_mw=100,
            inverter_capacity_mw=value,
        )
        array = assumed_array_for_mounting("fixed")
        PlantCapacityArray.objects.create(
            row=row,
            position=1,
            dc_share=array.dc_share,
            placement=array.placement,
            mount=array.mount,
            tilt=array.tilt,
            azimuth=array.azimuth,
            gamma_pdc=array.gamma_pdc,
            thermal_class=array.thermal_class,
            provenance=dict(array.provenance),
        )

    accepted = {
        "capacity_row": _stored(store_row),
        "values": _accepted_by_values({"mounting_type": "fixed", "inverter_capacity_mw": value}),
        "plant_input": PlantInput(
            data={
                "name": "P",
                "mounting_type": "fixed",
                "dc_capacity_mw": 130,
                "export_limit_mw": 100,
                "inverter_capacity_mw": value,
                **DECLARED,
            }
        ).is_valid(),
        "site_input": SiteInput(
            data={
                "name": "P",
                "latitude": 41.0,
                "longitude": 33.0,
                "mounting_type": "fixed",
                "dc_capacity_mw": 130,
                "export_limit_mw": 100,
                "inverter_capacity_mw": value,
                **DECLARED,
            }
        ).is_valid(),
        "revision_input": PlantRevisionInput(
            data={
                "name": "P",
                "expected_revision": 1,
                "inverter_capacity_mw": value,
                **DECLARED,
            }
        ).is_valid(),
        "operation": _accepted_by_declaration_revision(
            system, plant, {"inverter_capacity_mw": value}
        ),
    }
    assert len(set(accepted.values())) == 1, accepted


@pytest.mark.parametrize(
    "mounting_type",
    ["unknown", "fixed", "tracking", "dual_axis"],
    ids=repr,
)
def test_stored_checks_inputs_values_and_operation_accept_the_same_mounting_type(
    mounting_type: str,
) -> None:
    system, plant = declared_plant(approved=True)
    capacity = current_capacity(plant.pk)

    def store_array() -> bool:
        try:
            array = assumed_array_for_mounting(mounting_type)
        except DomainError:
            return False
        return _stored(
            lambda: PlantCapacityArray.objects.create(
                row=PlantCapacityRow.objects.create(
                    capacity=capacity,
                    entry=99,
                    first_day=date(2026, 6, 1),
                    dc_capacity_mw=130,
                    export_limit_mw=100,
                ),
                position=1,
                dc_share=array.dc_share,
                placement=array.placement,
                mount=array.mount,
                tilt=array.tilt,
                azimuth=array.azimuth,
                axis_azimuth=array.axis_azimuth,
                gcr=array.gcr,
                max_angle=array.max_angle,
                backtrack=array.backtrack,
                gamma_pdc=array.gamma_pdc,
                thermal_class=array.thermal_class,
                provenance=dict(array.provenance),
            )
        )

    accepted = {
        "capacity_array": store_array(),
        "values": _accepted_by_values({"mounting_type": mounting_type}),
        "plant_input": PlantInput(
            data={
                "name": "P",
                "mounting_type": mounting_type,
                "dc_capacity_mw": 130,
                "export_limit_mw": 100,
                **DECLARED,
            }
        ).is_valid(),
        "site_input": SiteInput(
            data={
                "name": "P",
                "latitude": 41.0,
                "longitude": 33.0,
                "mounting_type": mounting_type,
                "dc_capacity_mw": 130,
                "export_limit_mw": 100,
                **DECLARED,
            }
        ).is_valid(),
        "revision_input": PlantRevisionInput(
            data={
                "name": "P",
                "expected_revision": 1,
                "mounting_type": mounting_type,
                **DECLARED,
            }
        ).is_valid(),
        "operation": _accepted_by_declaration_revision(
            system, plant, {"mounting_type": mounting_type}
        ),
    }
    assert len(set(accepted.values())) == 1, accepted


def _refused_field(name: str) -> str | None:
    try:
        PlantParameters(production_start=plant_today(), name=name)
    except DomainError as error:
        return error.field
    return None


def _stored_name(region: Region, name: str) -> bool:
    try:
        return _stored(lambda: Plant.objects.create(region=region, name=name))
    except DataError, ValueError:
        return False


@pytest.mark.parametrize("name", ["P", "  P  ", "x" * 200, "x" * 201, "Plant\x00A"], ids=repr)
def test_the_typed_value_the_input_and_the_database_accept_the_same_plant_names(name: str) -> None:
    system = make_system()
    refused = _refused_field(name)
    assert refused in (None, "name")
    accepted = {
        "typed": refused is None,
        "input": PlantParametersInput(
            data={"name": name, "mounting_type": "fixed", **DECLARED}
        ).is_valid(),
        "database": _stored_name(system.region, name),
    }
    assert len(set(accepted.values())) == 1, accepted


@pytest.mark.parametrize(
    "zone", ["Europe\\Istanbul", "posix/Europe/Istanbul", "right/UTC", "Mars/Base"]
)
def test_submitting_a_timezone_is_refused(zone: str) -> None:
    system = make_system(approved=True)
    response = session(system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {**SITE, "timezone": zone},
        content_type="application/json",
        headers={"Accept-Language": "tr"},
    )
    assert response.status_code == 400, response.content
    assert response.json()["code"] == "invalid_request"
    assert "fields" not in response.json()
    assert Region.objects.count() == 1


def test_a_site_submission_records_one_creation_event_the_console_lists() -> None:
    system = make_system()
    response = session(system.member).post(
        f"/api/tenants/{system.tenant.pk}/sites/", SITE, content_type="application/json"
    )
    assert response.status_code == 201, response.content
    region_id = response.json()["id"]
    events = AuditEvent.objects.filter(region_id=region_id)
    assert [(event.action, event.actor_id, event.revision) for event in events] == [
        ("region_created", system.member.pk, 1)
    ]
    assert "Plant sent for approval" in [row.label for row in recent_activity_context(region_id)]


def test_a_site_submission_failing_after_its_location_records_no_creation_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants import operations as plant_operations
    from pyracast.plants.registration import register_plant
    from pyracast.plants.registration_rules import (
        MountCard,
        PanelDirection,
        RegistrationAnswers,
        RegistrationLicenceChoice,
        SiteEquipmentChoice,
    )

    system = make_system()
    events = AuditEvent.objects.count()

    def refuse(*_arguments: object, **_keywords: object) -> None:
        raise DomainError(ErrorCode.LOCATION_ALREADY_HAS_PLANT)

    monkeypatch.setattr(plant_operations, "create_plant", refuse)
    with pytest.raises(DomainError):
        register_plant(
            Member(system.member),
            system.tenant.pk,
            RegistrationAnswers(
                name="Rolled Back Solar",
                mount_card=MountCard.GROUND_FIXED,
                direction=PanelDirection.SOUTH,
                licence_choice=RegistrationLicenceChoice.LICENSED,
                seller="self",
                dc_capacity_mw=130.0,
                permitted_power_mw=100.0,
                production_start=START,
                site_equipment=SiteEquipmentChoice.NONE,
            ),
            location={"latitude": 41.5, "longitude": 33.5},
        )
    assert AuditEvent.objects.count() == events
    assert Region.objects.count() == 1


def test_customer_onboarding_and_put_write_assumed_layout_and_propagate_ac() -> None:
    from django.apps import apps

    system = make_system(approved=True)
    client = session(system.member)
    array_name, station_name = "PlantCapacityArray", "PlantCapacityStation"
    array_model: Any = apps.get_model("plants", array_name)
    station_model: Any = apps.get_model("plants", station_name)

    # POST /sites/ writes 1 assumed array, row total AC, and 0 stations.
    site_resp = client.post(
        f"/api/tenants/{system.tenant.pk}/sites/",
        {
            "name": "Onboarded site",
            "latitude": 41.2,
            "longitude": 33.2,
            "mount_card": "tracker",
            "production_start": START.isoformat(),
            "dc_capacity_mw": 120.0,
            "permitted_power_mw": 90.0,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert site_resp.status_code == 201, site_resp.content
    site_plant = Plant.objects.get(region_id=site_resp.json()["id"])
    assert array_model._default_manager.filter(row__capacity__plant=site_plant).count() == 1
    assert station_model._default_manager.filter(row__capacity__plant=site_plant).count() == 0

    # POST /plants/ on approved region, add a planned future row, then PUT mount + AC.
    plant_resp = client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/",
        {
            "name": "Onboarded plant",
            "mount_card": "tracker",
            "production_start": START.isoformat(),
            "dc_capacity_mw": 120.0,
            "permitted_power_mw": 90.0,
            "licence_choice": "licensed",
            "seller": "self",
            "site_equipment": "none",
        },
        content_type="application/json",
    )
    assert plant_resp.status_code == 201, plant_resp.content
    plant_id = plant_resp.json()["id"]
    plant_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant_id}/"
    assert (
        client.post(
            f"{plant_url}capacity/",
            {
                "operation": "add",
                "revision": 1,
                "first_day": "2027-06-01",
                "dc_capacity_mw": 140.0,
                "export_limit_mw": 95.0,
            },
            content_type="application/json",
        ).status_code
        == 200
    )

    updated = client.put(
        plant_url,
        {
            "name": "Onboarded plant",
            "mounting_type": "fixed",
            "inverter_capacity_mw": 110.0,
            "production_start": START.isoformat(),
            "measurement_basis": "net_export",
            "expected_revision": plant_resp.json()["parameters_revision"],
        },
        content_type="application/json",
    )
    assert updated.status_code == 200, updated.content
    body = updated.json()
    assert body["parameters"]["mounting_type"] == "fixed"
    assert body["parameters"]["inverter_capacity_mw"] == 110.0
    assert layout_codes(body["parameters"]) == ["undeclared_array_direction"]
    # Both past/current and planned rows received propagated mount and AC.
    rows = body["capacity"]["rows"]
    assert len(rows) == 2
    assert all(row["inverter_capacity_mw"] == 110.0 for row in rows)
    assert all(len(row["arrays"]) == 1 and row["arrays"][0]["mount"] == "fixed" for row in rows)


def test_customer_put_and_capacity_never_clobber_declared_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.urls import reverse

    from tests.support.api import verified_admin
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    client = session(system.member)
    plant_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    admin_client, _ = verified_admin()
    layout_url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    saved = admin_client.post(
        layout_url,
        {
            "expected_revision": "1",
            "export_limit_mode": "zero",
            "export_limit_mw": "",
            "inverter_capacity_mw": "100",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "2",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "0.600000",
            "arrays-0-placement": "roof",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "20",
            "arrays-0-azimuth": "90",
            "arrays-1-dc_share": "0.400000",
            "arrays-1-placement": "roof",
            "arrays-1-mount": "fixed",
            "arrays-1-tilt": "20",
            "arrays-1-azimuth": "270",
            "stations-TOTAL_FORMS": "1",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "stations-0-number": "1",
            "stations-0-name": "Roof inv",
            "stations-0-ac_capacity_mw": "100",
            "stations-0-inverter_make": "Fronius",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content

    # PUT without mounting_type edits name & measurement_basis while keeping declared layout intact.
    plant.refresh_from_db()
    put_ok = client.put(
        plant_url,
        {
            "name": "Renamed roof plant",
            "production_start": START.isoformat(),
            "measurement_basis": "ac_generation",
            "expected_revision": plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert put_ok.status_code == 200, put_ok.content
    body = put_ok.json()
    assert body["parameters"]["mounting_type"] is None
    assert layout_codes(body["parameters"]) == ["export_limit_zero"]
    row = body["capacity"]["rows"][0]
    assert len(row["arrays"]) == 2
    assert row["export_limit_mw"] == 0.0
    assert row["stations"][0]["name"] == "Roof inv"

    # PUT attempting to replace declared layout via mounting_type is refused.
    put_bad = client.put(
        plant_url,
        {
            "name": "Renamed roof plant",
            "mounting_type": "fixed",
            "production_start": START.isoformat(),
            "measurement_basis": "ac_generation",
            "expected_revision": body["parameters_revision"],
        },
        content_type="application/json",
    )
    assert put_bad.status_code == 400
    assert "mounting_type" in put_bad.json()["fields"]

    # POST /capacity/ preserves arrays, AC, stations, storage, other gen and 0 limit.
    cap_ok = client.post(
        f"{plant_url}capacity/",
        {
            "operation": "correct",
            "revision": body["capacity"]["revision"],
            "entry": 1,
            "first_day": START.isoformat(),
            "dc_capacity_mw": 135.0,
            "export_limit_mw": 0.0,
            "inverter_station_count": 1,
        },
        content_type="application/json",
    )
    assert cap_ok.status_code == 200, cap_ok.content
    cap_row = cap_ok.json()["capacity"]["rows"][0]
    assert cap_row["dc_capacity_mw"] == 135.0
    assert cap_row["export_limit_mw"] == 0.0
    assert len(cap_row["arrays"]) == 2
    assert cap_row["inverter_capacity_mw"] == 100.0
    assert cap_row["stations"][0]["name"] == "Roof inv"
    assert cap_row["storage"]["present"] is False
    assert cap_row["other_generation"]["present"] is False


def test_customer_put_ac_change_clears_disagreeing_station_ac_to_not_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.urls import reverse

    from tests.support.api import verified_admin
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    client = session(system.member)
    plant_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    admin_client, _ = verified_admin()
    layout_url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 1))
    saved = admin_client.post(
        layout_url,
        {
            "expected_revision": "1",
            "export_limit_mode": "value",
            "export_limit_mw": "100",
            "inverter_capacity_mw": "100",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1",
            "arrays-0-placement": "ground",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "30",
            "arrays-0-azimuth": "180",
            "stations-TOTAL_FORMS": "2",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "stations-0-number": "1",
            "stations-0-name": "Station East",
            "stations-0-ac_capacity_mw": "60",
            "stations-0-inverter_make": "SMA",
            "stations-1-number": "2",
            "stations-1-name": "Station West",
            "stations-1-ac_capacity_mw": "40",
            "stations-1-inverter_make": "Huawei",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content

    plant.refresh_from_db()
    updated = client.put(
        plant_url,
        {
            "name": plant.name,
            "production_start": START.isoformat(),
            "measurement_basis": "net_export",
            "inverter_capacity_mw": 115.0,
            "expected_revision": plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert updated.status_code == 200, updated.content
    row = updated.json()["capacity"]["rows"][0]
    assert row["inverter_capacity_mw"] == 115.0
    assert [
        (s["number"], s["name"], s["ac_capacity_mw"], s["inverter_make"]) for s in row["stations"]
    ] == [
        (1, "Station East", None, "SMA"),
        (2, "Station West", None, "Huawei"),
    ]


def test_customer_put_ac_propagation_collapses_adjacent_equal_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.urls import reverse

    from tests.support.api import verified_admin
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    client = session(system.member)
    plant_url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    added = client.post(
        f"{plant_url}capacity/",
        {
            "operation": "add",
            "revision": 1,
            "first_day": "2026-03-08",
            "dc_capacity_mw": 135.0,
            "export_limit_mw": 100.0,
        },
        content_type="application/json",
    )
    assert added.status_code == 200, added.content

    admin_client, _ = verified_admin()
    rev = current_capacity(plant.pk).revision
    layout_url = reverse("admin:workspace_plant_layout", args=(system.region.pk, 2))
    saved = admin_client.post(
        layout_url,
        {
            "expected_revision": str(rev),
            "export_limit_mode": "value",
            "export_limit_mw": "100",
            "inverter_capacity_mw": "110",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1",
            "arrays-0-placement": "ground",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "30",
            "arrays-0-azimuth": "180",
            "arrays-0-gamma_pdc": "-0.0035",
            "arrays-0-thermal_class": "freestanding",
            "stations-TOTAL_FORMS": "0",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "form_action": "save",
        },
    )
    assert saved.status_code == 302, saved.content
    # Align row 1's storage/other_generation/provenance with row 2 while keeping row 1 AC at 130.
    rev = current_capacity(plant.pk).revision
    saved_one = admin_client.post(
        reverse("admin:workspace_plant_layout", args=(system.region.pk, 1)),
        {
            "expected_revision": str(rev),
            "export_limit_mode": "value",
            "export_limit_mw": "100",
            "inverter_capacity_mw": "130",
            "storage_present": "no",
            "other_generation_present": "no",
            "arrays-TOTAL_FORMS": "1",
            "arrays-INITIAL_FORMS": "1",
            "arrays-MIN_NUM_FORMS": "1",
            "arrays-MAX_NUM_FORMS": "100",
            "arrays-0-dc_share": "1",
            "arrays-0-placement": "ground",
            "arrays-0-mount": "fixed",
            "arrays-0-tilt": "30",
            "arrays-0-azimuth": "180",
            "arrays-0-gamma_pdc": "-0.0035",
            "arrays-0-thermal_class": "freestanding",
            "stations-TOTAL_FORMS": "0",
            "stations-INITIAL_FORMS": "0",
            "stations-MIN_NUM_FORMS": "0",
            "stations-MAX_NUM_FORMS": "100",
            "form_action": "save",
        },
    )
    assert saved_one.status_code == 302, saved_one.content
    # Make row 2 match row 1's DC so the two rows differ ONLY in inverter_capacity_mw (130 vs 110).
    rev = current_capacity(plant.pk).revision
    aligned = client.post(
        f"{plant_url}capacity/",
        {
            "operation": "correct",
            "revision": rev,
            "entry": 2,
            "first_day": "2026-03-08",
            "dc_capacity_mw": 130.0,
            "export_limit_mw": 100.0,
            "inverter_station_count": None,
        },
        content_type="application/json",
    )
    assert aligned.status_code == 200, aligned.content

    plant.refresh_from_db()
    updated = client.put(
        plant_url,
        {
            "name": plant.name,
            "production_start": START.isoformat(),
            "measurement_basis": "net_export",
            "inverter_capacity_mw": 130.0,
            "expected_revision": plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert updated.status_code == 200, updated.content
    rows = updated.json()["capacity"]["rows"]
    assert len(rows) == 1
    assert rows[0]["entry"] == 1
    assert rows[0]["first_day"] == START.isoformat()
    assert rows[0]["inverter_capacity_mw"] == 130.0


def test_configure_plant_and_fixture_demo_take_optional_regime_flags(
    settings: LazySettings,
) -> None:
    from pyracast.plants.models import PlantRegime, PlantRegimeEvidence

    # 1. configure_plant without regime flags creates an undeclared plant.
    system_undeclared = make_system()
    call_command(
        "configure_plant",
        username=system_undeclared.member.username,
        region_id=system_undeclared.region.pk,
        name="CLI Undeclared",
        dc_capacity_mw=10.0,
        export_limit_mw=8.0,
        mounting_type="fixed",
        production_start=START,
    )
    plant_undeclared = Plant.objects.get(region=system_undeclared.region)
    assert not PlantRegime.objects.filter(plant=plant_undeclared).exists()

    # Half-specified pair or passing regime flags with --plant-id raises CommandError.
    with pytest.raises(CommandError):
        call_command(
            "configure_plant",
            username=system_undeclared.member.username,
            region_id=system_undeclared.region.pk,
            plant_id=plant_undeclared.pk,
            name="CLI Undeclared",
            mounting_type="fixed",
            production_start=START,
            licence_kind="licensed",
            seller="self",
        )

    system_half = make_system(label="half")
    with pytest.raises(CommandError):
        call_command(
            "configure_plant",
            username=system_half.member.username,
            region_id=system_half.region.pk,
            name="CLI Half",
            dc_capacity_mw=10.0,
            export_limit_mw=8.0,
            mounting_type="fixed",
            production_start=START,
            licence_kind="licensed",
        )
    assert not Plant.objects.filter(region=system_half.region).exists()

    # Both flags create regime revision 1 starting on production_start.
    call_command(
        "configure_plant",
        username=system_half.member.username,
        region_id=system_half.region.pk,
        name="CLI Declared",
        dc_capacity_mw=10.0,
        export_limit_mw=8.0,
        mounting_type="fixed",
        production_start=START,
        licence_kind="licensed",
        seller="self",
    )
    plant_declared = Plant.objects.get(region=system_half.region)
    regime = PlantRegime.objects.get(plant=plant_declared, revision=1)
    row = regime.rows.get()
    assert row.first_day == START
    assert row.licence_kind == "licensed"
    assert row.seller == "self"

    # 2. fixture_demo without flags creates no regime; with both flags creates revision 1,
    # records development evidence and approves cleanly.
    settings.DEBUG = True
    op_undeclared = User.objects.create_user(
        username="fixture-op-undeclared",
        email="fixture-u@example.com",
        is_superuser=True,
        is_staff=True,
    )
    call_command("fixture_demo", username=op_undeclared.username)
    undeclared_demo = Plant.objects.get(
        region__tenant__name=f"Fixture demonstration (user {op_undeclared.pk})"
    )
    assert not PlantRegime.objects.filter(plant=undeclared_demo).exists()

    operator = User.objects.create_user(
        username="fixture-op",
        email="fixture@example.com",
        is_superuser=True,
        is_staff=True,
    )
    with pytest.raises(CommandError):
        call_command("fixture_demo", username=operator.username, licence_kind="licensed")
    call_command(
        "fixture_demo",
        username=operator.username,
        licence_kind="licensed",
        seller="self",
    )
    demo_plant = Plant.objects.get(
        region__tenant__name=f"Fixture demonstration (user {operator.pk})"
    )
    assert PlantRegime.objects.filter(plant=demo_plant, revision=1).exists()
    assert PlantRegimeEvidence.objects.filter(
        plant=demo_plant, reference="fixture-development-only"
    ).exists()
    assert demo_plant.region.status == "approved"


def test_a_pending_plants_open_form_keeps_the_inverter_power_support_corrected() -> None:
    system, plant = declared_plant(approved=False)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]
    stored = capacity_of(plant)
    rows = capacity_rows(stored)
    with transaction.atomic():
        assert revise_pending_declaration(
            system.member,
            plant,
            system.region,
            PlantParameters(**PARAM_VALUES),
            (stored.revision, rows),
            replace(rows[0], inverter_capacity_mw=140),
        )
    r = save(client, system, plant, name="Renamed", expected_revision=seen)
    assert (r.status_code, capacity_of(plant).rows.get().inverter_capacity_mw) == (409, 140)


def test_a_form_that_waits_for_supports_correction_is_refused() -> None:
    system, plant = declared_plant(approved=False)
    client = session(system.member)
    seen = listed(client, system)["parameters_revision"]
    stored = capacity_of(plant)
    rows = capacity_rows(stored)

    def support_corrects() -> None:
        region = Region.objects.select_for_update().get(pk=system.region.pk)
        locked = Plant.objects.select_for_update().get(pk=plant.pk)
        revise_pending_declaration(
            system.member,
            locked,
            region,
            PlantParameters(**PARAM_VALUES),
            (stored.revision, rows),
            replace(rows[0], inverter_capacity_mw=140),
        )

    _, refused = behind_open_transaction(
        support_corrects,
        lambda: save(client, system, plant, name="Renamed", expected_revision=seen),
        expect_waiter="blocks",
    )

    assert (refused.status_code, capacity_of(plant).rows.get().inverter_capacity_mw) == (409, 140)
    plant.refresh_from_db()
    assert plant.parameters_revision == seen + 1
