import re
import time
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.accounts.security import CONSOLE_PROOF
from pyracast.local_time import local_slot
from pyracast.method_forecasts import retrospective as retrospective_reads
from pyracast.method_forecasts.models import (
    DELETIONS,
    REFUSALS,
    RetrospectiveRequest,
    RetrospectiveUnit,
)
from pyracast.method_forecasts.retrospective import start_retrospective
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.method_forecasts.status import retrospective_lines
from pyracast.plants.models import (
    MethodIssueOrigin,
    MountingType,
    Plant,
    PlantMethodFacts,
)
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.api import expired_admin, verified_admin
from tests.support.concurrency import committed_elsewhere, row_locked_elsewhere
from tests.support.domain import System, make_system
from tests.support.method_issues import (
    capacity_at,
    capacity_of,
    enroll,
    neutral_plant,
    pending_slot,
)
from tests.support.plant_operations import set_plant_mounting
from tests.support.retrospective import (
    DAY,
    NOW,
    SLOT,
    TIMES,
    held_inputs,
    held_issue,
    retrospective_plant,
)
from tests.support.step_up import with_proof
from tests.support.trash_operations import sibling_plant
from tests.support.workspaces import verified_account

pytestmark = pytest.mark.django_db(transaction=True)

FIRST = date(2026, 4, 4)
LAST = date(2026, 11, 30)
REASONS = {
    "too_few_members": ("Too little weather data", "Hava verisi yetersiz"),
    "missing_hours": ("Some hours could not be calculated", "Baz\u0131 saatler hesaplanamad\u0131"),
    "short_meter_history": ("Production history too short", "Üretim geçmişi yetersiz"),
    "short_analog_history": ("Too few similar past days", "Benzer gün geçmişi yetersiz"),
    "facts_incomplete": ("Plant details missing", "Santral bilgisi eksik"),
    "no_configuration": ("No technical details", "Teknik bilgi yok"),
    "unsupported_mounting": ("Mounting type not supported", "Montaj türü desteklenmiyor"),
    "undeclared_array_direction": ("Array direction not declared", "Dizi yönü beyan edilmedi"),
    "unsupported_export_limit": (
        "Export limit not supported",
        "Şebekeye veriş s\u0131n\u0131r\u0131 desteklenmiyor",
    ),
    "missing_inverter_capacity": ("Inverter capacity not known", "İnverter gücü bilinmiyor"),
    "unsupported_site_equipment": (
        "Storage or other generation on site not supported",
        "Sahada depolama veya başka üretim desteklenmiyor",
    ),
    "delivery_protected": (
        "Used by a forecast email",
        "Tahmin e-postas\u0131nda kullan\u0131l\u0131yor",
    ),
    "superseded_inputs": ("Plant records changed", "Santral kay\u0131tlar\u0131 değişti"),
    "invalid_evidence": (
        "Stored outage records invalid",
        "Kay\u0131tl\u0131 kesinti verisi geçersiz",
    ),
    "method_error": ("Calculation error", "Hesaplama hatas\u0131"),
    "attempts_exhausted": ("Failed after 3 tries", "3 denemede hesaplanamad\u0131"),
    "deleted": ("Model forecasts deleted", "Model tahminleri silindi"),
    "live_deleted": ("Live forecasts deleted", "Canl\u0131 tahminler silindi"),
}


class Controls(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.inputs: dict[str, list[dict[str, str | None]]] = {}
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        name = attributes.get("name")
        if tag == "input" and name:
            self.inputs.setdefault(name, []).append(attributes)


def page_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective", args=(region_id,))


def progress_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective_progress", args=(region_id,))


def body(first: date = DAY, last: date = DAY, *, facts: PlantMethodFacts | int) -> dict[str, Any]:
    return {
        "first_day": first.isoformat(),
        "last_day": last.isoformat(),
        "expected_facts": facts if isinstance(facts, int) else facts.pk,
        "expected_capacity": facts if isinstance(facts, int) else capacity_of(facts.plant).pk,
    }


def start(
    system: System,
    facts: PlantMethodFacts,
    first: date = DAY,
    last: date = DAY,
    times: tuple[str, ...] = TIMES,
    *,
    now: datetime = NOW,
) -> RetrospectiveRequest:
    return start_retrospective(
        system.admin,
        facts.plant.region_id,
        first,
        last,
        times,
        expected_facts=facts.pk,
        expected_capacity=capacity_at(facts.plant, now).pk,
        now=now,
    )


def finish(request: RetrospectiveRequest, outcome: str = "computed", reason: str = "") -> None:
    request.units.filter(status="pending").update(
        status="done", outcome=outcome, reason=reason, finished_at=NOW
    )
    RetrospectiveRequest.objects.filter(pk=request.pk).update(status="finished", finished_at=NOW)


def one_day(plant: Plant) -> None:
    slot = local_slot(FIRST, TIMES[0], ZoneInfo(plant.region.timezone))
    assert slot is not None
    pending_slot(plant, slot)


def hold_day(facts: PlantMethodFacts, day: date, clock: str) -> None:
    slot = local_slot(day - timedelta(days=1), clock, ZoneInfo(facts.plant.region.timezone))
    assert slot is not None
    held_issue(facts, day=day, slot=slot)


def hold_every_day(facts: PlantMethodFacts, clock: str) -> None:
    for offset in range((NOW.date() - FIRST).days):
        hold_day(facts, FIRST + timedelta(days=offset), clock)


@pytest.mark.parametrize(
    "role",
    [
        "anonymous",
        "account",
        "workspace_admin",
        "workspace_member",
        "staff",
        "unverified",
        "inactive",
    ],
)
def test_only_verified_platform_administrators_can_open_or_start_a_calculation(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    client = Client()
    if role == "inactive":
        client, actor = verified_admin()
        actor.is_active = False
        actor.save(update_fields=("is_active",))
    elif role in {"account", "workspace_admin", "workspace_member"}:
        actor = verified_account(role, f"{role}@example.com")
        if role == "workspace_admin":
            Membership.objects.filter(tenant=system.tenant, user=system.member).delete()
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.ADMIN)
        elif role == "workspace_member":
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
        client.force_login(actor)
    elif role != "anonymous":
        actor = User.objects.create(username=role, is_staff=True, is_superuser=role == "unverified")
        client.force_login(actor)
    for response in (client.get(url), client.get(fragment), client.post(url, body(facts=facts))):
        assert response.status_code == 302
        assert urlsplit(response["Location"]).path == "/admin/login/"
    assert not RetrospectiveRequest.objects.exists()


def test_start_requires_a_current_console_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, actor = expired_admin()
    factor = Authenticator.objects.get(user=actor)
    selection = f"{url}?first_day={DAY}&last_day={DAY}"
    response = client.post(url, body(facts=facts), HTTP_REFERER=selection)
    assert response.status_code == 403
    assert response.templates[0].name == "admin/workspace/confirm.html"
    assert response.context["next"] == selection
    assert not RetrospectiveRequest.objects.exists()
    with_proof(client, actor, "mfa", age=0, reauthenticated=True, type="totp", id=factor.pk)
    assert client.post(url, body(facts=facts)).status_code == 302
    assert RetrospectiveRequest.objects.get().actor_id == actor.pk


def test_form_displays_the_morning_reference_and_defaults_to_the_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    inputs = Controls(html).inputs
    for name, selected in (("first_day", FIRST), ("last_day", LAST)):
        (field,) = inputs[name]
        assert (field["type"], field["min"], field["max"], field["value"]) == (
            "date",
            str(FIRST),
            str(LAST),
            str(selected),
        )
    assert "times" not in inputs
    assert "Previous day, 08:40 plant time" in html
    assert inputs["expected_facts"][0]["value"] == str(facts.pk)
    assert html.count("Start calculation</button>") == 1
    assert "Whole period (" not in html
    assert "Other calculations" not in html
    turkish = client.get(url, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    assert "Önceki gün, santral saatiyle 08:40" in turkish
    assert "Stop" not in html
    assert "0 / 0" not in html
    assert not RetrospectiveRequest.objects.exists()


@pytest.mark.parametrize(
    ("query", "first", "last"),
    [
        ({"first_day": DAY, "last_day": LAST}, DAY, LAST),
        (
            {"first_day": "bad", "last_day": "2026-12-01", "times": ("10:50",)},
            LAST,
            LAST,
        ),
        ({"first_day": LAST, "last_day": DAY}, LAST, LAST),
    ],
)
def test_selection_in_the_address_is_validated_and_never_starts_work(
    monkeypatch: pytest.MonkeyPatch,
    query: dict[str, Any],
    first: date,
    last: date,
) -> None:
    system, _, _ = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url, query)
    assert response.status_code == 200
    inputs = Controls(response.content.decode()).inputs
    assert inputs["first_day"][0]["value"] == str(first)
    assert inputs["last_day"][0]["value"] == str(last)
    assert "times" not in inputs
    assert not RetrospectiveRequest.objects.exists()


@pytest.mark.parametrize(
    "case",
    ["unsettled", "refused", "exhausted", "all_held"],
)
def test_the_form_is_available_until_every_day_is_saved(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    one_day(plant)
    if case == "all_held":
        hold_every_day(facts, TIMES[0])
    elif case != "unsettled":
        request = start(system, facts, FIRST, FIRST)
        finish(
            request,
            "not_computed",
            "attempts_exhausted" if case == "exhausted" else "missing_hours",
        )
    client, _ = verified_admin()
    html = client.get(url).content.decode()
    inputs = Controls(html).inputs
    if case == "all_held":
        assert "No days left to calculate." in html
        assert "expected_facts" not in inputs
        assert "Start calculation" not in html
        response = client.post(url, body(FIRST, FIRST, facts=facts))
        assert response.status_code == 302
        assert response["Location"] == url
        assert not RetrospectiveRequest.objects.exists()
    else:
        assert "first_day" in inputs
        assert "Start calculation" in html


def test_a_region_without_a_calculation_period_opens_an_idle_page() -> None:
    system = make_system()
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url)
    assert response.status_code == 200
    assert "There are no days to calculate for this plant." in response.content.decode()
    assert 'data-state="idle"' in client.get(progress_url(system.region.pk)).content.decode()


def test_a_closed_calculation_period_keeps_recent_results_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    saved = start(system, facts)
    finish(saved)
    Region.objects.filter(pk=system.region.pk).update(status="suspended")
    client, _ = verified_admin()
    response = client.post(url, body(facts=facts))
    assert response.status_code == 302
    assert response["Location"] == url
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [saved.pk]
    page = client.get(response["Location"])
    assert page.status_code == 200
    html = page.content.decode()
    assert "There are no days to calculate for this plant." in html
    assert "All results (1)" in html
    assert "Other calculations" not in html
    assert "first_day" not in Controls(html).inputs


def test_the_calculation_page_names_the_workspace_plant_and_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = retrospective_plant(monkeypatch)
    plant.name = "East Ridge Solar"
    plant.save(update_fields=("name",))
    workspace_url = reverse("admin:workspace_tenant", args=(system.tenant.pk,))
    client, _ = verified_admin()
    html = client.get(page_url(system.region.pk)).content.decode()
    lead = html.split('<p class="lead">', 1)[1].split("</p>", 1)[0]
    assert f'<a href="{workspace_url}">{system.tenant.name}</a>' in lead
    assert plant.name in lead
    assert system.region.name in lead


@pytest.mark.parametrize("held", [False, True])
def test_start_saves_the_selection_and_opens_the_result(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    first = DAY - timedelta(days=int(not held))
    if held:
        held_issue(facts)
    client, actor = verified_admin()
    response = client.post(url, body(first, DAY, facts=facts))
    request = RetrospectiveRequest.objects.get()
    assert (request.first_day, request.last_day, request.times, request.actor_id) == (
        first,
        DAY,
        list(TIMES),
        actor.pk,
    )
    assert request.status == ("finished" if held else "open")
    assert response.status_code == 302
    assert response["Location"] == f"{url}?request={request.pk}"
    html = client.get(response["Location"]).content.decode()
    assert ("The selected results are already saved." in html) == held
    assert "Calculation queued." not in html
    assert f'data-state="{request.status}"' in html
    assert f"request={request.pk}" in html


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("reversed", "The last day must not be before the first day."),
        ("outside", "Choose a day between 4 Apr 2026 and 30 Nov 2026."),
        ("large", "Choose up to 1000 days."),
        ("stale", "Plant details changed. Check your selection."),
    ],
)
def test_a_refused_selection_saves_no_request(
    monkeypatch: pytest.MonkeyPatch, problem: str, message: str
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    selection = body(facts=facts)
    if problem == "reversed":
        selection["last_day"] = str(DAY - timedelta(days=1))
    elif problem == "outside":
        selection["first_day"] = str(FIRST - timedelta(days=1))
    elif problem == "large":
        from pyracast.platform_admin import retrospective

        last = FIRST + timedelta(days=1000)
        later = datetime.combine(last + timedelta(days=1), NOW.timetz())
        pending_slot(plant, later)
        monkeypatch.setattr(retrospective, "timezone", SimpleNamespace(now=lambda: later))
        selection = body(FIRST, last, facts=facts)
    else:
        selection = body(DAY, DAY, facts=facts)
        facts = PlantMethodFacts.objects.create(
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            plant=plant,
            revision=2,
            altitude_m=facts.altitude_m,
            history_from=facts.history_from,
            actor=system.admin,
            recorded_at=NOW,
            reason="Update technical details",
        )
    client, _ = verified_admin()
    response = client.post(url, selection)
    assert response.status_code == (409 if problem == "stale" else 400)
    html = response.content.decode()
    assert message in html
    assert not RetrospectiveRequest.objects.exists()
    if problem == "stale":
        assert "To calculate: 1 · about 1 minute; live work can extend this." in html
        inputs = Controls(html).inputs
        assert inputs["first_day"][0]["value"] == str(DAY)
        assert inputs["last_day"][0]["value"] == str(DAY)
        assert inputs["expected_facts"][0]["value"] == str(facts.pk)
        assert "times" not in inputs


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("en", "Choose up to 1 day."),
        ("tr", "En çok 1 gün seçebilirsiniz."),
    ],
)
def test_a_one_day_limit_uses_the_singular_message(
    monkeypatch: pytest.MonkeyPatch, language: str, message: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    monkeypatch.setattr(retrospective_reads, "MAX_UNITS", 1)
    client, _ = verified_admin()
    response = client.post(
        page_url(system.region.pk),
        body(DAY - timedelta(days=1), DAY, facts=facts),
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert response.status_code == 400
    assert message in response.content.decode()
    assert not RetrospectiveRequest.objects.exists()


def test_a_busy_plant_returns_to_the_selection_without_saving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    selection = f"{url}?first_day={DAY}&last_day={DAY}"
    with row_locked_elsewhere(Plant, plant.pk):
        response = client.post(url, body(facts=facts), HTTP_REFERER=selection)
    assert response.status_code == 302
    assert response["Location"] == selection
    assert not RetrospectiveRequest.objects.exists()
    html = client.get(selection).content.decode()
    assert "nothing was saved" in html
    assert Controls(html).inputs["first_day"][0]["value"] == str(DAY)


@pytest.mark.parametrize("change", ["suspend", "trash"])
def test_start_rechecks_the_plant_when_its_availability_changes_during_submission(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from pyracast.method_forecasts import retrospective
    from pyracast.method_forecasts.runtime import lock_plant_for_forecast

    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)

    def change_availability() -> None:
        if change == "trash":
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
        else:
            Region.objects.filter(pk=system.region.pk).update(status="suspended")

    def lock(
        tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
    ) -> Plant | None:
        committed_elsewhere(change_availability)
        return lock_plant_for_forecast(tenant_id, region_id, plant_id, nowait=nowait)

    monkeypatch.setattr(retrospective, "lock_plant_for_forecast", lock)
    client, _ = verified_admin()
    response = client.post(url, body(facts=facts))
    assert response.status_code == (404 if change == "trash" else 400)
    assert not RetrospectiveRequest.objects.exists()
    if change == "suspend":
        assert "Choose another date." in response.content.decode()


@pytest.mark.parametrize("reversed_days", [False, True])
def test_starting_again_opens_the_running_calculation(
    monkeypatch: pytest.MonkeyPatch, reversed_days: bool
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    request = start(system, facts)
    client, _ = verified_admin()
    last = DAY - timedelta(days=int(reversed_days))
    response = client.post(f"{url}?request={request.pk}", body(last=last, facts=facts))
    assert response.status_code == 302
    assert response["Location"] == url
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [request.pk]
    html = client.get(response["Location"]).content.decode()
    assert "A calculation is already running for this plant." in html
    assert f"request={request.pk}" in html
    assert "first_day" not in Controls(html).inputs


def test_a_calculation_started_during_submission_opens_the_running_calculation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.platform_admin import retrospective

    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)

    def start_after_snapshot(
        actor: User,
        region_id: int,
        first: date,
        last: date,
        times: tuple[str, ...],
        *,
        expected_facts: int,
        expected_capacity: int,
        now: datetime,
    ) -> RetrospectiveRequest:
        start(system, facts)
        return start_retrospective(
            actor,
            region_id,
            first,
            last,
            times,
            expected_facts=expected_facts,
            expected_capacity=expected_capacity,
            now=now,
        )

    monkeypatch.setattr(retrospective, "start_retrospective", start_after_snapshot)
    client, _ = verified_admin()
    response = client.post(url, body(facts=facts))
    assert response.status_code == 302
    assert response["Location"] == url
    assert RetrospectiveRequest.objects.get().actor_id == system.admin.pk
    assert "A calculation is already running for this plant." in client.get(url).content.decode()


def test_calculation_urls_do_not_expose_trashed_plants_or_other_plants_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    request = start(system, facts)
    other = sibling_plant(system)
    client, _ = verified_admin()
    for endpoint in (page_url(other.region_id), progress_url(other.region_id)):
        assert client.get(endpoint, {"request": request.pk}).status_code == 404
    for endpoint in (url, fragment):
        for unknown in (0, request.pk + 1, "unknown", 10**30):
            assert client.get(endpoint, {"request": unknown}).status_code == 404
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert client.get(url).status_code == 404
    assert client.get(fragment).status_code == 404
    assert client.post(url, body(facts=facts)).status_code == 404


def test_a_running_calculation_shows_stored_progress_and_keeps_its_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    held_issue(facts)
    request = start(system, facts, DAY - timedelta(days=3), DAY)
    request.units.filter(slot_at=SLOT - timedelta(days=1)).update(
        status="done", outcome="computed", finished_at=NOW
    )
    other = sibling_plant(system)
    assert other.current_configuration_id is not None
    set_plant_mounting(other, MountingType.TRACKING)
    other.refresh_from_db()
    other_facts = enroll(system, other, monkeypatch, at=NOW)
    pending_slot(other, NOW)
    another = start(system, other_facts, times=TIMES[:1])
    client, _ = verified_admin()
    query = {"request": request.pk}
    page = client.get(url, query).content.decode()
    html = client.get(fragment, query).content.decode()
    assert "data-retrospective-progress" in html
    assert "<html" not in html
    assert html.strip() in page
    assert 'data-state="open"' in html
    assert 'value="1"' in html
    assert 'max="3"' in html
    assert 'aria-label="Calculation progress"' in html
    assert "Done: 1 of 3" in html
    assert "Paused" in html
    assert "Calculated 1" in html
    assert "Already saved 1" in html
    assert "Not calculated 0</p>" not in html
    assert f"Started by {system.admin.username} · " in html
    assert "Start calculation" not in page
    assert 'name="first_day"' not in page
    assert (
        page.index("data-retrospective-announcement")
        < page.index("data-retrospective-progress")
        < page.index("data-retrospective-reconnecting")
    )
    notice = page[: page.index("data-retrospective-reconnecting")].rsplit("<p", 1)[1]
    assert "hidden" in notice
    assert "role=" not in notice
    assert f"request={request.pk}" in html
    assert f"request={another.pk}" not in html
    assert client.post(fragment).status_code == 405


def test_results_are_ordered_by_newest_day_and_latest_reference_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    held_issue(facts, inputs={**held_inputs(), "energy_mwh": 86243.125})
    clocks = ("08:50", "09:50", "10:50")
    first = DAY - timedelta(days=14)
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        actor=system.admin,
        facts=facts,
        first_day=first,
        last_day=DAY,
        created_at=NOW,
        times=list(clocks),
    )
    zone = ZoneInfo(plant.region.timezone)
    for day_offset in range(15):
        day = first + timedelta(days=day_offset)
        for clock in clocks:
            slot = local_slot(day - timedelta(days=1), clock, zone)
            assert slot is not None
            RetrospectiveUnit.objects.create(
                request=request,
                target_date=day,
                slot_at=slot,
                available_at=NOW,
            )
    refused = list(
        request.units.filter(outcome="").order_by("slot_at").values_list("pk", flat=True)[:3]
    )
    request.units.filter(pk__in=refused).update(
        status="done", outcome="not_computed", reason="missing_hours", finished_at=NOW
    )
    finish(request)
    client, _ = verified_admin()
    query = {"request": request.pk, "all": 1}
    response = client.get(url, query)
    assert response.status_code == 200
    html = response.content.decode()
    actual = [
        (date.fromisoformat(day), clock)
        for day, clock in re.findall(
            r'datetime="(\d{4}-\d{2}-\d{2})"[^<]*</time></span>\s*<span>.*?datetime="(\d{2}:\d{2})"',
            html,
        )
    ]
    assert actual == [
        (DAY - timedelta(days=offset), clock)
        for offset in range(15)
        for clock in ("10:50", "09:50", "08:50")
    ]
    assert html.count("Some hours could not be calculated") == 4
    assert html.index("Not calculated (3)") < html.index("All results (45)")
    for markup in (html, client.get(fragment, query).content.decode()):
        # The random form token can spell a unit.
        shown = re.sub(r'(?<=name="csrfmiddlewaretoken" value=")[^"]+', "", markup)
        for marker in ("MWh", " MW", "86243.125", "energy_mwh"):
            assert marker not in shown


def test_a_run_without_failures_carries_only_the_link_to_open_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts)
    finish(request)
    url = page_url(system.region.pk)
    client, _ = verified_admin()
    response = client.get(url, {"request": request.pk})
    assert response.status_code == 200
    html = response.content.decode()
    assert "Not calculated (0)" not in html
    assert f'href="{url}?request={request.pk}&amp;all=1&amp;page=1">All results (1)</a>' in html


@pytest.mark.parametrize("language", ["en", "tr"])
def test_each_calculation_reason_has_a_label_and_missing_data_shows_no_value(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    assert set(REASONS) == {reason for reason, _ in REFUSALS}
    calculated = [reason for reason in REASONS if reason not in DELETIONS]
    request = start(system, facts, DAY - timedelta(days=len(calculated) - 1), DAY)
    for unit, reason in zip(request.units.order_by("slot_at"), calculated, strict=True):
        request.units.filter(pk=unit.pk).update(
            status="done", outcome="not_computed", reason=reason, finished_at=NOW
        )
    client, _ = verified_admin()
    for endpoint in (url, fragment):
        html = client.get(endpoint, HTTP_ACCEPT_LANGUAGE=language).content.decode()
        for reason in calculated:
            assert REASONS[reason][language == "tr"] in html
            assert reason not in html


def test_a_finished_calculation_stays_above_the_form_and_earlier_calculations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    prior = start(system, facts, now=NOW - timedelta(minutes=2))
    finish(prior)
    request = start(system, facts, now=NOW - timedelta(minutes=1))
    finish(request)
    client, _ = verified_admin()
    html = client.get(url).content.decode()
    assert 'data-state="finished"' in html
    assert (
        html.index("Finished 1 Dec 2026 13:00 · took 1 minute")
        < html.index("<summary>Only certain days</summary>")
        < html.index("Start calculation")
        < html.index("Other calculations")
    )
    assert "Not calculated (" not in html
    recent = html.split("Other calculations", 1)[1]
    assert f'?request={prior.pk}"' in recent
    assert f'?request={request.pk}"' not in recent


@pytest.mark.parametrize(
    ("language", "finished", "duration"),
    [
        ("en", "Finished 1 Dec 2026 13:00", "took 1 minute"),
        ("tr", "Bitti: 1 Ara 2026 13:00", "1 dakika sürdü"),
    ],
)
@pytest.mark.parametrize("saved", [True, False])
def test_finished_duration_reflects_the_work_done(
    monkeypatch: pytest.MonkeyPatch, language: str, finished: str, duration: str, saved: bool
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    if saved:
        held_issue(facts)
    request = start(system, facts, now=NOW if saved else NOW - timedelta(seconds=30))
    if not saved:
        finish(request)
    client, _ = verified_admin()
    html = client.get(
        progress_url(system.region.pk), HTTP_ACCEPT_LANGUAGE=language
    ).content.decode()
    expected = finished if saved else f"{finished} · {duration}"
    assert f'<p class="row-meta">{expected}</p>' in html
    page = client.get(page_url(system.region.pk), HTTP_ACCEPT_LANGUAGE=language).content.decode()
    heading = "Yaln\u0131z belirli günler" if language == "tr" else "Only certain days"
    assert f"<summary>{heading}</summary>" in page


@pytest.mark.parametrize("surface", ["page", "preview"])
def test_selection_reads_the_latest_facts_and_period_once(
    monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    client, _ = verified_admin()
    url = (
        page_url(system.region.pk)
        if surface == "page"
        else reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    )
    with CaptureQueriesContext(connection) as queries:
        response = client.get(url, body(facts=facts))
    assert "To calculate: 1" in response.content.decode()
    facts_reads = [
        query["sql"]
        for query in queries.captured_queries
        if 'FROM "plants_plantmethodfacts"' in query["sql"]
        and "hosted_weather_weatherpointspend" not in query["sql"]
    ]
    assert len(facts_reads) == 1


def test_a_moment_before_the_first_facts_selects_nothing_although_a_list_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, facts = retrospective_plant(monkeypatch)
    moment = facts.recorded_at - timedelta(minutes=1)
    assert capacity_at(plant, moment).recorded_at < moment
    assert retrospective_reads.read_selection(plant, moment) is None
    with pytest.raises(CommandError, match=r"The plant has no method facts\."):
        list(retrospective_lines(plant, [], stored=False, now=moment))


@pytest.mark.parametrize("missing", ["plant", "facts", "period"])
def test_a_plant_without_a_period_has_an_empty_preview(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    if missing == "period":
        system, _, _ = retrospective_plant(monkeypatch)
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    elif missing == "facts":
        system, _ = neutral_plant(monkeypatch)
    else:
        system = make_system()
    client, _ = verified_admin()
    url = reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    response = client.get(url, body(facts=1))
    assert response.status_code == 200
    html = response.content.decode()
    assert re.search(r'<p id="calculation-size"[^>]*></p>', html)
    assert "data-retrospective-whole-period" not in html


def test_page_fragment_and_preview_do_not_add_queries_for_large_calculations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    path = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    preview = reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    small = start(system, facts, DAY - timedelta(days=2), DAY, TIMES[:1])
    finish(small)
    large = start(system, facts, DAY - timedelta(days=149), DAY)
    finish(large)
    client, _ = verified_admin()
    assert client.get(path).status_code == 200
    counts = []
    for request in (small, large):
        query = {"request": request.pk}
        selection = body(request.first_day, request.last_day, facts=facts)
        for url, params in ((path, query), (fragment, query), (preview, selection)):
            with CaptureQueriesContext(connection) as queries:
                response = client.get(url, params)
                assert response.status_code == 200
            counts.append(len(queries))
            unit_queries = [
                query["sql"]
                for query in queries.captured_queries
                if 'FROM "method_forecasts_retrospectiveunit"' in query["sql"]
            ]
            assert all(
                any(
                    marker in sql
                    for marker in ("LIMIT ", "EXTRACT(", "not_computed", "live_deleted")
                )
                for sql in unit_queries
            )
    assert counts[:3] == counts[3:]


@pytest.mark.parametrize("availability", ["period", "history", "neither"])
def test_the_plant_links_to_past_calculations_when_days_or_results_exist(
    monkeypatch: pytest.MonkeyPatch, availability: str
) -> None:
    if availability == "neither":
        system = make_system()
    else:
        system, _, facts = retrospective_plant(monkeypatch)
        if availability == "history":
            finish(start(system, facts))
            Region.objects.filter(pk=system.region.pk).update(status="suspended")
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    html = client.get(url).content.decode()
    assert ("Generation estimates for past days</a>" in html) == (availability != "neither")


def test_rows_use_turkish_results_and_reason_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    url = page_url(system.region.pk)
    fragment = progress_url(system.region.pk)
    client, _ = verified_admin()
    held_issue(facts)
    request = start(system, facts, DAY - timedelta(days=3), DAY)
    for outcome, slot, reason in (
        ("computed", SLOT - timedelta(days=1), ""),
        ("not_computed", SLOT - timedelta(days=2), "missing_hours"),
    ):
        request.units.filter(slot_at=slot).update(
            status="done", outcome=outcome, reason=reason, finished_at=NOW
        )
    page = client.get(url, {"all": 1}, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    latest = client.get(fragment, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    counts = "Hesaplanan 1 · Zaten kay\u0131tl\u0131 1 · Hesaplanamayan 1"
    assert page.count(counts) == latest.count(counts) == 1
    for label in ("Hesapland\u0131", "Hesaplanamad\u0131", "S\u0131rada"):
        assert f"{label}</span>" in page
        assert f"{label}</span>" not in latest
    assert "Baz\u0131 saatler hesaplanamad\u0131" in page


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_open_card_shows_the_current_calculation_and_grouped_failures(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts, date(2026, 6, 17), LAST)
    sample = datetime(2026, 12, 1, 11, 30, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: sample)
    assert not live_priority(sample)
    failures = {
        date(2026, 11, 20): "too_few_members",
        date(2026, 11, 19): "too_few_members",
        date(2026, 11, 10): "method_error",
    }
    finished = list(request.units.order_by("-target_date", "-slot_at")[:75])
    for index, unit in enumerate(finished):
        unit.reason = failures.get(unit.target_date, "")
        unit.outcome = "not_computed" if unit.reason else "computed"
        unit.status = "done"
        unit.finished_at = sample - timedelta(minutes=1, seconds=30 * (74 - index))
    request.units.bulk_update(finished, ["reason", "outcome", "status", "finished_at"])
    request.units.filter(
        target_date=date(2026, 9, 16), slot_at=datetime(2026, 9, 15, 5, 40, tzinfo=UTC)
    ).update(status="running", lease_token=uuid4(), lease_expires_at=sample + timedelta(minutes=2))
    client, _ = verified_admin()
    page = client.get(page_url(system.region.pk), HTTP_ACCEPT_LANGUAGE=language)
    fragment = client.get(progress_url(system.region.pk), HTTP_ACCEPT_LANGUAGE=language)
    assert page.status_code == fragment.status_code == 200
    line = "Şimdi: 16 Eyl 2026 · 08:40" if language == "tr" else "Now: 16 Sep 2026 · 08:40"
    progress = "Biten: 75 / 167" if language == "tr" else "Done: 75 of 167"
    for response in (page, fragment):
        html = response.content.decode()
        for mode in ("paused", "reconnecting", "stopped", "proof", "session"):
            assert re.search(
                rf'<p class="notice notice--warning" hidden data-retrospective-{mode}\b', html
            )
        assert re.search(r'<button class="text-link"[^>]*data-retrospective-pause\b', html)
        assert progress in html
        assert '<progress value="75" max="167"' in html
        assert line in html
        assert ("Hesaplan\u0131yor" if language == "tr" else "Calculating") in html
        assert (
            "Yaklaş\u0131k 45 dakika kald\u0131" if language == "tr" else "About 45 minutes left"
        ) in html
        assert ("Hesaplanan 72" if language == "tr" else "Calculated 72") in html
        assert ("Hesaplanamayan 3" if language == "tr" else "Not calculated 3") in html
        assert ("Zaten kay\u0131tl\u0131" if language == "tr" else "Already saved") not in html
        assert ("Hesaplanamayanlar (3)" if language == "tr" else "Not calculated (3)") in html
        weather = "Hava verisi yetersiz (2)" if language == "tr" else "Too little weather data (2)"
        error = "Hesaplama hatas\u0131 (1)" if language == "tr" else "Calculation error (1)"
        assert html.index(weather) < html.index(error)
        month = "Kas" if language == "tr" else "Nov"
        assert f"19 {month} 2026 \u2013 20 {month} 2026 · 08:40" in html
        assert f"10 {month} 2026 · 08:40" in html
        assert ("Güncellemeyi durdur" if language == "tr" else "Pause updates") in html
        assert "<progress " in html
        assert 'name="first_day"' not in html
        assert "rows--tight" not in html
    assert ("Tüm sonuçlar (167)" if language == "tr" else "All results (167)") in (
        page.content.decode()
    )


def test_the_bar_excludes_keys_saved_when_calculation_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    first = date(2026, 8, 2)
    zone = ZoneInfo(system.region.timezone)
    for index in range(118):
        day = first + timedelta(days=index)
        slot = local_slot(day - timedelta(days=1), TIMES[0], zone)
        assert slot is not None
        held_issue(facts, day=day, slot=slot)
    request = start(system, facts, first, LAST)
    client, _ = verified_admin()
    html = client.get(progress_url(system.region.pk), {"request": request.pk}).content.decode()
    assert "Done: 0 of 3" in html
    assert '<progress value="0" max="3"' in html
    assert "Already saved 118" in html


def test_the_default_selection_covers_the_whole_period_and_shows_its_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _ = retrospective_plant(monkeypatch)
    client, _ = verified_admin()
    html = client.get(page_url(system.region.pk)).content.decode()
    fields = Controls(html).inputs
    assert fields["first_day"][0]["value"] == str(FIRST)
    assert fields["last_day"][0]["value"] == str(LAST)
    assert "To calculate: 241 · about 2 hours; live work can extend this." in html
    assert "Whole period (" not in html


@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_form_names_the_result_days_and_update_time(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    system, _, _ = retrospective_plant(monkeypatch)
    client, _ = verified_admin()
    response = client.get(
        page_url(system.region.pk),
        {"first_day": str(DAY), "last_day": str(DAY)},
        HTTP_ACCEPT_LANGUAGE=language,
    )
    html = response.content.decode()
    words = (
        (
            "Geçmiş günler için üretim tahmini",
            "İlk gün",
            "Son gün",
            "Güncelleme saati",
            "Hesaplamay\u0131 başlat",
            "Tüm dönem (4 Nis 2026 \u2013 30 Kas 2026)",
        )
        if language == "tr"
        else (
            "Generation estimates for past days",
            "First day",
            "Last day",
            "Update time",
            "Start calculation",
            "Whole period (4 Apr 2026 \u2013 30 Nov 2026)",
        )
    )
    for text in words:
        assert text in html
    assert re.search(r'<a class="text-link"[^>]*data-retrospective-whole-period', html)
    assert re.search(r'<p id="calculation-size"[^>]*role="status"', html)


def test_preview_counts_the_work_that_start_records(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    held_issue(facts)
    previous = DAY - timedelta(days=1)
    prior = start(system, facts, previous, previous)
    finish(prior, "not_computed", "attempts_exhausted")
    url = reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    sign_in = time.time()
    monkeypatch.setattr(time, "time", lambda: sign_in)
    client, _ = verified_admin()
    selection = body(previous, DAY, facts=facts)
    response = client.get(url, selection)
    assert response.status_code == 200
    html = response.content.decode()
    assert "To calculate: 1 (1 already saved) · 1 failed before" in html
    assert client.post(url, selection).status_code == 405
    assert list(RetrospectiveRequest.objects.values_list("pk", flat=True)) == [prior.pk]
    request = start(system, facts, previous, DAY)
    assert request.units.filter(outcome="").count() == 1
    monkeypatch.setattr(time, "time", lambda: sign_in + CONSOLE_PROOF.seconds())
    assert client.get(url, selection).status_code == 403


@pytest.mark.parametrize(
    ("language", "alone", "with_work"),
    [
        (
            "en",
            "1 day stays empty: its live forecast cannot be used.",
            "To calculate: 1 · {} · about",
        ),
        (
            "tr",
            "1 gün boş kal\u0131r: canl\u0131 tahmini kullan\u0131lam\u0131yor.",
            "Hesaplanacak: 1 · {} · yaklaş\u0131k",
        ),
    ],
)
def test_a_day_whose_live_forecast_failed_is_not_called_saved(
    monkeypatch: pytest.MonkeyPatch, language: str, alone: str, with_work: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    held_issue(facts, origin=MethodIssueOrigin.LIVE, issued_at=SLOT, status="too_few_members")
    client, _ = verified_admin()
    url = reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    beside = with_work.format(alone.removesuffix("."))
    for first, line in ((DAY, alone), (DAY - timedelta(days=1), beside)):
        answer = client.get(url, body(first, DAY, facts=facts), HTTP_ACCEPT_LANGUAGE=language)
        assert line in answer.content.decode()
    started = client.post(page_url(system.region.pk), body(DAY, DAY, facts=facts))
    request = RetrospectiveRequest.objects.get()
    assert request.status == "finished"
    assert request.units.get().reason == "too_few_members"
    html = client.get(started["Location"]).content.decode()
    assert "already saved" not in html
    assert "Too little weather data" in html


@pytest.mark.parametrize("case", ["all_saved", "invalid", "trashed"])
def test_the_preview_reports_why_a_selection_has_no_work(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    client, _ = verified_admin()
    first = DAY
    if case == "all_saved":
        held_issue(facts)
    if case == "invalid":
        first = DAY + timedelta(days=1)
    if case == "trashed":
        trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    url = reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    response = client.get(url, body(first, DAY, facts=facts))
    assert response.status_code == (404 if case == "trashed" else 200)
    html = response.content.decode()
    if case == "all_saved":
        assert "All selected results are already saved." in html
    if case == "invalid":
        assert "The last day must not be before the first day." in html
    assert not RetrospectiveRequest.objects.exists()


def test_the_result_list_opens_on_request_and_stays_out_of_the_fragment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts, DAY - timedelta(days=51), DAY)
    finish(request)
    client, _ = verified_admin()
    page = page_url(system.region.pk)
    html = client.get(page, {"request": request.pk, "all": 1}).content.decode()
    calculated = re.compile(r">\s*Calculated<")
    assert len(calculated.findall(html)) == 50
    assert "Hide list" in html
    second = client.get(page, {"request": request.pk, "all": 1, "page": 2}).content.decode()
    assert len(calculated.findall(second)) == 2
    assert "All results (52)" in client.get(page).content.decode()
    assert not calculated.search(client.get(page).content.decode())
    fragment = client.get(progress_url(system.region.pk), {"all": 1}).content.decode()
    assert not calculated.search(fragment)


def test_failure_ranges_collapse_days_and_expand_only_the_chosen_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts, FIRST, FIRST + timedelta(days=99))
    dates = [FIRST + timedelta(days=offset) for offset in (33, 36, 39, 45)]
    refused = request.units.filter(
        target_date__in=[*(FIRST + timedelta(days=offset) for offset in range(30)), *dates]
    )
    refused.update(status="done", outcome="not_computed", reason="too_few_members", finished_at=NOW)
    request.units.filter(target_date=FIRST + timedelta(days=42)).update(
        status="done", outcome="not_computed", reason="method_error", finished_at=NOW
    )
    finish(request)
    client, _ = verified_admin()
    url = page_url(system.region.pk)
    query: dict[str, int | str] = {"request": request.pk}
    html = client.get(url, query).content.decode()
    assert "Show 2 more date ranges" in html
    assert "4 Apr 2026 \u2013 3 May 2026 · 08:40" not in html
    expanded = f"{url}?request={request.pk}&amp;reason=too_few_members"
    fragment = progress_url(system.region.pk)
    assert (
        f'href="{expanded}">Show 2 more date ranges</a>'
        in client.get(fragment, query).content.decode()
    )
    for view in (url, fragment):
        html = client.get(view, {**query, "all": 1, "page": 2}).content.decode()
        assert f'href="{expanded}&amp;all=1&amp;page=2">Show 2 more date ranges</a>' in html
        assert f'data-progress-url="{fragment}?request={request.pk}&amp;all=1&amp;page=2"' in html
        assert (view == url) == ("retrospective-result" in html)
    shown = client.get(url, {**query, "reason": "too_few_members"}).content.decode()
    assert "4 Apr 2026 \u2013 3 May 2026 · 08:40" in shown
    assert "7 May 2026 · 08:40" in shown
    assert "19 May 2026 · 08:40" in shown
    assert "16 May 2026 · 08:40" in shown
    assert "Show 2 more date ranges" not in shown


@pytest.mark.parametrize(
    ("language", "label"),
    [("en", "Show 1 more date range"), ("tr", "1 tarih aral\u0131ğ\u0131 daha göster")],
)
def test_one_hidden_failure_range_uses_the_singular_label(
    monkeypatch: pytest.MonkeyPatch, language: str, label: str
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts, FIRST, FIRST + timedelta(days=6))
    days = [FIRST + timedelta(days=offset) for offset in range(0, 7, 2)]
    request.units.filter(target_date__in=days).update(
        status="done", outcome="not_computed", reason="missing_hours", finished_at=NOW
    )
    finish(request)
    client, _ = verified_admin()
    html = client.get(
        progress_url(system.region.pk), HTTP_ACCEPT_LANGUAGE=language
    ).content.decode()
    assert f">{label}</a>" in html


@pytest.mark.parametrize("later", [timedelta(0), timedelta(hours=1, minutes=10)])
def test_the_capped_default_ends_on_the_newest_day_without_an_estimate(
    monkeypatch: pytest.MonkeyPatch, later: timedelta
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    latest_slot = local_slot(LAST - timedelta(days=1), TIMES[0], ZoneInfo(system.region.timezone))
    assert latest_slot is not None
    held_issue(facts, day=LAST, slot=latest_slot + later)
    monkeypatch.setattr(retrospective_reads, "MAX_UNITS", 100)
    client, _ = verified_admin()
    url = page_url(system.region.pk)
    html = client.get(url).content.decode()
    fields = Controls(html).inputs
    assert fields["first_day"][0]["value"] == "2026-08-22"
    assert fields["last_day"][0]["value"] == "2026-11-29"
    assert "Whole period (" not in html
    selection = {"first_day": str(FIRST), "last_day": str(LAST)}
    assert "Choose up to 100 days." in client.get(url, selection).content.decode()


def test_the_default_leaves_out_outer_days_estimated_at_another_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    for day in (FIRST, LAST - timedelta(days=1), LAST):
        hold_day(facts, day, "09:50")
    client, _ = verified_admin()
    html = client.get(page_url(system.region.pk)).content.decode()
    fields = Controls(html).inputs
    assert fields["first_day"][0]["value"] == "2026-04-05"
    assert fields["last_day"][0]["value"] == "2026-11-28"
    assert "To calculate: 238 " in html
    assert "Whole period (4 Apr 2026 \u2013 30 Nov 2026)" in html


def test_nothing_is_offered_when_every_day_is_estimated_at_another_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    hold_every_day(facts, "09:50")
    client, _ = verified_admin()
    html = client.get(page_url(system.region.pk)).content.decode()
    assert "No days left to calculate." in html
    assert "Start calculation" not in html


def test_a_pinned_finished_calculation_links_to_the_running_calculation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    prior = start(system, facts, now=NOW - timedelta(minutes=1))
    finish(prior)
    client, _ = verified_admin()
    path = page_url(system.region.pk)
    query = {"request": prior.pk}
    assert "Other calculations" not in client.get(path, query).content.decode()
    active = start(system, facts)
    html = client.get(path, query).content.decode()
    assert "Open the running calculation</a>" in html
    assert f'href="{path}">Open the running calculation</a>' in html
    assert f'href="?request={active.pk}"' in html
    assert f'href="?request={prior.pk}"' not in html


def test_other_calculations_take_ten_after_excluding_the_shown_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enrolled = NOW - timedelta(days=12)
    system, _, facts = retrospective_plant(monkeypatch, enrolled_at=enrolled)
    requests = []
    for offset in range(11, 0, -1):
        day = enrolled.date() - timedelta(days=offset)
        request = start(system, facts, day, day, now=NOW - timedelta(days=offset))
        finish(request)
        requests.append(request)
    client, _ = verified_admin()
    html = client.get(page_url(system.region.pk)).content.decode()
    assert "Other calculations" in html
    history = html.split("Other calculations", 1)[1]
    assert f'href="?request={requests[-1].pk}"' not in history
    links = [f'href="?request={request.pk}"' for request in reversed(requests[:-1])]
    assert [history.index(link) for link in links] == sorted(history.index(link) for link in links)
    assert f'<a class="text-link" {links[0]}>17 Nov 2026 · 08:40</a>' in history
    assert f"Started by {system.admin.username} · 29 Nov 2026 13:00" in history


def test_full_results_limit_the_read_to_fifty_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _, facts = retrospective_plant(monkeypatch)
    request = start(system, facts, DAY - timedelta(days=149), DAY)
    finish(request)
    client, _ = verified_admin()
    with CaptureQueriesContext(connection) as queries:
        response = client.get(page_url(system.region.pk), {"all": 1, "request": request.pk})
    assert response.status_code == 200
    unit_reads = [
        row["sql"]
        for row in queries.captured_queries
        if 'FROM "method_forecasts_retrospectiveunit"' in row["sql"]
    ]
    assert any("LIMIT 50" in sql for sql in unit_reads), unit_reads


def test_stale_estimates_keep_the_form_open_and_count_as_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.method_issues import count_stations

    system, plant, facts = retrospective_plant(monkeypatch)
    one_day(plant)
    hold_day(facts, FIRST, TIMES[0])
    count_stations(plant, system.admin, NOW)
    client, _ = verified_admin()
    url = page_url(system.region.pk)
    assert "Start calculation" in client.get(url).content.decode()
    preview = reverse("admin:workspace_retrospective_preview", args=(system.region.pk,))
    values = body(FIRST, FIRST, facts=facts)
    assert "To calculate: 1" in client.get(preview, values).content.decode()
    assert client.post(url, values).status_code == 302
    assert RetrospectiveUnit.objects.get().status == "pending"


def test_automatic_replacements_have_their_own_counts_and_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.orchestration.reconcile import reconcile
    from tests.support.method_issues import count_stations

    system, plant, facts = retrospective_plant(monkeypatch)
    held_issue(facts)
    count_stations(plant, system.admin, NOW)
    reconcile(NOW)
    assert RetrospectiveRequest.objects.count() == 1
    request = RetrospectiveRequest.objects.get()
    finish(request, "replaced")
    client, _ = verified_admin()
    for language, origin, summary, state in (
        ("en", "Started automatically", "Replaced 1", "Replaced"),
        ("tr", "Otomatik başlat\u0131ld\u0131", "Yenilenen 1", "Yenilendi"),
    ):
        for url in (page_url(plant.region_id), progress_url(plant.region_id)):
            html = client.get(url, {"all": 1}, HTTP_ACCEPT_LANGUAGE=language).content.decode()
            assert origin in html
            assert summary in html
            if url == page_url(plant.region_id):
                assert f"{state}</span>" in html


@pytest.mark.parametrize(
    ("language", "outcome", "announcement"),
    [
        ("en", "computed", "Finished · Calculated 1 · Not calculated 0"),
        ("tr", "computed", "Tamamland\u0131 · Hesaplanan 1 · Hesaplanamayan 0"),
        ("en", "not_computed", "Finished · Replaced 0 · Not calculated 1"),
        ("tr", "not_computed", "Tamamland\u0131 · Yenilenen 0 · Hesaplanamayan 1"),
    ],
)
def test_an_automatic_run_of_missing_days_announces_what_it_calculated(
    monkeypatch: pytest.MonkeyPatch, language: str, outcome: str, announcement: str
) -> None:
    from pyracast.method_forecasts.retrospective import create_locked_request
    from pyracast.method_forecasts.retrospective_freshness import Slot, SlotAssessment, SlotState

    _, plant, facts = retrospective_plant(monkeypatch)
    request = create_locked_request(
        RetrospectiveRequest(
            plant=plant,
            facts=facts,
            capacity=capacity_of(plant),
            origin="automatic",
            first_day=DAY,
            last_day=DAY,
            times=["08:40"],
            created_at=NOW,
        ),
        (SlotAssessment(Slot(DAY, SLOT), SlotState.ABSENT),),
    )
    finish(request, outcome, "missing_hours" if outcome == "not_computed" else "")
    client, _ = verified_admin()
    html = client.get(progress_url(plant.region_id), HTTP_ACCEPT_LANGUAGE=language).content.decode()
    assert f'data-completion-announcement="{announcement}"' in html


@pytest.mark.parametrize("live", [False, True])
def test_invalid_outages_never_announce_a_saved_selection(
    monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    from pyracast.incidents.models import IncidentRevision
    from pyracast.plants.models import MethodIssueOrigin
    from tests.support.incidents import incident

    system, plant, facts = retrospective_plant(monkeypatch)
    held_issue(facts)
    if live:
        slot = SLOT - timedelta(days=1)
        held_issue(
            facts,
            day=DAY - timedelta(days=1),
            slot=slot,
            origin=MethodIssueOrigin.LIVE,
            issued_at=slot,
        )
    row = incident(system, plant, SLOT, None)
    IncidentRevision.objects.create(incident=row, revision=2, snapshot={}, actor=system.member)
    client, _ = verified_admin()
    url = page_url(plant.region_id)
    response = client.post(url, body(DAY - timedelta(days=int(live)), DAY, facts=facts))
    request = RetrospectiveRequest.objects.get()
    assert response["Location"] == f"{url}?request={request.pk}"
    html = client.get(response["Location"]).content.decode()
    assert "The selected results are already saved." not in html
    assert "Stored outage records invalid" in html
    assert request.units.filter(outcome="already_there").count() == int(live)
