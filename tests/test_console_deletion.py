import re
from datetime import timedelta
from typing import Any

import pytest
from allauth.mfa.models import Authenticator
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from pyracast.accounts.models import Tenant
from pyracast.deletion_record import Counted, Deleted, Deletion, LiveScore, record_deletion
from pyracast.outreach.models import OfferState
from pyracast.platform_admin.deletion import COUNTS, KINDS
from pyracast.regions.models import RETENTION, Region
from pyracast.trash import purge_expired
from pyracast.workspace_deletion import purge_bin
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.offers import sent_offer
from tests.support.plant_operations import ConfiguredPlant, make_plant
from tests.support.step_up import with_proof
from tests.support.trash_operations import revised_observation, sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def touched(client: Client, operator: User, *, age: float = 0) -> None:
    """The operator used a passkey `age` seconds ago."""
    key, _created = Authenticator.objects.get_or_create(
        user=operator, type="webauthn", defaults={"data": {"name": "Computer key"}}
    )
    with_proof(client, operator, "mfa", age=age, reauthenticated=True, type="webauthn", id=key.pk)


def url(name: str, *args: int) -> str:
    return reverse(f"admin:{name}", args=args)


def text_of(response: Any) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", response.content.decode()).split())


def region_of(plant: ConfiguredPlant) -> Region:
    return Region.objects.get(pk=plant.region_id)


def final_form(client: Client, page: str, **changes: str) -> dict[str, str]:
    form = client.get(page).context["form"]
    return {
        "seen": form["seen"].value(),
        "typed": form.phrase,
        "asked_by": "Phone, the owner, today",
        **changes,
    }


def test_a_plant_goes_to_the_bin_and_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    revised_observation(system, plant, 2)
    client, _operator = verified_admin()
    page = url("workspace_plant_deletion", plant.region_id)
    workspace = url("workspace_tenant", system.tenant.pk)

    plant_page = client.get(url("workspace_plant", plant.region_id))
    assert page in plant_page.content.decode()
    shown = client.get(page)
    assert shown.context["counts"] == [(COUNTS[Counted.PRODUCTION_VALUES], 1)]
    assert "#decision-title" in shown.content.decode()

    for _press in range(2):
        response = client.post(page, {"asked_by": ""})
        assert (response.status_code, response["Location"]) == (302, workspace)
    assert region_of(plant).deleted_at == NOW

    (row,) = client.get(workspace).context["deleted_plants"]
    assert (row["name"], row["until"], row["leaving"]) == (plant.name, NOW + RETENTION, False)
    for _press in range(2):
        response = client.post(url("workspace_plant_restore", plant.region_id))
        assert response["Location"] == url("workspace_plant", plant.region_id)
    assert region_of(plant).deleted_at is None
    assert not client.get(workspace).context["deleted_plants"]


@pytest.mark.parametrize(
    ("changes", "proof_age"),
    [
        ({"typed": "Plant"}, 0),
        ({"asked_by": ""}, 0),
        ({"seen": (NOW - timedelta(days=1)).isoformat()}, 0),
        ({}, 3600),
        ({}, None),
    ],
    ids=["name without its number", "nobody asked", "another deletion", "old passkey", "none"],
)
@pytest.mark.parametrize("kind", ["plant", "workspace"])
def test_a_final_deletion_needs_everything(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    kind: str,
    changes: dict[str, str],
    proof_age: float | None,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, operator = verified_admin()
    if proof_age is not None:
        assert proof_age == 0 or proof_age > settings.ACCOUNT_REAUTHENTICATION_TIMEOUT
        touched(client, operator, age=proof_age)
    if kind == "plant":
        client.post(url("workspace_plant_deletion", plant.region_id), {})
        page = url("workspace_plant_deletion_final", plant.region_id)
    else:
        client.post(url("workspace_tenant_deletion", system.tenant.pk), {})
        page = url("workspace_tenant_deletion_final", system.tenant.pk)

    client.post(page, final_form(client, page, **changes))

    assert region_of(plant).purge_started_at is None
    assert Tenant.objects.get(pk=system.tenant.pk).purge_started_at is None


def test_one_passkey_touch_allows_one_final_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    other = sibling_plant(system)
    client, operator = verified_admin()
    for region_id in (plant.region_id, other.region_id):
        client.post(url("workspace_plant_deletion", region_id), {})
    page = url("workspace_plant_deletion_final", plant.region_id)
    next_page = url("workspace_plant_deletion_final", other.region_id)

    touched(client, operator)
    answers = [client.post(path, final_form(client, path)) for path in (page, next_page)]

    assert [answer.status_code for answer in answers] == [302, 400]
    assert "Confirm with your passkey" in text_of(answers[1])
    assert Region.objects.get(pk=other.region_id).purge_started_at is None

    touched(client, operator)
    assert client.post(next_page, final_form(client, next_page)).status_code == 302
    assert Region.objects.get(pk=other.region_id).purge_started_at == NOW


def test_a_plant_leaves_for_good_and_stays_in_the_records(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client, operator = verified_admin()
    touched(client, operator)
    client.post(url("workspace_plant_deletion", plant.region_id), {})
    page = url("workspace_plant_deletion_final", plant.region_id)
    form = final_form(client, page)
    assert form["typed"] == f"{plant.name} / {plant.pk}"

    for _press in range(2):
        response = client.post(page, form)
        assert response["Location"] == url("workspace_tenant", system.tenant.pk)

    workspace = client.get(url("workspace_tenant", system.tenant.pk))
    assert [row["leaving"] for row in workspace.context["deleted_plants"]] == [True]
    assert url("workspace_plant_restore", plant.region_id) not in workspace.content.decode()
    purge_expired(NOW)
    assert not Region.objects.filter(pk=plant.region_id).exists()
    records = client.get(url("workspace_deletion_records"))
    (row,) = records.context["rows"]
    assert (row["name"], row["number"], row["asked_by"], row["person"]) == (
        plant.name,
        plant.pk,
        "Phone, the owner, today",
        operator.username,
    )


def test_a_workspace_goes_and_comes_back_in_one_act(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client, operator = verified_admin()
    touched(client, operator)
    tenant = system.tenant.pk
    page, home = url("workspace_tenant_deletion", tenant), url("workspace_tenant", tenant)
    assert page in client.get(home).content.decode()
    assert client.get(page).context["plants"] == [plant.name]

    assert client.post(page, {"asked_by": "Phone, the owner"})["Location"] == home

    shown = client.get(home)
    assert shown.context["restorable"]
    assert [row["name"] for row in shown.context["plants"]] == [plant.name]

    def listed(kind: str) -> list[int]:
        shown = client.get(url("workspace_tenants"), {"type": kind})
        return [row.pk for row in shown.context["page_obj"]]

    assert (listed("all"), listed("deleted")) == ([], [tenant])
    for closed in ("workspace_tenant_name", "workspace_invitation_new"):
        assert client.get(url(closed, tenant)).status_code == 404
    assert client.get(url("workspace_plant_deletion", plant.region_id)).status_code == 404

    assert client.post(url("workspace_tenant_restore", tenant))["Location"] == home
    assert region_of(plant).deleted_at is None
    assert listed("all") == [tenant]

    client.post(page, {})
    final = url("workspace_tenant_deletion_final", tenant)
    assert client.post(final, final_form(client, final))["Location"] == home
    assert not client.get(home).context["restorable"]
    for _cycle in range(2):
        purge_bin(NOW)
    assert client.get(home).status_code == 404
    kinds = [row["kind"] for row in client.get(url("workspace_deletion_records")).context["rows"]]
    assert sorted(map(str, kinds)) == ["Plant", "Workspace"]


def test_a_running_offer_leaves_no_button(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    offer = sent_offer(plant, system.admin, NOW - timedelta(days=40), state=OfferState.ACCEPTED)
    client, _operator = verified_admin()
    for page in (
        url("workspace_plant_deletion", plant.region_id),
        url("workspace_tenant_deletion", system.tenant.pk),
    ):
        response = client.get(page)
        assert offer.number in text_of(response)
        assert 'class="btn btn--danger"' not in response.content.decode()
        assert client.post(page, {}).status_code == 400
    assert region_of(plant).deleted_at is None


def test_the_records_name_every_kind_and_count(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    assert (set(KINDS), set(COUNTS)) == (set(Deleted), set(Counted))
    for kind in Deleted:
        record_deletion(
            system.admin,
            Deletion(
                kind=kind,
                tenant_id=system.tenant.pk,
                workspace=system.tenant.name,
                object_id=plant.pk,
                name=plant.name,
                asked_by="Phone, the owner",
                counts=dict.fromkeys(Counted, 1234),
                first_day=NOW.date(),
                last_day=NOW.date(),
                live_score=LiveScore(120, 1300, 41.0, 1000.0),
                do_not_call=True,
            ),
        )
    client, _operator = verified_admin()
    page = url("workspace_deletion_records")
    assert "Forecast error 4.1% over 120 days" in text_of(client.get(page))
    turkish = text_of(client.get(page, HTTP_ACCEPT_LANGUAGE="tr"))
    assert "yüzde 4,1 (120 gün)" in turkish
    assert "Üretim değeri: 1.234" in turkish
    assert page in client.get(url("workspace_settings")).content.decode()


def test_a_member_reaches_no_deletion_page(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    for name, pk in (
        ("workspace_plant_deletion", plant.region_id),
        ("workspace_tenant_deletion", system.tenant.pk),
        ("workspace_tenant_restore", system.tenant.pk),
    ):
        client.post(url(name, pk), {})
    assert region_of(plant).deleted_at is None
    assert Tenant.objects.get(pk=system.tenant.pk).deleted_at is None
