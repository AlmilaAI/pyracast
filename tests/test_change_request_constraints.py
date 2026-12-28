from datetime import timedelta
from typing import Any

import pytest
from django.db import IntegrityError, transaction
from django.db.models import F

from pyracast.accounts.authorization import Member
from pyracast.change_requests.models import ChangeRequest, ChangeRequestStatus, IncidentChange
from pyracast.change_requests.operations import reject_request
from pyracast.db import violated_constraint
from pyracast.incidents.models import IncidentKind, OutageEffect
from tests.support.change_request_boundaries import (
    incident_request,
    make_request_case,
    production_request,
)

pytestmark = pytest.mark.django_db(transaction=True)


def refusal(write: Any) -> str | None:
    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        write()
    return violated_constraint(raised.value)


def test_a_rejection_keeps_its_reason_and_the_database_refuses_one_without(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = make_request_case(monkeypatch)
    request = production_request(case)
    reject_request(
        Member(case.system.member),
        case.system.tenant.pk,
        request.pk,
        reason="  Meter was replaced  ",
    )
    rows = ChangeRequest.objects.filter(pk=request.pk)
    assert rows.values_list("status", "decision_reason").get() == (
        ChangeRequestStatus.REJECTED,
        "Meter was replaced",
    )

    assert refusal(lambda: rows.update(decision_reason="")) == "changerequest_decision_reason_chk"


@pytest.mark.parametrize("offset", [timedelta(0), timedelta(hours=-1)], ids=["equal", "earlier"])
def test_the_database_refuses_an_incident_proposal_that_ends_before_it_starts(
    offset: timedelta, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_request_case(monkeypatch)
    rows = IncidentChange.objects.filter(request=incident_request(case))
    assert rows.values_list("ends_at", flat=True).get() is None

    assert (
        refusal(lambda: rows.update(ends_at=F("starts_at") + offset))
        == "incidentchange_ends_at_chk"
    )
    rows.update(ends_at=F("starts_at") + timedelta(minutes=1))


@pytest.mark.parametrize("title", ["", "Inverter 2"])
@pytest.mark.parametrize("ended", [False, True], ids=["ongoing", "ended"])
@pytest.mark.parametrize("effect", OutageEffect.values)
def test_the_database_keeps_an_outage_proposal_with_and_without_a_title(
    effect: str, ended: bool, title: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_request_case(monkeypatch)
    rows = IncidentChange.objects.filter(request=incident_request(case))
    grid = effect == OutageEffect.GRID_LIMIT
    rows.update(
        effect=effect,
        kind=IncidentKind.GRID if grid else IncidentKind.INVERTER,
        grid_limit_mw=0 if grid else None,
        stations_out=[1] if effect == OutageEffect.STATIONS_OUT else [],
        available_dc_mw=5 if effect == OutageEffect.REDUCED_CAPACITY else None,
        ends_at=F("starts_at") + timedelta(hours=1) if ended else None,
        title=title,
    )

    assert rows.get().title == title
    assert refusal(lambda: rows.update(starts_at=None)) == "incidentchange_values_chk"
    if grid:
        assert refusal(lambda: rows.update(kind="")) == "incidentchange_effect_shape_chk"
        assert refusal(lambda: rows.update(grid_limit_mw=None)) == "incidentchange_effect_shape_chk"
        assert refusal(lambda: rows.update(kind="inverter")) == "incidentchange_effect_shape_chk"
    else:
        assert refusal(lambda: rows.update(kind="")) == "incidentchange_values_chk"
        assert refusal(lambda: rows.update(grid_limit_mw=0)) == "incidentchange_effect_shape_chk"


def test_database_check_constraints_reject_negative_and_overflow_change_item_energy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from decimal import Decimal

    from django.db import DataError, connection

    from pyracast.change_requests.models import ProductionChangeItem

    case = make_request_case(monkeypatch)
    request = production_request(case)
    item = ProductionChangeItem.objects.get(request=request)

    assert (
        refusal(
            lambda: ProductionChangeItem.objects.filter(pk=item.pk).update(energy_mwh=-0.000001)
        )
        == "productionchangeitem_energy_mwh_chk"
    )
    with (
        pytest.raises((IntegrityError, DataError)),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "UPDATE change_requests_productionchangeitem SET energy_mwh = %s WHERE id = %s",
            [Decimal("1000000000"), item.pk],
        )
    assert (
        refusal(
            lambda: ProductionChangeItem.objects.filter(pk=item.pk).update(
                baseline_energy_mwh=-0.000001
            )
        )
        == "productionchangeitem_baseline_energy_mwh_chk"
    )
    with (
        pytest.raises((IntegrityError, DataError)),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "UPDATE change_requests_productionchangeitem "
            "SET baseline_energy_mwh = %s WHERE id = %s",
            [Decimal("1000000000"), item.pk],
        )

    ProductionChangeItem.objects.filter(pk=item.pk).update(
        energy_mwh=Decimal("999999999.999999"),
        baseline_energy_mwh=Decimal("0.000000"),
    )
    item.refresh_from_db()
    assert item.energy_mwh == Decimal("999999999.999999")
    assert item.baseline_energy_mwh == Decimal("0.000000")
    ProductionChangeItem.objects.filter(pk=item.pk).update(baseline_energy_mwh=None)
    item.refresh_from_db()
    assert item.baseline_energy_mwh is None
