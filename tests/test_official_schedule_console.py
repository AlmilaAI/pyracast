from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time
from decimal import Decimal
from re import DOTALL, findall, search
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.messages import get_messages
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from pyracast.epias import TIMEZONE
from pyracast.metering import official_schedule_status
from pyracast.metering.models import (
    EpiasJobStatus,
    OfficialScheduleBasis,
    OfficialScheduleDiscoveryError,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_scheduler import DAY
from pyracast.metering.official_schedules import official_schedule_hours, revoke_official_schedule
from pyracast.plants.capacity import current_capacity
from pyracast.plants.models import MeasurementBasis, ProductionImport, ProductionImportUnit
from tests.support.api import verified_admin
from tests.support.budgets import captured_statements
from tests.support.customer_ranks import only_pyracast_looks
from tests.support.domain import NOW
from tests.support.metering import connected
from tests.support.official_schedule import (
    automatic_mapping,
    record_basis,
    record_link,
    stored_snapshot,
)
from tests.support.plant_operations import make_plant

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TODAY = NOW.astimezone(TIMEZONE).date()
GRID = MeasurementBasis.NET_EXPORT
INVERTER = MeasurementBasis.AC_GENERATION
BASIS_ITEM = "Confirm what the plan measures"
MISSED_ITEM = "Plans not received"
FIRST = TODAY - 9 * DAY


@pytest.fixture
def console(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Client, str, OfficialScheduleMapping]:
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, FIRST, NOW)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    return client, url, mapping


def _label(day: date) -> str:
    return date_format(day, "j M Y")


def _days(first: date, count: int) -> tuple[date, ...]:
    return tuple(first + i * DAY for i in range(count))


def _store_plans(mapping: OfficialScheduleMapping, *days: date) -> list[OfficialScheduleSnapshot]:
    return [stored_snapshot(mapping, day, NOW) for day in days]


def _store_hours(snapshots: Iterable[OfficialScheduleSnapshot]) -> None:
    OfficialScheduleHour.objects.bulk_create(
        OfficialScheduleHour(
            snapshot=snapshot,
            interval_start=datetime.combine(snapshot.target_date, time.min, TIMEZONE),
            planned_mwh=Decimal("1"),
        )
        for snapshot in snapshots
    )


def _page(response: _MonkeyPatchedWSGIResponse) -> str:
    return response.content.decode()


def _receipt(response: _MonkeyPatchedWSGIResponse) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _confirm(
    client: Client, url: str, mapping: OfficialScheduleMapping, **data: str
) -> _MonkeyPatchedWSGIResponse:
    return client.post(url, {"action": "confirm_stored_basis", "mapping": mapping.pk, **data})


def _record(
    mapping: OfficialScheduleMapping,
    day: date,
    basis: MeasurementBasis = GRID,
    *,
    when: datetime = NOW,
) -> OfficialScheduleBasis:
    revision = mapping.connection_revision
    assert revision is not None
    operator = revision.connection.connected_by
    assert operator is not None
    return record_basis(
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=day,
            measurement_basis=basis,
            confirmed_by=operator,
            confirmed_at=when,
        )
    )


def _job(
    mapping: OfficialScheduleMapping,
    day: date,
    status: EpiasJobStatus = EpiasJobStatus.FAILED,
    **fields: object,
) -> OfficialScheduleJob:
    if status == EpiasJobStatus.PENDING:
        return OfficialScheduleJob.objects.create(
            mapping=mapping, target_date=day, available_at=NOW, **fields
        )
    assert status == EpiasJobStatus.FAILED
    return OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=day,
        available_at=NOW,
        status=EpiasJobStatus.FAILED,
        **fields,
    )


@pytest.mark.parametrize("later", [False, True])
def test_unconfirmed_stored_plans_put_the_basis_choice_first(
    console: tuple[Client, str, OfficialScheduleMapping], later: bool
) -> None:
    client, url, mapping = console
    _store_plans(mapping, *_days(TODAY - 5 * DAY, 3))
    if later:
        _record(mapping, TODAY + DAY)
    html = _page(client.get(url))
    assert "Action needed" in html
    assert html.index("Action needed") < html.index("Past plans")
    assert BASIS_ITEM in html
    assert "3 stored plan days are not compared" in html
    scope = (
        f"Applies to {_label(FIRST)} \u2013 {_label(TODAY)}."
        if later
        else (f"Applies from {_label(FIRST)}.")
    )
    assert scope in html
    assert "What does the plan measure?" in html
    radios = search(
        r"(?s)<fieldset[^>]*>[^<]*<legend[^>]*>What does the plan measure\?.*?</fieldset>",
        html,
    )
    assert radios is not None
    assert radios[0].count('type="radio"') == 2
    assert "checked" not in radios[0]
    assert "Plant meter: Energy delivered to the grid." in html


def test_manual_and_confirmed_different_bases_need_no_confirmation(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, TODAY - DAY)
    _record(mapping, FIRST, INVERTER)
    manual = OfficialScheduleMapping.objects.create(
        plant=mapping.plant, starts_on=TODAY, source="manual"
    )
    _store_plans(manual, TODAY)
    assert BASIS_ITEM not in _page(client.get(url))


@pytest.mark.parametrize("status", [EpiasJobStatus.FAILED, EpiasJobStatus.PENDING])
def test_only_stopped_verification_needs_the_operator(
    monkeypatch: pytest.MonkeyPatch, status: EpiasJobStatus
) -> None:
    _, plant, meter = connected(monkeypatch)
    revision = meter.epiasconnectionrevision_set.get(revision=meter.revision)
    if status == EpiasJobStatus.FAILED:
        ScheduleDiscoveryJob.objects.update_or_create(
            connection_revision=revision,
            defaults={
                "status": EpiasJobStatus.FAILED,
                "last_error": OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
                "available_at": NOW,
            },
        )
    else:
        assert status == EpiasJobStatus.PENDING
        ScheduleDiscoveryJob.objects.update_or_create(
            connection_revision=revision,
            defaults={
                "status": EpiasJobStatus.PENDING,
                "last_error": OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
                "available_at": NOW,
            },
        )
    client, _ = verified_admin()
    html = _page(client.get(reverse("admin:workspace_official_schedules", args=(plant.region_id,))))
    if status == EpiasJobStatus.FAILED:
        assert "Action needed" in html
        assert "The market unit could not be verified." in html
        assert "Past plans" not in html
        assert "Review mapping" in html
        assert "Advanced options" not in html
    else:
        assert "Action needed" not in html
        assert "EP\u0130A\u015e verification is currently unavailable." in html
        assert "Past plans" in html


def test_confirming_stored_basis_is_dateless_and_protects_another_operators_choice(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    days = _days(TODAY - 5 * DAY, 3)
    _store_hours(_store_plans(mapping, *days))
    for _ in range(2):
        response = _confirm(client, url, mapping, basis=GRID)
        assert response.status_code == 302
        assert response.headers["Location"] == url
        assert _receipt(response) == [
            f"Measurement basis confirmed from {_label(FIRST)} for 3 stored plan days."
        ]
        assert mapping.basis_confirmations.get().starts_on == FIRST
        assert BASIS_ITEM not in _page(client.get(url))
    start = datetime.combine(days[0], time.min, TIMEZONE)
    hours = official_schedule_hours(mapping.plant, start, start + 3 * DAY)
    assert [hour.measurement_basis for hour in hours] == [GRID, GRID, GRID]
    stale = _confirm(client, url, mapping, basis=INVERTER)
    assert stale.status_code == 302
    assert stale.headers["Location"] == url
    assert _receipt(stale) == ["This plan was confirmed in the meantime. Nothing was changed."]
    assert mapping.basis_confirmations.get().measurement_basis == GRID


def test_a_missing_basis_preserves_the_item_with_its_error_summary(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, TODAY)
    response = _confirm(client, url, mapping)
    assert response.status_code == 400
    html = _page(response)
    assert BASIS_ITEM in html
    error_link = search(
        r'data-error-summary[^>]*>.*?<a href="#([^"]+)">[^<]*Choose what the plan measures\.',
        html,
        flags=DOTALL,
    )
    assert error_link is not None
    assert search(rf'<input[^>]*type="radio"[^>]*id="{error_link[1]}"', html)
    assert not mapping.basis_confirmations.exists()


def test_dated_basis_confirmation_requires_a_date(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    response = client.post(url, {"action": "confirm_basis", "mapping": mapping.pk, "basis": GRID})
    assert response.status_code == 400
    assert not mapping.basis_confirmations.exists()


def test_advanced_confirmation_receipt_shows_which_stored_days_it_covers(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, *_days(TODAY - 5 * DAY, 3))
    html = _page(client.get(url, {"advanced": "1"}))
    date_input = search(r'<input[^>]+name="starts_on"[^>]+>', html[html.index("confirm_basis") :])
    assert date_input is not None
    assert "required" in date_input[0]
    assert "value=" not in date_input[0]
    later = TODAY + DAY
    response = client.post(
        url, {"action": "confirm_basis", "mapping": mapping.pk, "basis": GRID, "starts_on": later}
    )
    assert response.headers["Location"] == f"{url}?advanced=1"
    assert _receipt(response) == [
        f"Measurement basis confirmed from {_label(later)} for 0 stored plan days."
    ]
    assert "Applies from this date until the next confirmed period." in html
    assert "3 stored plan days are not compared" in _page(client.get(url))
    assert _confirm(client, url, mapping, basis=GRID).status_code == 302
    assert list(
        mapping.basis_confirmations.order_by("starts_on").values_list("starts_on", flat=True)
    ) == [FIRST, later]


def test_dated_confirmation_can_correct_a_basis_for_the_same_effective_date(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_hours(_store_plans(mapping, TODAY))
    _record(mapping, FIRST, when=NOW - DAY)

    response = client.post(
        url,
        {"action": "confirm_basis", "mapping": mapping.pk, "basis": INVERTER, "starts_on": FIRST},
    )
    assert response.status_code == 302
    assert response.headers["Location"] == f"{url}?advanced=1"
    assert _receipt(response) == [
        f"Measurement basis confirmed from {_label(FIRST)} for 1 stored plan day."
    ]
    assert list(
        mapping.basis_confirmations.filter(starts_on=FIRST)
        .order_by("confirmed_at")
        .values_list("measurement_basis", flat=True)
    ) == [GRID, INVERTER]
    start = datetime.combine(TODAY, time.min, TIMEZONE)
    [hour] = official_schedule_hours(mapping.plant, start, start + DAY)
    assert hour.measurement_basis == INVERTER


@pytest.mark.parametrize("closed", [False, True])
def test_effective_periods_agree_with_the_basis_used_for_each_stored_hour(
    console: tuple[Client, str, OfficialScheduleMapping], closed: bool
) -> None:
    client, url, mapping = console
    changed = FIRST + 30 * DAY
    end = FIRST + 35 * DAY if closed else None
    if closed:
        mapping.ends_before = end
        mapping.save(update_fields=("ends_before",))
        record_link(mapping)
    for offset, basis, when in (
        (0, GRID, NOW),
        (10, GRID, NOW),
        (20, INVERTER, NOW - DAY),
        (20, GRID, NOW),
        (30, INVERTER, NOW),
    ):
        _record(mapping, FIRST + offset * DAY, basis, when=when)

    if end is not None:
        _record(mapping, end, GRID)
    periods = official_schedule_status.basis_periods(mapping.basis_confirmations.all(), end)
    assert [(p.first, p.ends_before, p.basis) for p in periods] == [
        (FIRST, changed, GRID),
        (changed, end, INVERTER),
    ]
    days = _days(FIRST - DAY, 42)
    _store_hours(_store_plans(mapping, *days))
    start = datetime.combine(days[0], time.min, TIMEZONE)
    actual = {
        hour.interval_start.astimezone(TIMEZONE).date(): hour.measurement_basis
        for hour in official_schedule_hours(mapping.plant, start, start + 42 * DAY)
    }
    for day in days:
        expected = next(
            (
                p.basis
                for p in periods
                if p.first <= day and (p.ends_before is None or day < p.ends_before)
            ),
            None,
        )
        assert actual.get(day) == expected
    html = _page(client.get(url, {"advanced": "1"}))
    assert f"{_label(FIRST)} \u2013 {_label(changed - DAY)} · Energy delivered to the grid" in html
    assert f"{_label(FIRST + 10 * DAY)} · Energy delivered to the grid" not in html
    assert html.count("\u00b7 Energy delivered to the grid") == 1
    assert html.count("\u00b7 Inverter output") == 1
    if end is None:
        assert f"From {_label(changed)} · Inverter output" in html
    else:
        assert f"{_label(changed)} \u2013 {_label(end - DAY)} · Inverter output" in html
        assert f"From {_label(changed)} · Inverter output" not in html


def test_advanced_collapses_redundant_confirmations_entered_out_of_order(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _record(mapping, TODAY + DAY)
    _record(mapping, FIRST, when=NOW + DAY)
    html = _page(client.get(url, {"advanced": "1"}))
    assert f"From {_label(FIRST)} · Energy delivered to the grid" in html
    assert f"{_label(TODAY + DAY)} · Energy delivered to the grid" not in html
    assert mapping.basis_confirmations.count() == 2


def test_basis_item_query_count_stays_constant_as_stored_days_accumulate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    mapping = automatic_mapping(system, plant, TODAY - 29 * DAY, NOW)
    client, _ = verified_admin()
    url = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    client.get(url)
    counts = []
    for offset, count in ((0, 3), (3, 29)):
        _store_plans(mapping, *_days(mapping.starts_on + offset * DAY, count - offset))
        with captured_statements() as statements:
            html = _page(client.get(url))
            assert BASIS_ITEM in html
            assert f"{count} stored plan days are not compared" in html
        counts.append(len(statements))
    assert counts[0] == counts[1]


@pytest.mark.parametrize("retry", [False, True], ids=["see-missed-days", "retry-missed-days"])
def test_missed_day_query_count_stays_constant_as_more_jobs_require_action(
    console: tuple[Client, str, OfficialScheduleMapping], retry: bool
) -> None:
    client, url, mapping = console
    client.get(url)
    counts = []
    for count in (1, 4):
        days = tuple(TODAY - offset * DAY for offset in range(count))
        jobs = [_job(mapping, day).pk for day in days]
        with captured_statements() as statements:
            if retry:
                response = client.post(url, {"action": "retry"})
                assert response.status_code == 302
                assert response.headers["Location"] == url
                noun = "day" if count == 1 else "days"
                assert _receipt(response) == [f"{count} {noun} will be tried again."]
                assert (
                    OfficialScheduleJob.objects.filter(
                        pk__in=jobs, status=EpiasJobStatus.PENDING
                    ).count()
                    == count
                )
            else:
                html = _page(client.get(url))
                assert MISSED_ITEM in html
                labels = ", ".join(map(_label, days))
                assert f"Could not collect the plan: {labels}" in html
        counts.append(len(statements))
        if retry:
            client.get(url)
        OfficialScheduleJob.objects.filter(pk__in=jobs).delete()
    assert counts[0] == counts[1]


@override_settings(LANGUAGE_CODE="tr")
def test_schedule_actions_and_collection_use_turkish(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, *_days(TODAY - 8 * DAY, 6))
    _record(mapping, TODAY - 5 * DAY)
    _job(mapping, TODAY)
    _job(mapping, TODAY - DAY)
    response = client.get(url, headers={"Accept-Language": "tr"})
    assert response.headers["Content-Language"] == "tr"
    html = _page(response)
    assert "İşlem gerekiyor" in html
    assert "Bunu doğrulayana kadar kay\u0131tl\u0131 3 plan günü" in html
    assert "Plan hangi enerjiyi gösteriyor?" in html
    assert "Al\u0131namayan planlar" in html
    assert "Plan al\u0131namad\u0131" in html
    assert "2 günü yeniden dene" in html
    assert "günün 6 günü al\u0131nd\u0131" in html


@pytest.mark.parametrize(
    ("language", "heading", "plan_date", "saved_at", "former_heading", "tomorrow", "former_time"),
    [
        (
            "en",
            "Latest saved plan",
            "Plan date",
            "Saved at",
            "Publication and collection",
            "Tomorrow's plan",
            "16:00 Türkiye time",
        ),
        (
            "tr",
            "Son kaydedilen plan",
            "Plan tarihi",
            "Kay\u0131t zaman\u0131",
            "Yay\u0131n ve veri toplama",
            "Yar\u0131n\u0131n program\u0131",
            "Türkiye saatiyle 16.00",
        ),
    ],
)
def test_advanced_plan_details_show_only_the_latest_saved_plan(
    console: tuple[Client, str, OfficialScheduleMapping],
    language: str,
    heading: str,
    plan_date: str,
    saved_at: str,
    former_heading: str,
    tomorrow: str,
    former_time: str,
) -> None:
    client, url, mapping = console
    headers = {"Accept-Language": language}
    response = client.get(url, {"advanced": 1}, headers=headers)
    assert response.status_code == 200
    assert response.headers["Content-Language"] == language
    assert f">{heading}</h2>" not in _page(response)

    retrieved = NOW - 2 * DAY
    stored_snapshot(mapping, TODAY, retrieved)
    stored_snapshot(mapping, TODAY - DAY, NOW)
    html = _page(client.get(url, {"advanced": 1}, headers=headers))
    assert f">{heading}</h2>" in html
    facts = html.split(f">{heading}</h2>", 1)[1].split("</section>", 1)[0]
    assert f"<dt>{plan_date}</dt>" in facts
    assert f"<dt>{saved_at}</dt>" in facts
    saved_stamp = mapping.receipts.get(target_date=TODAY).knowledge.available_at
    assert saved_stamp == NOW
    saved_local = timezone.localtime(saved_stamp, ZoneInfo("Europe/Istanbul"))
    assert f'<time datetime="{saved_local.isoformat()}">' in facts
    assert retrieved.date().isoformat() not in facts
    assert f"<dd>{TODAY.day} " in facts
    for removed in (former_heading, tomorrow, former_time):
        assert removed not in html


def test_revoked_mapping_redirects_a_stored_basis_confirmation_with_information(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, TODAY)
    assert BASIS_ITEM in _page(client.get(url))
    revision = mapping.connection_revision
    assert revision is not None
    operator = revision.connection.connected_by
    assert operator is not None
    assert revoke_official_schedule(mapping.pk, actor=operator)

    response = _confirm(client, url, mapping, basis=INVERTER)
    assert response.status_code == 302
    assert response.headers["Location"] == url
    [message] = get_messages(response.wsgi_request)
    assert message.tags == "info"
    assert str(message) == "The plant changed while its measurement basis was confirmed."
    assert BASIS_ITEM not in _page(client.get(url))
    assert not mapping.basis_confirmations.exists()


def test_each_automatic_mapping_has_its_own_basis_item_and_confirmation(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, closed = console
    closed.ends_before = TODAY - 2 * DAY
    closed.save(update_fields=("ends_before",))
    record_link(closed)
    current = OfficialScheduleMapping.objects.create(
        plant=closed.plant,
        starts_on=closed.ends_before,
        source=closed.source,
        connection_revision=closed.connection_revision,
        verified_revision=closed.connection_revision,
        plant_eic=closed.plant_eic,
        pms_plant_id=closed.pms_plant_id,
    )
    _store_plans(closed, FIRST)
    _store_plans(current, TODAY - DAY, TODAY)
    html = _page(client.get(url))
    _, first_item, second_item = html.split(BASIS_ITEM)
    assert "1 stored plan day is not compared" in first_item
    assert "2 stored plan days are not compared" in second_item
    ids = findall(r'<input[^>]*type="radio"[^>]*id="([^"]+)"', first_item + second_item)
    assert len(ids) == len(set(ids)) == 4

    response = _confirm(client, url, current)
    assert response.status_code == 400
    _, first_item, second_item = _page(response).split(BASIS_ITEM)
    assert "Choose what the plan measures." not in first_item
    assert "data-error-summary" not in first_item
    error = search(r"data-error-summary[^>]*>.*?</div>", second_item, flags=DOTALL)
    assert error is not None
    assert (
        f'href="#{ids[2]}">What does the plan measure?: Choose what the plan measures.' in error[0]
    )

    response = _confirm(client, url, current, basis=INVERTER)
    assert response.status_code == 302
    assert _receipt(response) == [
        f"Measurement basis confirmed from {_label(current.starts_on)} for 2 stored plan days."
    ]
    assert current.basis_confirmations.get().measurement_basis == INVERTER
    assert not closed.basis_confirmations.exists()
    assert _page(client.get(url)).count(BASIS_ITEM) == 1
    response = _confirm(client, url, closed, basis=GRID)
    assert response.status_code == 302
    assert _receipt(response) == [
        f"Measurement basis confirmed from {_label(FIRST)} for 1 stored plan day."
    ]
    assert closed.basis_confirmations.get().measurement_basis == GRID
    assert BASIS_ITEM not in _page(client.get(url))


def test_a_confirmation_without_a_mapping_shows_a_recoverable_error(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, TODAY)
    response = client.post(url, {"action": "confirm_stored_basis", "basis": GRID})
    assert response.status_code == 400
    assert "Reload this page" in _page(response)
    assert not mapping.basis_confirmations.exists()


def test_basis_count_uses_one_snapshot_per_date_and_ignores_manual_overrides(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _store_plans(mapping, TODAY, TODAY - DAY)
    stored_snapshot(mapping, TODAY - DAY, NOW - DAY)
    manual = OfficialScheduleMapping.objects.create(plant=mapping.plant, starts_on=TODAY)
    _store_plans(manual, TODAY)
    html = _page(client.get(url))
    assert "1 stored plan day is not compared" in html
    response = _confirm(client, url, mapping, basis=GRID)
    assert _receipt(response) == [
        f"Measurement basis confirmed from {_label(FIRST)} for 1 stored plan day."
    ]


def test_collection_progress_heading_receives_page_focus(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, _ = console
    day = TODAY.isoformat()
    response = client.post(url, {"action": "backfill", "first": day, "last": day}, follow=True)
    assert response.status_code == 200
    assert b'<h2 id="history-result" tabindex="-1" data-page-focus>Collection progress</h2>' in (
        response.content
    )
    assert response.content.count(b"data-page-focus") == 1
    assert b"autofocus" not in response.content


def test_refresh_progress_submits_a_get_without_a_fragment(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    _job(mapping, TODAY, EpiasJobStatus.PENDING)
    day = TODAY.isoformat()
    response = client.get(url, {"advanced": "1", "first": day, "last": day})
    assert response.status_code == 200
    assert b'<h2 id="history-result" tabindex="-1" data-page-focus>Collection progress</h2>' in (
        response.content
    )
    assert response.content.count(b"data-page-focus") == 1
    SimpleTestCase().assertInHTML(
        f"""
        <form class="form-actions" method="get" action="{url}">
          <input type="hidden" name="advanced" value="1">
          <input type="hidden" name="first" value="{day}">
          <input type="hidden" name="last" value="{day}">
          <button class="btn btn--quiet" type="submit">Refresh progress</button>
        </form>
        """,
        _page(response),
    )


def test_unrelated_advanced_post_does_not_render_range_progress(
    console: tuple[Client, str, OfficialScheduleMapping],
) -> None:
    client, url, mapping = console
    day = TODAY.isoformat()
    range_url = f"{url}?advanced=1&first={day}&last={day}"
    progress = client.get(range_url)
    assert b"Collection progress" in progress.content
    response = client.post(
        range_url, {"action": "confirm_basis", "mapping": mapping.pk, "basis": GRID}
    )
    assert response.status_code == 400
    assert b"Collection progress" not in response.content


@pytest.mark.parametrize(
    ("reason", "english", "turkish"),
    [
        ("capacity_refused", "Official plan rejected", "Resmî plan bu santralin"),
        (
            "withheld",
            "1 saved day has no usable total because a single publication could not be verified.",
            "1 kay\u0131tl\u0131 g\u00fcn\u00fcn kullan\u0131labilir toplam\u0131 yok "
            "\u00e7\u00fcnk\u00fc tek bir yay\u0131na ait oldu\u011fu do\u011frulanamad\u0131.",
        ),
    ],
)
def test_only_the_plant_console_explains_a_withheld_total(
    monkeypatch: pytest.MonkeyPatch, reason: str, english: str, turkish: str
) -> None:
    from django.db import transaction

    from pyracast.metering.models import ScheduleReceipt
    from pyracast.metering.official_schedule_knowledge import record_knowledge
    from tests.support.official_schedule_jobs import JobProvider, manual_mapping

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    if reason == "capacity_refused":
        OfficialScheduleJob.objects.create(
            mapping=mapping,
            target_date=TODAY,
            status="failed",
            last_error=reason,
            available_at=NOW,
            capacity_refused_at=NOW,
            capacity_refused_configuration=plant.current_configuration,
            capacity_refused_capacity=current_capacity(plant.pk),
        )
    else:
        with transaction.atomic():
            ScheduleReceipt.objects.create(
                knowledge=record_knowledge(plant.pk),
                mapping=mapping,
                target_date=TODAY,
                completeness="complete",
                outcome="withheld",
                proof_kind="unproven",
                retrieved_at=NOW,
                content_sha256="a" * 64,
            )
    client, _ = verified_admin()
    path = reverse("admin:workspace_official_schedules", args=(system.region.pk,))
    for language, text in (("en", english), ("tr", turkish)):
        assert text in client.get(path, headers={"Accept-Language": language}).content.decode()
    member = Client()
    member.force_login(system.member)
    assert member.get(path).status_code in (302, 403)


def test_only_active_refusals_are_shown_with_capacity_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.db import transaction

    from pyracast.metering.models import ScheduleReceipt
    from pyracast.metering.official_schedule_knowledge import record_knowledge
    from tests.support.official_schedule_jobs import JobProvider, manual_mapping

    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    older = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - DAY,
        status="failed",
        last_error="capacity_refused",
        available_at=NOW,
        capacity_refused_at=NOW,
        capacity_refused_configuration=plant.current_configuration,
        capacity_refused_capacity=current_capacity(plant.pk),
    )
    with transaction.atomic():
        ScheduleReceipt.objects.create(
            knowledge=record_knowledge(plant.pk),
            mapping=mapping,
            target_date=TODAY,
            completeness="complete",
            outcome="withheld",
            proof_kind="unproven",
            retrieved_at=NOW,
            content_sha256="b" * 64,
        )

    def refusal() -> str:
        return official_schedule_status.schedule_collection(plant, TODAY, None).refusal

    assert refusal() == "capacity_refused"
    OfficialScheduleJob.objects.filter(pk=older.pk).update(
        capacity_refused_at=None,
        capacity_refused_configuration=None,
        capacity_refused_capacity=None,
    )
    assert refusal() == ""


@pytest.mark.parametrize("seen", [True, False])
def test_a_plant_fed_by_file_that_nobody_outside_sees_is_not_told_to_connect(
    monkeypatch: pytest.MonkeyPatch, seen: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    ProductionImport.objects.create(
        plant=plant,
        import_key=uuid4(),
        file_sha256="a" * 64,
        file_name="meter.csv",
        unit=ProductionImportUnit.MWH,
        interval_minutes=60,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        imported_by=system.member,
    )
    if not seen:
        only_pyracast_looks(system)
    client, _ = verified_admin()

    page = _page(client.get(reverse("admin:workspace_official_schedules", args=(plant.region_id,))))

    assert ("No active EPİAŞ connection." in page) is seen
