from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.urls import reverse

from pyracast.accounts.authorization import Member
from pyracast.forecast_method.contract import DatedFacts
from pyracast.incidents.capacity_in_service import dated_facts_in_service
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import live_partial_outages, save_incident
from pyracast.method_forecasts.retrospective import read_selection
from pyracast.method_forecasts.runtime import refusal
from pyracast.method_forecasts.status import retrospective_lines
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.production_changes import PreparedChange, capacity_warnings
from pyracast.regions.models import Region
from pyracast.stored_data import DamagedStoredDataError
from pyracast.trash import RETENTION, _BudgetSpentError, _delete, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.errors import raises_code
from tests.support.invariants import stored_again
from tests.support.method_issues import capacity_of
from tests.support.plant_capacity import (
    EARLIEST,
    MORNING,
    SECOND,
    STEP,
    TODAY,
    CapacitySite,
    make_capacity_site,
    period,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


FIRST_OUT = datetime(2026, 2, 28, 21, tzinfo=UTC)


def incident_values(available_dc_mw: float) -> dict[str, Any]:
    """Panels out from the local midnight of 1 March 2026, under the first row of 121.08 MWp."""
    return {
        "kind": "panels",
        "title": "Unavailable panels",
        "notes": "",
        "starts_at": FIRST_OUT,
        "ends_at": None,
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": available_dc_mw,
    }


def test_a_panel_figure_is_below_the_first_days_panels_and_stays_absolute(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scope = (
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
    )
    with raises_code("incident_capacity_exceeded"):
        save_incident(*scope, **incident_values(121.08))
    incident = save_incident(*scope, **incident_values(60))
    result = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert result.status_code == 200, result.content
    incident.refresh_from_db()
    assert incident.available_dc_mw == 60
    rows = capacity_rows(capacity_of(site.plant))
    assert dated_facts_in_service(
        rows, live_partial_outages(site.plant.pk), "Europe/Istanbul", MeasurementBasis.NET_EXPORT
    ) == (
        DatedFacts(EARLIEST, 121.08, 93.01),
        DatedFacts(date(2026, 3, 1), 60, 93.01),
        DatedFacts(STEP, 60, 100),
    )


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf"), float("nan")])
def test_a_panel_record_requires_a_positive_finite_value(
    capacity_site: CapacitySite,
    value: float,
) -> None:
    site = capacity_site
    incident = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        **incident_values(60),
    )
    with (
        pytest.raises(IntegrityError, match="plantincident_effect_shape_chk"),
        transaction.atomic(),
    ):
        PlantIncident.objects.filter(pk=incident.pk).update(available_dc_mw=value)
    incident.refresh_from_db()
    assert incident.available_dc_mw == 60


def test_production_plausibility_uses_the_ceiling_on_each_observed_day(
    capacity_site: CapacitySite,
) -> None:
    configuration = capacity_site.plant.current_configuration
    assert configuration is not None
    before, after = (datetime(2026, 3, day, 10, tzinfo=UTC) for day in (1, 9))
    rows = [
        PreparedChange(start, start + HOUR, Decimal(120), "valid", "operator", False, None)
        for start in (before, after)
    ]
    assert capacity_warnings(configuration, rows) == [
        {"code": "energy_exceeds_capacity", "starts_at": before, "ends_at": before + HOUR}
    ]


def test_workspace_console_displays_the_current_row_panel_capacity(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    operator, _ = verified_admin()
    url = reverse("admin:workspace_tenant", args=(site.system.tenant.pk,))
    response = operator.get(url)
    assert response.status_code == 200, response.content
    assert b"130.48" in response.content


def test_a_capacity_list_that_starts_after_the_plants_today_shows_no_panel_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(TODAY, 100, 130)])
    Region.objects.filter(pk=site.system.region.pk).update(timezone="Pacific/Pago_Pago")
    operator, _ = verified_admin()
    response = operator.get(reverse("admin:workspace_tenant", args=(site.system.tenant.pk,)))
    assert response.status_code == 200, response.content
    assert (
        b'<td data-label="Panel capacity (MWp)"><span class="muted">Not set</span></td>'
        in response.content
    )


def test_a_purge_stopped_after_a_trashed_plants_capacity_keeps_the_workspace_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(date(2026, 1, 5), 40, 57.25)])
    trashed = sibling_plant(site.system)
    trash_region(Member(site.system.member), site.system.tenant.pk, trashed.region_id)

    def stop_after_capacity(queryset: Any, budget: Any) -> None:
        _delete(queryset, budget)
        if queryset.model is PlantCapacity:
            raise _BudgetSpentError

    monkeypatch.setattr("pyracast.trash._delete", stop_after_capacity)
    assert purge_expired(MORNING + RETENTION) == {"regions": 0, "plants": 0}
    assert Plant.objects.filter(pk=trashed.pk).exists()
    assert not PlantCapacity.objects.filter(plant=trashed).exists()
    operator, _ = verified_admin()
    response = operator.get(reverse("admin:workspace_tenant", args=(site.system.tenant.pk,)))
    assert response.status_code == 200, response.content
    assert b"57.25" in response.content


def test_production_before_the_earliest_row_has_no_warning(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration = site.plant.current_configuration
    assert configuration is not None
    day = EARLIEST - DAY
    start = datetime.combine(day, datetime.min.time(), UTC) + 10 * HOUR
    change = PreparedChange(start, start + HOUR, Decimal(500), "valid", "operator", False, None)
    assert capacity_warnings(configuration, [change]) == []


def test_moments_before_the_capacity_list_select_nothing(capacity_site: CapacitySite) -> None:
    site = capacity_site
    before = MORNING - 5 * DAY
    assert read_selection(site.plant, before) is None
    with pytest.raises(CommandError, match=r"The plant has no capacity list."):
        list(retrospective_lines(site.plant, [], stored=False, now=before))


def test_stored_outage_evidence_needs_a_positive_panel_figure(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    incident = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        **incident_values(60),
    )
    revision = incident.revisions.get()
    stored_again(revision, snapshot={**revision.snapshot, "available_dc_mw": 0})
    start = datetime(2026, 3, 1, tzinfo=UTC)
    with pytest.raises(DamagedStoredDataError) as damage:
        select_incidents(site.plant.pk, start, start + DAY, MORNING)
    assert (damage.value.kind, damage.value.fault) == ("incident_revision", "ValueError")


def test_rules_for_a_missing_capacity_pin() -> None:
    tracking = PlantConfiguration(timezone="UTC")
    assert (
        refusal(tracking, None, PlantMethodFacts(), Region(), MORNING.date())
        == MethodIssueStatus.FACTS_INCOMPLETE
    )
# Run once beside this change.
