import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from pyracast.accounts.authorization import Platform
from pyracast.deletion_record import Counted, Deleted, deletion_of, deletion_records
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.method_forecasts.retrospective import day_ahead_slot
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, PlantMethodFacts
from pyracast.trash import trash_region
from tests.support.api import expired_admin, verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.method_issues import VERSION
from tests.support.retrospective import DAY, NOW, held_issue, retrospective_plant
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True)

STEP = timedelta(days=1)
ESTIMATES = "workspace_delete_estimates"
LIVE = "workspace_delete_live_forecasts"
ASKED = "The firm, by phone on 30 December"


@pytest.fixture
def facts(monkeypatch: pytest.MonkeyPatch) -> PlantMethodFacts:
    return retrospective_plant(monkeypatch)[2]


def estimate(facts: PlantMethodFacts, day: date) -> MethodIssue:
    # No two forecasts of a day share their moment.
    slot = day_ahead_slot(day).slot_at + timedelta(hours=1)
    return held_issue(facts, day=day, slot=slot, issued_at=NOW, version=VERSION)


def live(facts: PlantMethodFacts, day: date) -> MethodIssue:
    slot = day_ahead_slot(day).slot_at
    return held_issue(
        facts,
        day=day,
        slot=slot,
        issued_at=slot + timedelta(minutes=5),
        origin=MethodIssueOrigin.LIVE,
        version=VERSION,
    )


def plant_page(facts: PlantMethodFacts) -> str:
    return reverse("admin:workspace_retrospective", args=(facts.plant.region_id,))


def address(facts: PlantMethodFacts, name: str, first: date, last: date) -> str:
    page = reverse(f"admin:{name}", args=(facts.plant.region_id,))
    return f"{page}?first_day={first}&last_day={last}"


def opened(client: Client, url: str, language: str = "en") -> tuple[str, dict[str, str]]:
    html = client.get(url, HTTP_ACCEPT_LANGUAGE=language).content.decode()
    seen = re.search(r'name="seen" value="([0-9a-f]{64})"', html)
    return html, {"seen": seen[1]} if seen else {}


def with_passkey(client: Client, actor: User, *, age: float = 0) -> None:
    key = Authenticator.objects.create(
        user=actor, type=Authenticator.Type.WEBAUTHN, data={"name": "key"}
    )
    with_proof(
        client,
        actor,
        "mfa",
        age=age,
        reauthenticated=True,
        type=Authenticator.Type.WEBAUTHN,
        id=key.pk,
    )


def test_past_estimates_go_with_one_press(series_reads: SeriesReads) -> None:
    client, actor = verified_admin()
    read, facts = series_reads, series_reads.facts
    before, day = local_day(-2), local_day(-1)
    morning = datetime.combine(before, time(8, 50), ZoneInfo("Europe/Istanbul"))
    shown_live = read.issue(-1, issued_at=morning, slot_at=morning)
    for offset in (-2, -1):
        read.retrospective(offset, time(8, 45))
    url = address(facts, ESTIMATES, before, day)
    page = client.get(plant_page(facts)).content.decode()
    assert f'action="{url.partition("?")[0]}"' in page
    assert f'value="{before}"' in page

    english, _ = opened(client, url)
    assert (
        "The model forecasts of 2 days are deleted; 1 day stays empty, "
        "1 day shows its live forecast." in english
    )
    assert "Live forecasts are not deleted." in english
    one, _ = opened(client, address(facts, ESTIMATES, day, day))
    assert "The model forecast of 1 day is deleted; 1 day shows its live forecast." in one
    turkish, seen = opened(client, url, "tr")
    assert (
        "2 günün model tahmini silinir; 1 gün boş kalır, "  # noqa: RUF001
        "1 günde canlı tahmin görünür." in turkish  # noqa: RUF001
    )
    assert "2 günün model tahminini sil" in turkish
    assert MethodIssue.objects.count() == 3

    response = client.post(url, seen, follow=True)
    result = RetrospectiveRequest.objects.get()
    assert response.redirect_chain == [(f"{plant_page(facts)}?request={result.pk}", 302)]
    html = response.content.decode()
    assert "Model forecasts deleted" in html
    assert "Deleted. To calculate these days again, use “Only certain days”." in html
    assert "Started by" not in html
    assert "All results" not in html
    assert set(MethodIssue.objects.all()) == {shown_live}
    assert result.actor == actor

    again = client.post(url, seen, follow=True)
    assert RetrospectiveRequest.objects.count() == 1
    assert again.redirect_chain[0] == (plant_page(facts), 302)


def test_a_press_after_the_days_changed_deletes_nothing(facts: PlantMethodFacts) -> None:
    client, _ = verified_admin()
    estimate(facts, DAY - 2 * STEP)
    estimate(facts, DAY)
    url = address(facts, ESTIMATES, DAY - 2 * STEP, DAY)
    _, seen = opened(client, url)
    estimate(facts, DAY - STEP)
    html = client.post(url, seen, follow=True).content.decode()
    assert "This page was out of date. Nothing was deleted." in html
    assert "The model forecasts of 3 days are deleted; 3 days stay empty." in html
    assert client.post(url, {}).status_code == 400
    assert MethodIssue.objects.count() == 3


def test_days_that_cannot_be_deleted_are_refused(facts: PlantMethodFacts) -> None:
    client, _ = verified_admin()
    assert client.get(address(facts, ESTIMATES, DAY, DAY)).status_code == 302
    estimate(facts, DAY - 5 * STEP)
    estimate(facts, DAY)
    live(facts, DAY)
    none = client.get(address(facts, ESTIMATES, DAY - STEP, DAY - STEP))
    assert none.status_code == 400
    assert "There is no model forecast on these days." in none.content.decode()
    live(facts, DAY - 5 * STEP)
    none = client.get(address(facts, LIVE, DAY - STEP, DAY - STEP))
    assert none.status_code == 400
    assert "There is no live forecast on these days." in none.content.decode()
    for name in (ESTIMATES, LIVE):
        outside = client.get(address(facts, name, DAY - 30 * STEP, DAY))
        assert outside.status_code == 400
        assert "Choose a day between" in outside.content.decode()
    # The live forecast of a day that also has an estimate waits for the estimate to go.
    html, seen = opened(client, address(facts, LIVE, DAY, DAY))
    assert "1 day stays. Delete the model forecast first:" in html
    assert not seen


def test_live_forecasts_need_the_name_who_asked_and_a_fresh_passkey(
    facts: PlantMethodFacts,
) -> None:
    client, actor = verified_admin()
    issue = live(facts, DAY)
    estimate(facts, DAY - STEP)
    live(facts, DAY - STEP)
    url = address(facts, LIVE, DAY - STEP, DAY)
    without, _ = opened(client, url)
    assert "This needs a passkey." in without
    assert 'data-passkey-action="deletion"' not in without
    with_passkey(client, actor, age=3600)
    turkish, _ = opened(client, url, "tr")
    assert "1 günün canlı tahminleri silinir; bu günler boş kalır." in turkish  # noqa: RUF001
    assert "Canlı tahminler geri gelmez." in turkish  # noqa: RUF001
    html, seen = opened(client, url)
    assert 'data-passkey-action="deletion"' in html
    name = facts.plant.name or facts.plant.region.name
    whole = {**seen, "plant_name": name, "asked_by": ASKED}
    for wrong in ({"plant_name": f"{name} 2"}, {"asked_by": " "}):
        assert client.post(url, {**whole, **wrong}).status_code == 400
    late = client.post(url, whole)
    assert late.status_code == 400
    assert "Confirm with your passkey, then press the button again." in late.content.decode()
    assert MethodIssue.objects.filter(pk=issue.pk).exists()
    assert not deletion_records().exists()

    with_passkey(client, actor)
    page = client.post(url, whole, follow=True).content.decode()
    assert "Live forecasts deleted" in page
    assert not MethodIssue.objects.filter(pk=issue.pk).exists()
    [entry] = deletion_records()
    record = deletion_of(entry)
    assert (record.kind, record.asked_by) == (Deleted.LIVE_FORECASTS, ASKED)
    assert (record.first_day, record.counts) == (DAY, {Counted.LIVE_DAYS: 1})


def test_one_passkey_touch_serves_one_deletion(facts: PlantMethodFacts) -> None:
    client, actor = verified_admin()
    days = [DAY - STEP, DAY]
    for day in days:
        live(facts, day)
    name = facts.plant.name or facts.plant.region.name

    def press(day: date) -> int:
        url = address(facts, LIVE, day, day)
        _, seen = opened(client, url)
        form = {**seen, "plant_name": name, "asked_by": ASKED}
        return client.post(url, form).status_code

    with_passkey(client, actor)
    assert [press(day) for day in days] == [302, 400]
    assert MethodIssue.objects.get().target_date == DAY
    with_passkey(client, actor)
    assert press(DAY) == 302


@pytest.mark.parametrize("name", [ESTIMATES, LIVE])
def test_only_a_confirmed_administrator_reaches_a_deletion(
    facts: PlantMethodFacts, name: str
) -> None:
    rows = {estimate(facts, DAY), live(facts, DAY - STEP)}
    url = address(facts, name, DAY - STEP, DAY)
    stranger = Client()
    stranger.force_login(User.objects.create(username="staff", is_staff=True))
    for client in (Client(), stranger):
        for response in (client.get(url), client.post(url, {"seen": "a" * 64})):
            assert response.status_code == 302
            assert response["Location"].startswith("/admin/login/")
    client, _ = expired_admin()
    assert client.post(url, {"seen": "a" * 64}).status_code == 403
    assert set(MethodIssue.objects.all()) == rows


@pytest.mark.parametrize("name", [ESTIMATES, LIVE])
def test_a_plant_that_is_not_there_has_no_page_to_delete_from(name: str) -> None:
    client, _ = verified_admin()
    assert client.get(reverse(f"admin:{name}", args=(1,))).status_code == 404


def test_a_press_that_waited_for_the_plants_deletion_finds_no_plant(
    facts: PlantMethodFacts,
) -> None:
    client, _ = verified_admin()
    _, other = verified_admin()
    issue = estimate(facts, DAY)
    url = address(facts, ESTIMATES, DAY, DAY)
    _, seen = opened(client, url)
    region = facts.plant.region

    _binned, answer = behind_open_transaction(
        lambda: trash_region(Platform(other), region.tenant_id, region.pk),
        lambda: client.post(url, seen),
        expect_waiter="blocks",
    )

    assert answer.status_code == 404
    assert MethodIssue.objects.filter(pk=issue.pk).exists()
    assert not RetrospectiveRequest.objects.exists()


def test_a_running_calculation_refuses_a_deletion(facts: PlantMethodFacts) -> None:
    client, actor = verified_admin()
    issue = estimate(facts, DAY)
    url = address(facts, ESTIMATES, DAY, DAY)
    _, seen = opened(client, url)
    RetrospectiveRequest.objects.create(
        plant=facts.plant,
        actor=actor,
        facts=facts,
        capacity=issue.capacity,
        origin="manual",
        first_day=DAY - STEP,
        last_day=DAY - STEP,
        times=["08:45"],
        created_at=NOW,
    )
    refused = client.post(url, seen)
    assert refused.status_code == 409
    assert "A calculation is running for this plant." in refused.content.decode()
    assert MethodIssue.objects.filter(pk=issue.pk).exists()
    assert "Delete model forecasts" not in client.get(plant_page(facts)).content.decode()
