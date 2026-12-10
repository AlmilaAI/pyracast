import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import StringIO
from typing import Any

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import F

from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.models import HostedRun
from pyracast.plants.models import MethodIssue, PlantMethodFacts
from pyracast.regions.models import Region
from tests.support.concurrency import committed_elsewhere
from tests.support.method_issues import capacity_of, fake_version, recorded_access
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_issue,
    held_run,
    retrospective_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)


def lines(username: str, facts: PlantMethodFacts, *options: str) -> list[dict[str, Any]]:
    output = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        username,
        "--plant-id",
        str(facts.plant_id),
        *options,
        stdout=output,
    )
    return [json.loads(line) for line in output.getvalue().splitlines()]


def test_trial_computes_the_same_retrospective_day_without_storing_any_rows(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
    from pyracast.method_forecasts.retrospective import start_retrospective
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    run = held_run(SLOT.replace(hour=0, minute=0), fetched_at=NOW)
    args = ("--from", DAY.isoformat(), "--to", DAY.isoformat(), "--time", TIMES[0])
    (trial,) = lines(system.admin.username, facts, "--retrospective", "trial", *args)
    assert trial["status"] == "issued"
    assert trial["slot_at"] == SLOT.isoformat()
    assert trial["target_date"] == DAY.isoformat()
    assert trial["digests_equal"] is None
    assert not MethodIssue.objects.exists()
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()
    assert list(HostedRun.objects.values_list("pk", flat=True)) == [run.pk]

    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    deliver_retrospective_unit(request.units.get().pk, monotonic=lambda: 0)
    row = MethodIssue.objects.get(plant=plant)
    (stored,) = lines(system.admin.username, facts, "--retrospective", "stored", *args)
    for key in ("target_date", "slot_at", "status", "inputs", "recorded", "steps"):
        assert trial[key] == stored[key], key
    assert trial["steps"] == row.steps
    assert trial["diagnostics"]["method"] == row.diagnostics["method"]


def test_retrospective_command_requires_an_active_platform_administrator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit

    system, _, facts = retrospective_plant(monkeypatch)
    day = DAY.isoformat()
    with pytest.raises(CommandError) as error:
        lines(system.member.username, facts, "--retrospective", "trial", "--from", day, "--to", day)
    assert (error.value.returncode, str(error.value)) == (
        2,
        "An active platform administrator is required.",
    )
    assert not MethodIssue.objects.exists()
    assert not RetrospectiveRequest.objects.exists()
    assert not RetrospectiveUnit.objects.exists()
    assert not HostedRun.objects.exists()


def test_stored_lines_preserve_digests_and_include_a_refused_and_an_untouched_update(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY - timedelta(days=1),
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    midnight = SLOT.replace(hour=0, minute=0)
    for offset in (-1, 0):
        held_run(midnight + timedelta(days=offset), fetched_at=NOW)
    deliver_retrospective_unit(request.units.get(slot_at=SLOT).pk)
    fake_version(monkeypatch, status="too_few_members")
    deliver_retrospective_unit(request.units.get(slot_at__lt=SLOT).pk)
    held_run(midnight - timedelta(days=2), fetched_at=NOW + timedelta(seconds=1))
    following = DAY + timedelta(days=1)
    refused, computed, *untouched = lines(
        system.admin.username,
        facts,
        "--retrospective",
        "stored",
        "--from",
        (DAY - timedelta(days=1)).isoformat(),
        "--to",
        following.isoformat(),
    )
    assert refused["target_date"] == (DAY - timedelta(days=1)).isoformat()
    assert datetime.fromisoformat(refused["slot_at"]) == SLOT - timedelta(days=1)
    assert (refused["status"], refused["inputs"], refused["digests_equal"]) == (
        "too_few_members",
        None,
        None,
    )
    assert computed["status"] == "issued"
    assert computed["digests_equal"] is True
    row = MethodIssue.objects.get(plant=plant)
    assert computed["recorded"] == row.inputs
    assert computed["steps"] == row.steps
    assert [item["target_date"] for item in untouched] == [following.isoformat()]
    assert [(item["status"], item["inputs"], item["digests_equal"]) for item in untouched] == [
        (None, None, None)
    ]


def test_live_input_export_ignores_retrospective_rows_without_live_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.contract import PlantFacts, Site
    from pyracast.method_forecasts.inputs import WeatherSite, dated_facts, prepare
    from pyracast.openmeteo.access import Mode

    system, _, facts = retrospective_plant(monkeypatch)
    site = WeatherSite(
        PlantFacts(
            Site(39, 35, 1000), system.region.timezone, dated_facts(capacity_of(facts.plant))
        ),
        facts,
        capacity_of(facts.plant),
        SLOT,
        Mode.PAID,
    )
    prepared = prepare(site, NOW, {})
    held_issue(
        facts, inputs={**prepared.manifest, "target_runs": prepared.target_runs[DAY.isoformat()]}
    )
    with pytest.raises(CommandError, match="No replayable inputs") as error:
        lines(system.admin.username, facts, "--export-inputs", SLOT.isoformat())
    assert error.value.returncode == 2


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (("--time", TIMES[0]), "--from, --to and --time require --retrospective."),
        (("--retrospective", "stored"), "--retrospective requires --from and --to."),
        (
            (
                "--retrospective",
                "stored",
                "--from",
                "2026-11-24",
                "--to",
                "2026-11-24",
                "--time",
                "03:00",
            ),
            "Choose the morning update time from the retrospective period.",
        ),
        (
            (
                "--retrospective",
                "trial",
                "--from",
                "2026-11-24",
                "--to",
                "2026-11-24",
                "--export-inputs",
                SLOT.isoformat(),
            ),
            "--retrospective cannot be combined with --export-inputs.",
        ),
        (
            ("--retrospective", "stored", "--from", "2026-12-01", "--to", "2026-12-01"),
            "The requested days are outside the retrospective period.",
        ),
    ],
)
def test_retrospective_options_refuse_before_computing(
    monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...], message: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    with pytest.raises(CommandError) as error:
        lines(system.admin.username, facts, *options)
    assert (error.value.returncode, str(error.value)) == (2, message)


def test_the_command_refuses_the_days_for_an_unqualified_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    type(system.region).objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    day = DAY.isoformat()
    with pytest.raises(CommandError) as error:
        lines(system.admin.username, facts, "--retrospective", "trial", "--from", day, "--to", day)
    assert (error.value.returncode, str(error.value)) == (
        2,
        "The requested days are outside the retrospective period.",
    )


def test_the_command_refuses_more_updates_than_a_request_can_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.utils import timezone

    from tests.support.method_issues import pending_slot

    system, plant, facts = retrospective_plant(monkeypatch)
    later = NOW + timedelta(days=1000)
    pending_slot(plant, later)
    monkeypatch.setattr(timezone, "now", lambda: later)
    with pytest.raises(CommandError) as error:
        lines(
            system.admin.username,
            facts,
            "--retrospective",
            "trial",
            "--from",
            "2026-04-04",
            "--to",
            (later.date() - timedelta(days=1)).isoformat(),
        )
    assert (error.value.returncode, str(error.value)) == (
        2,
        "The requested range exceeds the retrospective unit limit.",
    )


def test_trial_emits_a_refusal_when_its_vintage_has_no_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantConfiguration

    system, plant, facts = retrospective_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        created_at=NOW + timedelta(seconds=1)
    )
    (line,) = lines(
        system.admin.username,
        facts,
        "--retrospective",
        "trial",
        "--from",
        DAY.isoformat(),
        "--to",
        DAY.isoformat(),
        "--time",
        TIMES[0],
    )
    assert line["status"] == "no_configuration"
    assert line["recorded"] is None
    assert line["inputs"] is None
    assert not MethodIssue.objects.exists()


def test_trial_refuses_a_vintage_before_reading_the_weather_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantConfiguration

    system, plant, facts = retrospective_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        created_at=NOW + timedelta(seconds=1)
    )

    def unread() -> None:
        raise AssertionError("A refused vintage must not read the weather access.")

    monkeypatch.setattr("pyracast.method_forecasts.retrospective_runtime.configured_access", unread)
    (line,) = lines(
        system.admin.username,
        facts,
        "--retrospective",
        "trial",
        "--from",
        DAY.isoformat(),
        "--to",
        DAY.isoformat(),
        "--time",
        TIMES[0],
    )
    assert line["status"] == "no_configuration"


def moved_to_another_cell(region_id: int, **changes: object) -> None:
    Region.objects.filter(pk=region_id).update(
        latitude=39.5, longitude=35.5, revision=F("revision") + 1, **changes
    )


def test_trial_reads_the_plant_in_the_snapshot_it_calculates_from(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.db import read_snapshot
    from pyracast.method_forecasts.management.commands import forecast_method_status

    system, _, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    held_run(SLOT.replace(hour=0, minute=0), fetched_at=NOW)

    @contextmanager
    def moved_before_the_snapshot() -> Iterator[None]:
        committed_elsewhere(lambda: moved_to_another_cell(system.region.pk, status="pending"))
        with read_snapshot():
            yield

    monkeypatch.setattr(forecast_method_status, "read_snapshot", moved_before_the_snapshot)
    day = DAY.isoformat()
    with pytest.raises(CommandError) as error:
        lines(system.admin.username, facts, "--retrospective", "trial", "--from", day, "--to", day)
    assert (error.value.returncode, str(error.value)) == (
        2,
        "The requested days are outside the retrospective period.",
    )


@pytest.mark.parametrize("moved", ["after_the_calculation", "before_the_claim"])
def test_stored_lines_stay_readable_after_a_move_to_another_cell(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, moved: str
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit

    system, _, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    held_run(SLOT.replace(hour=0, minute=0), fetched_at=NOW)
    request = start_retrospective(
        system.admin,
        system.region.pk,
        DAY,
        DAY,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(facts.plant).pk,
        now=NOW,
    )
    reapproved = {"approved_revision": F("revision") + 1}
    if moved == "before_the_claim":
        moved_to_another_cell(system.region.pk, **reapproved)
    deliver_retrospective_unit(request.units.get().pk)
    if moved == "after_the_calculation":
        moved_to_another_cell(system.region.pk, **reapproved)

    day = DAY.isoformat()
    (stored,) = lines(
        system.admin.username, facts, "--retrospective", "stored", "--from", day, "--to", day
    )
    assert stored["target_date"] == day
    assert stored["status"] == (
        "issued" if moved == "after_the_calculation" else "facts_incomplete"
    )


def test_trial_requires_a_plant_facts_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.method_forecasts.retrospective import Slot
    from pyracast.method_forecasts.status import retrospective_lines
    from tests.support.method_issues import neutral_plant

    _, plant = neutral_plant(monkeypatch)
    with pytest.raises(CommandError) as error:
        list(retrospective_lines(plant, (Slot(DAY, SLOT),), stored=False, now=NOW))
    assert (error.value.returncode, str(error.value)) == (2, "The plant has no method facts.")
