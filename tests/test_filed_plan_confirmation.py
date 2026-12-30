from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.filed_plans import DAY, HOUR, declaration, filed_url, signed_in
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant]:
    return make_plant(monkeypatch)


def submit(client: Client, path: str, data: dict[str, Any], status: int = 200) -> dict[str, Any]:
    response = client.post(path, data, content_type="application/json")
    assert response.status_code == status, response.content
    return cast(dict[str, Any], response.json())


def withdrawal(revision: int) -> dict[str, Any]:
    return {"target_date": DAY.isoformat(), "expected_revision": revision}


def test_revision_chain_and_conflicts(desk: tuple[System, Plant]) -> None:
    system, plant = desk
    viewer = User.objects.create(username="trader", first_name="Deniz", last_name="Kaya")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    client, admin = signed_in(viewer), signed_in(system.member)
    path = filed_url(plant)
    retract = path + "retract/"

    def current() -> dict[str, Any]:
        return cast(dict[str, Any], admin.get(path, {"date": DAY.isoformat()}).json())

    empty = current()
    assert (empty["status"], empty["revision"], empty["action"], empty["hours"]) == (
        "none",
        0,
        None,
        [],
    )
    for url, body in ((path, declaration(revision=1)), (retract, withdrawal(1))):
        error = submit(client, url, body, 409)
        assert error["code"] == "filed_plan_conflict"
        assert error["current"] == empty
    first = submit(
        client, path, declaration(revision=0) | {"declared_filed_at": "2026-11-07T21:00Z"}
    )
    assert (first["status"], first["outcome"], first["revision"]) == ("confirmed", "recorded", 1)
    assert first["recorded_by"] == "Deniz Kaya"
    assert first["total_mwh"] == 29.629608
    assert first["declared_filed_at"] == "2026-11-07T21:00:00Z"
    assert first["hours"][0] == {
        "starts_at": "2026-11-07T21:00:00Z",
        "ends_at": "2026-11-07T22:00:00Z",
        "energy_mwh": 1.234567,
    }
    assert current() == first | {"outcome": None}
    assert submit(admin, path, declaration("2"), 409)["current"] == current()
    revised = submit(admin, path, declaration("2", 1))
    assert (revised["revision"], revised["outcome"], revised["recorded_by"]) == (
        2,
        "revised",
        system.member.username,
    )
    for expected in (None, 1, 2):
        retry = declaration("2.000000", expected)
        retry["hours"].reverse()
        assert submit(client, path, retry) == revised | {"outcome": "unchanged"}
    for url, body in (
        (path, declaration("2", 0)),
        (path, declaration("3", 1)),
        (retract, withdrawal(1)),
    ):
        assert submit(client, url, body, 409)["current"] == current()
    removed = submit(client, retract, withdrawal(2))
    assert (
        removed["status"],
        removed["outcome"],
        removed["revision"],
        removed["hours"],
        removed["total_mwh"],
    ) == ("retracted", "retracted", 3, [], None)
    assert current() == removed | {"outcome": None}
    for expected in (2, 3):
        assert submit(admin, retract, withdrawal(expected)) == removed | {"outcome": "unchanged"}
    assert submit(admin, retract, withdrawal(1), 409)["current"] == current()
    assert submit(admin, path, declaration("2", 2), 409)["current"] == current()
    again = submit(admin, path, declaration("2", 3))
    assert (again["revision"], again["outcome"]) == (4, "recorded")
    assert submit(admin, retract, withdrawal(4))["revision"] == 5
    assert submit(client, path, declaration())["revision"] == 6
    rows = list(plant.filed_plan_confirmations.order_by("revision"))
    assert [r.supersedes_id for r in rows] == [None, *(r.pk for r in rows[:-1])]
    assert [r.hour_count for r in rows] == [24, 24, 0, 24, 0, 24]
    assert rows[0].hours.earliest("starts_at").energy_mwh == Decimal("1.234567")
    assert rows[0].recorded_by == viewer
    assert rows[1].content_sha256 == rows[3].content_sha256
    for query, changes in (
        (plant.filed_plan_confirmations.all(), {"action": "retracted"}),
        (rows[0].hours.all(), {"energy_mwh": 0}),
    ):
        with pytest.raises(IntegrityError) as error_info:
            query.update(**changes)
        assert getattr(error_info.value.__cause__, "sqlstate", None) == "23514"


@pytest.mark.parametrize("same", [True, False])
def test_simultaneous_submissions(desk: tuple[System, Plant], same: bool) -> None:
    system, plant = desk
    path = filed_url(plant)
    barrier = Barrier(2)

    trader = User.objects.create(username="trader")
    Membership.objects.create(user=trader, tenant=system.tenant, role=WorkspaceRole.VIEWER)

    def post(actor: User, value: str) -> tuple[int, str]:
        try:
            client = signed_in(actor)
            barrier.wait(timeout=10)
            response = client.post(path, declaration(value), content_type="application/json")
            return response.status_code, response.json().get("outcome", response.json().get("code"))
        finally:
            connection.close()

    with ThreadPoolExecutor(2) as pool:
        answers = set(
            pool.map(post, (system.member, trader), ("1", "1" if same else "2"), timeout=25)
        )
    assert answers == {
        (200, "recorded"),
        (200, "unchanged") if same else (409, "filed_plan_conflict"),
    }
    assert plant.filed_plan_confirmations.count() == 1


def test_scope(desk: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = desk
    other, foreign = make_plant(monkeypatch, label="other")
    path = filed_url(plant)
    for actor, status in ((None, 401), (other.member, 403), (system.admin, 403)):
        client = signed_in(actor) if actor else Client()
        assert client.get(path, {"date": DAY.isoformat()}).status_code == status
        for url, data in ((path, declaration()), (path + "retract/", withdrawal(1))):
            refusal = submit(client, url, data, status)
            if actor:
                assert refusal["code"] == "membership_required"
    client = signed_in(system.member)
    for invalid in (
        path.replace(f"plants/{plant.pk}", f"plants/{foreign.pk}"),
        path.replace(f"regions/{plant.region_id}", f"regions/{foreign.region_id}"),
    ):
        assert submit(client, invalid, declaration(), 404)["code"] == "not_found"
        assert client.get(invalid, {"date": DAY.isoformat()}).status_code == 404
    assert not plant.filed_plan_confirmations.exists()
    assert not foreign.filed_plan_confirmations.exists()


@pytest.mark.parametrize(
    ("day", "offset", "count"),
    [(date(2015, 3, 29), 2, 23), (date(2015, 11, 8), 3, 25), (DAY, 3, 24)],
)
def test_real_istanbul_day(desk: tuple[System, Plant], day: date, offset: int, count: int) -> None:
    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    body = declaration(day=day, offset=offset, count=count)
    wrong = declaration(day=day, offset=offset, count=24 if count != 24 else 23)
    assert "hours" in submit(client, path, wrong, 400)["fields"]
    assert (
        "hours" in submit(client, path, body | {"hours": [body["hours"][0]] * count}, 400)["fields"]
    )
    saved = submit(client, path, body)
    assert [h["starts_at"] for h in saved["hours"]] == [
        h["starts_at"].replace("+00:00", "Z") for h in body["hours"]
    ]


def test_input_validation(desk: tuple[System, Plant]) -> None:
    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    copied = {
        "forecast_id": 99999,
        "figure_stamp": "a" * 16,
        "copied_at": NOW.isoformat(),
        "copied_from_trial": False,
    }
    for body, field in [
        (declaration("1000"), "hours"),
        (declaration("-1"), "hours"),
        (declaration("1.1234567"), "hours"),
        (declaration() | {"declared_filed_at": "2026-11-07T21:00:01Z"}, "declared_filed_at"),
        (
            declaration(day=NOW.date() + timedelta(days=1))
            | {"declared_filed_at": (NOW + HOUR).isoformat()},
            "declared_filed_at",
        ),
        (declaration() | {"action": "copied_forecast"}, "copied_figure"),
        (declaration() | {"copied_figure": copied}, "copied_figure"),
        (
            declaration() | {"action": "copied_forecast", "copied_figure": copied},
            "copied_figure.forecast_id",
        ),
    ]:
        answer = submit(client, path, body, 400)
        assert answer["code"] == "invalid_request"
        assert any(key.startswith(field) for key in answer["fields"]), answer
    for day in (date(1999, 12, 31), NOW.date() + timedelta(days=15)):
        assert submit(client, path, declaration(day=day), 400)["code"] == "date_out_of_range"
    assert not plant.filed_plan_confirmations.exists()


def test_only_eligible_configurations(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.method_issues import HISTORY_FROM
    from tests.support.updated_forecast_mail import mail_plant

    site = mail_plant(monkeypatch, small=True)
    plant = site.facts.plant
    path, client = filed_url(plant), signed_in(site.system.member)
    assert submit(client, path, declaration(), 400)["code"] == "invalid_request"
    before = declaration(day=HISTORY_FROM - timedelta(days=1))
    assert "target_date" in submit(client, path, before, 400)["fields"]
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    assert submit(client, path, declaration(), 400)["code"] == "configuration_unavailable"


def test_delayed_commit_and_recovery(
    desk: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.filed_plan import (
        active_filed_plan_confirmations,
        publish_filed_plan_availability,
        reconcile_filed_plan_availability,
    )

    system, plant = desk
    path, client = filed_url(plant), signed_in(system.member)

    def visible(hours: int) -> list[int]:
        return list(
            active_filed_plan_confirmations(
                plant, DAY, DAY, known_by=NOW + hours * HOUR
            ).values_list("revision", flat=True)
        )

    with transaction.atomic():
        submit(client, path, declaration())
        assert plant.filed_plan_confirmations.get().available_at is None
        assert publish_filed_plan_availability(plant.pk) == reconcile_filed_plan_availability() == 0
        assert visible(1) == []
        monkeypatch.setattr(timezone, "now", lambda: NOW + 2 * HOUR)
    assert visible(1) == []
    assert visible(2) == [1]
    with transaction.atomic():
        submit(client, path, declaration("3", 1))
        assert visible(3) == [1]
        monkeypatch.setattr(timezone, "now", lambda: NOW + 4 * HOUR)
    assert visible(3) == [1]
    assert visible(4) == [2]
    with transaction.atomic():
        submit(client, path + "retract/", withdrawal(2))
        transaction.set_rollback(True)
    assert plant.filed_plan_confirmations.count() == 2
    with monkeypatch.context() as interrupted:
        interrupted.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        monkeypatch.setattr(timezone, "now", lambda: NOW + 5 * HOUR)
        submit(client, path + "retract/", withdrawal(2))
    assert visible(6) == [2]
    assert reconcile_filed_plan_availability(clock=lambda: NOW) == 1
    assert visible(4) == [2]
    assert visible(5) == []
    assert reconcile_filed_plan_availability() == 0
    assert publish_filed_plan_availability(plant.pk) == 0
    assert publish_filed_plan_availability(plant.pk + 100) == 0


@pytest.mark.parametrize("matching", [True, False])
def test_copied_forecast_preserves_display_and_only_verified_provenance(
    monkeypatch: pytest.MonkeyPatch, matching: bool
) -> None:
    from tests.support.method_email import TOMORROW
    from tests.support.notifications import SLOT
    from tests.support.updated_forecast_mail import lowered_version, mail_plant

    site = mail_plant(monkeypatch)
    plant = site.facts.plant
    client = signed_in(site.system.member)
    path = filed_url(plant)
    row = site.publish(SLOT - HOUR, power=12.345678)
    outage = site.outage(SLOT - timedelta(minutes=30))
    version = lowered_version(row, SLOT - timedelta(minutes=10), outages=(outage,))
    site.at(SLOT)
    forecast = client.get(
        path.replace("filed-plan/", "forecast/"), {"date": TOMORROW.isoformat()}
    ).json()
    assert forecast["selection"]["forecast_id"] == row.pk
    stamp = forecast["figure_stamp"] if matching else "a" * 16
    body = declaration("0", day=TOMORROW)
    body["hours"][9]["energy_mwh"] = "11.111"
    copied = {
        "forecast_id": row.pk,
        "figure_stamp": stamp,
        "copied_at": forecast["as_of"],
        "copied_from_trial": True,
    }
    body.update(action="copied_forecast", copied_figure=copied)
    saved = submit(client, path, body)
    assert saved["copied_from_trial"]
    assert saved["total_mwh"] == 11.111
    site.cancel(outage, SLOT + HOUR)
    lowered_version(row, SLOT + 2 * HOUR, number=2)
    site.at(SLOT + 3 * HOUR)
    assert submit(client, path, body) == saved | {"outcome": "unchanged"}
    stored = plant.filed_plan_confirmations.get()
    assert stored.method_issue_id == row.pk
    assert stored.figure_stamp == stamp
    assert stored.method_issue_version_id == (version.pk if matching else None)
    assert stored.incident_revision_ids == (version.incident_revision_ids if matching else [])
    assert list(stored.hours.order_by("starts_at"))[9].energy_mwh == Decimal("11.111000")


def test_explicit_null_is_valid_for_entered_values_only() -> None:
    from pyracast.plants.filed_plan_api import FiledPlanConfirmInput

    data = declaration() | {"declared_filed_at": None, "copied_figure": None}
    entered = FiledPlanConfirmInput(data=data)
    assert entered.is_valid(), entered.errors
    copied = FiledPlanConfirmInput(data=data | {"action": "copied_forecast"})
    assert not copied.is_valid()
    assert set(copied.errors) == {"copied_figure"}


def test_same_numbers_under_a_new_meter_identity_need_an_explicit_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.metering import PROVIDER_PLANT, connect, unconnected

    system, plant = unconnected(monkeypatch)
    client, path = signed_in(system.member), filed_url(plant)
    submit(client, path, declaration())
    connect(plant, system.admin)
    assert submit(client, path, declaration(), 409)["current"]["revision"] == 1
    assert submit(client, path, declaration(revision=1))["outcome"] == "revised"
    first, second = plant.filed_plan_confirmations.order_by("revision")
    assert first.plant_eic == ""
    assert second.plant_eic == PROVIDER_PLANT.eic
    assert first.content_sha256 != second.content_sha256


def test_cutoff_for_a_plant_with_forecasts_off(desk: tuple[System, Plant]) -> None:
    from pyracast.regions.models import Region

    system, plant = desk
    Region.objects.filter(pk=plant.region_id).update(delivery_ends_at=NOW - 2 * timedelta(days=1))
    client, path = signed_in(system.member), filed_url(plant)
    assert submit(client, path, declaration(day=NOW.date()), 400)["code"] == "date_out_of_range"
    assert submit(client, path, declaration(day=DAY))["revision"] == 1


def test_database_checks_the_predecessor_and_counts_hours_at_commit(
    desk: tuple[System, Plant],
) -> None:
    from pyracast.plants.models import FiledPlanConfirmation
    from tests.support.filed_plans import record_for

    system, plant = desk
    first = record_for(plant, system.member)
    for day, revision, reason in (
        (DAY + timedelta(days=1), 2, "Invalid filed plan predecessor"),
        (DAY, 3, "Invalid filed plan predecessor"),
        (DAY, 2, "Incomplete filed plan"),
    ):
        with pytest.raises(IntegrityError, match=reason), transaction.atomic():
            FiledPlanConfirmation.objects.create(
                plant=plant,
                configuration=first.configuration,
                target_date=day,
                revision=revision,
                supersedes=first,
                action=first.action,
                measurement_basis=first.measurement_basis,
                recorded_at=NOW,
                recorded_by=system.member,
                hour_count=24,
                content_sha256="a" * 64,
            )
    assert plant.filed_plan_confirmations.count() == 1
    with pytest.raises(IntegrityError, match="immutable"):
        plant.filed_plan_confirmations.update(available_at=NOW + HOUR)


def test_only_an_explicit_current_revision_can_correct_the_filing_time(
    desk: tuple[System, Plant],
) -> None:
    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    submit(client, path, declaration())
    first = "2026-11-07T19:00:00Z"
    correction = "2026-11-07T20:00:00Z"
    for revision, stamp in enumerate((first, correction), start=1):
        saved = submit(client, path, declaration(revision=revision) | {"declared_filed_at": stamp})
        assert (saved["revision"], saved["outcome"], saved["declared_filed_at"]) == (
            revision + 1,
            "revised",
            stamp,
        )
    for expected, value in ((None, first), (2, first), (3, None), (3, correction)):
        retry = declaration(revision=expected) | {"declared_filed_at": value}
        assert submit(client, path, retry) == saved | {"outcome": "unchanged"}


@pytest.mark.parametrize("change", ["delivery", "regime"])
def test_members_can_still_read_and_withdraw_after_eligibility_changes(
    desk: tuple[System, Plant], change: str
) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.plants.models import LicenceKind, RegimeOrigin, SellerKind
    from pyracast.plants.regime import InitialRegime, declare_initial_regime
    from pyracast.regions.models import Region

    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    day = NOW.date() + timedelta(days=1)
    saved = submit(client, path, declaration(day=day))
    if change == "delivery":
        Region.objects.filter(pk=plant.region_id).update(delivery_ends_at=NOW - timedelta(days=30))
    else:
        declare_initial_regime(
            system.member,
            plant,
            plant.region,
            InitialRegime(
                licence_kind=LicenceKind.UNLICENSED,
                seller=SellerKind.INCUMBENT_SUPPLIER,
                feeds_consumer_at_connection_point=False,
            ),
            DAY,
            origin=RegimeOrigin.WORKSPACE,
        )
    submit(client, path, declaration("2", 1, day=day), 400)
    assert client.get(path, {"date": day.isoformat()}).json() == saved | {"outcome": None}
    removed = submit(client, path + "retract/", withdrawal(1) | {"target_date": day.isoformat()})
    assert removed["outcome"] == "retracted"
    with CaptureQueriesContext(connection) as queries:
        assert client.get(path, {"date": day.isoformat()}).json() == removed | {"outcome": None}
    assert not any("plants_filedplanconfirmationhour" in q["sql"] for q in queries)


def test_hours_never_show_negative_zero(
    desk: tuple[System, Plant],
) -> None:
    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    body = declaration("-0")
    body["hours"][1]["energy_mwh"] = "-0.000000"
    for answer in (submit(client, path, body), client.get(path, {"date": DAY.isoformat()}).json()):
        assert {str(h["energy_mwh"]) for h in answer["hours"]} == {"0.0"}


def test_repeated_or_invalid_dates_name_the_query_field(desk: tuple[System, Plant]) -> None:
    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    for value in (["2026-11-07", "2026-11-08"], "2026-02-30"):
        response = client.get(path, {"date": value})
        assert response.status_code == 400
        assert set(response.json()["fields"]) == {"date"}


def test_reconcile_publishes_a_confirmation_after_a_missed_callback(
    desk: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.orchestration.reconcile import reconcile

    system, plant = desk
    client, path = signed_in(system.member), filed_url(plant)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        submit(client, path, declaration())
    row = plant.filed_plan_confirmations.get()
    assert row.available_at is None
    reconcile(NOW)
    row.refresh_from_db()
    assert row.available_at == NOW


def test_copied_forecast_must_belong_to_the_plant_even_on_a_retry(
    desk: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.method_email import TOMORROW
    from tests.support.notifications import SLOT
    from tests.support.updated_forecast_mail import mail_plant

    system, plant = desk
    other = mail_plant(monkeypatch, label="other")
    foreign = other.publish(SLOT - HOUR)
    other.at(SLOT)
    client, path = signed_in(system.member), filed_url(plant)
    body = declaration(day=TOMORROW)
    submit(client, path, body)
    for forecast_id in (foreign.pk, foreign.pk + 1):
        copied = {
            "forecast_id": forecast_id,
            "figure_stamp": "a" * 16,
            "copied_at": SLOT.isoformat(),
            "copied_from_trial": False,
        }
        body.update(action="copied_forecast", expected_revision=1, copied_figure=copied)
        error = submit(client, path, body, 400)
        assert error["code"] == "invalid_request"
        assert "copied_figure.forecast_id" in error["fields"]
    assert plant.filed_plan_confirmations.count() == 1


def test_damaged_forecast_refuses_a_copy_without_saving(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.support.invariants import stored_again
    from tests.support.method_email import TOMORROW
    from tests.support.notifications import SLOT
    from tests.support.updated_forecast_mail import mail_plant

    site = mail_plant(monkeypatch)
    issue = site.publish(SLOT - HOUR)
    assert issue.payloads
    issue.payloads["60"]["intervals"] = "damaged"
    stored_again(issue)
    site.at(SLOT)
    plant = site.facts.plant
    client, path = signed_in(site.system.member), filed_url(plant)
    body = declaration(day=TOMORROW)
    copied = {
        "forecast_id": issue.pk,
        "figure_stamp": "a" * 16,
        "copied_at": SLOT.isoformat(),
        "copied_from_trial": False,
    }
    body.update(action="copied_forecast", copied_figure=copied)
    assert submit(client, path, body, 400)["code"] == "calculation_out_of_range"
    assert "step=filed_plan" in caplog.text
    assert not plant.filed_plan_confirmations.exists()


def test_forecast_from_another_plant_is_rejected_at_insert(
    desk: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.plants.models import FiledPlanAction
    from tests.support.method_email import TOMORROW
    from tests.support.notifications import SLOT
    from tests.support.updated_forecast_mail import mail_plant

    system, plant = desk
    foreign = mail_plant(monkeypatch, label="other").publish(SLOT - HOUR)
    assert plant.current_configuration
    with (
        transaction.atomic(),
        pytest.raises(IntegrityError, match="Invalid filed plan forecast") as error,
    ):
        plant.filed_plan_confirmations.create(
            configuration=plant.current_configuration,
            target_date=TOMORROW,
            revision=1,
            action=FiledPlanAction.COPIED_FORECAST,
            measurement_basis=plant.current_configuration.measurement_basis,
            recorded_at=SLOT,
            recorded_by=system.member,
            hour_count=24,
            content_sha256="a" * 64,
            method_issue=foreign,
        )
    assert getattr(error.value.__cause__, "sqlstate", None) == "23514"


def test_support_visit_reads_but_cannot_record_or_retract_even_when_editing(
    desk: tuple[System, Plant],
) -> None:
    from tests.support.support_visits import editing_on, operator_in_visit, support_headers

    system, plant = desk
    path = filed_url(plant)
    retract = path + "retract/"
    client, visit = operator_in_visit(system.tenant)

    for enable_editing in (False, True):
        if enable_editing:
            editing_on(client, visit)
        headers = support_headers(client, visit)
        read = client.get(path, {"date": DAY.isoformat()}, headers=headers)
        assert read.status_code == 200, read.content
        assert read.json()["status"] == "none"
        for url, body in ((path, declaration()), (retract, withdrawal(1))):
            refusal = client.post(url, body, content_type="application/json", headers=headers)
            assert refusal.status_code == 403, refusal.content
            assert refusal.json()["code"] == "permission_denied"
    assert not plant.filed_plan_confirmations.exists()


def test_today_after_noon_records_and_corrects_all_hours_including_elapsed(
    desk: tuple[System, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, time

    from pyracast.epias import TIMEZONE

    system, plant = desk
    today = NOW.astimezone(TIMEZONE).date()
    after_noon = datetime.combine(today, time(13, 30), TIMEZONE)
    monkeypatch.setattr(timezone, "now", lambda: after_noon)

    viewer = User.objects.create(username="today-viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    viewer_client = signed_in(viewer)
    admin_client = signed_in(system.member)
    path = filed_url(plant)

    body = declaration("0", day=today, revision=0)
    body["hours"][9]["energy_mwh"] = "12.500"
    body["hours"][12]["energy_mwh"] = "28.000"
    saved = submit(viewer_client, path, body)
    assert (saved["status"], saved["outcome"], saved["revision"]) == ("confirmed", "recorded", 1)
    assert saved["declared_filed_at"] is None
    assert len(saved["hours"]) == 24
    assert saved["hours"][9]["energy_mwh"] == 12.5
    assert saved["hours"][12]["energy_mwh"] == 28.0

    revised_body = declaration("0", day=today, revision=1)
    revised_body["hours"][9]["energy_mwh"] = "12.500"
    revised_body["hours"][12]["energy_mwh"] = "27.800"
    revised = submit(admin_client, path, revised_body)
    assert (revised["status"], revised["outcome"], revised["revision"]) == (
        "confirmed",
        "revised",
        2,
    )
    assert revised["hours"][12]["energy_mwh"] == 27.8
