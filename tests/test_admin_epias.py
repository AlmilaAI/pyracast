from datetime import date, datetime, timedelta
from decimal import Decimal
from html import unescape
from re import DOTALL, findall, search
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from allauth.mfa.models import Authenticator
from django.contrib import messages
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import strip_tags
from django.utils.translation import override
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, UserLanguagePreference
from pyracast.epias import (
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    EpiasPlant,
)
from pyracast.errors import ErrorCode
from pyracast.metering import market_directory as lookup_module
from pyracast.metering.code_state import (
    plant_code_state,
    reviewed_market_code,
    workspace_code_state,
)
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.market_priority import DIRECTORY
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasSnapshot,
    EpiasSourceKind,
    PlantCodeProposal,
)
from pyracast.metering.plant_codes import propose_code
from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantConfiguration, PlantEvent
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import (
    ObservationInput,
    ProductionChange,
    change_production,
)
from pyracast.platform_admin.plant_list import waiting_step_actions
from pyracast.platform_admin.silent_record import silent_record_of
from pyracast.regions.models import Region, RegionStatus
from tests.support.admin_setup import form_fields, submitted_plant
from tests.support.api import expired_admin, verified_admin
from tests.support.approvals import approve_region
from tests.support.customer_ranks import mail_to, only_pyracast_looks
from tests.support.delivery_health import health_count
from tests.support.domain import NOW, System, make_system
from tests.support.immutable_rows import replace_rows
from tests.support.market_directory import check_proposal, publish
from tests.support.meter_periods import attach, release
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect
from tests.support.method_email import METHOD, issue
from tests.support.method_issues import enroll, present_version
from tests.support.plant_operations import make_plant
from tests.support.production_files import import_file
from tests.support.sites import submit_site
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

OTHER_PLANT = EpiasPlant(8, "40X0000000000002", "Other plant", "Other")


def connection_input(plant: Plant | None = None, /, **changes: Any) -> dict[str, Any]:
    proposal = (
        PlantCodeProposal.objects.open().filter(plant=plant).first() if plant is not None else None
    )
    payload: dict[str, Any] = {
        "action": "epias_connect",
        "epias-provider_plant_id": PROVIDER_PLANT.id,
        "epias-expected_version": plant_code_state(plant).version if plant is not None else "v",
    }
    if proposal is not None:
        payload["epias-proposal_id"] = proposal.pk
    return payload | changes


def _confirm_verified(client: Client, url: str, plant: Plant) -> Any:
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    return client.post(
        url,
        {
            "action": "epias_connect_proposal",
            "epias-proposal_id": proposal.pk,
            "epias-expected_version": plant_code_state(plant).version,
        },
    )


def _deliver_check(monkeypatch: pytest.MonkeyPatch, provider: FixtureClient) -> None:
    monkeypatch.setattr(lookup_module, "get_epias_client", lambda: provider)
    broker = StubBroker()
    actors = register_actors(broker)
    for _ in range(3):
        result = dict(dispatcher.phases(actors, timezone.now()))["metering"]()
        assert result.error == ""
        queue = broker.queues["epias"]
        if queue.empty():
            break
        message = Message.decode(queue.get_nowait())
        if message.actor_name != DIRECTORY:
            break
        actors[DIRECTORY](*message.args)


def _not_found(plant: Plant) -> None:
    lookup = _lookup_for(plant)
    lookup.outcome = "not_found"
    lookup.looked_up_at = NOW
    lookup.freeze_offer()
    lookup.save()


def test_a_lowercase_market_code_connects_to_the_verified_epias_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eic = cast(str, PROVIDER_PLANT.eic)
    system, plant = _console_plant(monkeypatch, approved=True, eic=f" {eic.lower()} ")
    _not_found(plant)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))

    response = client.post(url, connection_input(plant))

    assert response.status_code == 302, response.content
    assert not EpiasConnection.objects.exists()
    _deliver_check(monkeypatch, FixtureClient())
    assert not EpiasConnection.objects.exists()
    assert _confirm_verified(client, url, plant).status_code == 302
    assert EpiasConnection.objects.get(plant=plant).eic == eic
    assert client.get(f"/admin/plants/{system.region.pk}/code-holder/").status_code == 404


def test_admin_connects_without_membership_and_disconnects_after_approval_is_withdrawn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    _not_found(plant)
    provider = FixtureClient()
    client, actor = verified_admin()
    assert not Membership.objects.filter(user=actor).exists()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    before = client.get(url)
    assert before.status_code == 200
    assert b"EIC not found" in before.content
    assert b'id="id_epias-provider_plant_id"' in before.content
    assert provider.calls == 0
    response = client.post(url, connection_input(plant))
    assert (response.status_code, response.headers["Location"]) == (
        302,
        f"{url}#production-data-title",
    )
    assert not EpiasConnection.objects.exists()
    _deliver_check(monkeypatch, provider)
    assert not EpiasConnection.objects.exists()
    confirm = _confirm_verified(client, url, plant)
    assert (confirm.status_code, confirm.headers["Location"]) == (
        302,
        f"{url}#production-data-title",
    )
    connection = EpiasConnection.objects.get(plant=plant)
    assert connection.enabled
    assert connection.connected_by == actor
    assert connection.provider_plant_id == PROVIDER_PLANT.id
    assert connection.eic == PROVIDER_PLANT.eic
    assert EpiasCollectionJob.objects.filter(connection=connection, status="pending").count() == 2
    connected = PlantEvent.objects.get(plant=plant, action="epias_connected")
    assert connected.actor == actor
    assert connected.details["origin"] == "platform"
    page = client.get(url)
    assert b"Connected" in page.content
    assert b"Solar plant" in page.content
    assert b"40X000000000001R" in page.content
    assert provider.calls == 1

    system.region.status = "suspended"
    system.region.save(update_fields=("status",))
    page = client.get(url)
    assert not _production_controls(page.content.decode())
    fields = form_fields(page.content, "epias_disconnect") | {"action": "epias_disconnect"}
    response = client.post(url, fields)
    assert response.status_code == 302
    closed = EpiasConnection.objects.get(pk=connection.pk)
    assert not closed.enabled
    assert closed.disconnected_by == actor
    assert closed.reconnect_required
    assert not EpiasCollectionJob.objects.filter(status__in=("pending", "running")).exists()
    disconnected = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert disconnected.actor == actor
    assert disconnected.details["origin"] == "platform"
    page = client.get(url)
    assert b"Disconnected" in page.content
    assert b'value="epias_disconnect"' not in page.content
    assert b'value="epias_reconnect"' not in page.content
    assert provider.calls == 1


def test_a_double_submitted_disconnect_reports_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = _console_plant(monkeypatch, approved=True, eic="")
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=PROVIDER_PLANT.id,
        eic=CONSOLE_EIC,
        name=PROVIDER_PLANT.name,
        connected_by=operator,
    )
    fields = form_fields(client.get(url).content, "epias_disconnect") | {
        "action": "epias_disconnect"
    }

    first = client.post(url, fields, follow=True)
    second = client.post(url, fields)

    assert [notice.level for notice in first.context["messages"]] == [messages.SUCCESS]
    assert second.status_code == 400
    assert b"The EIC code details changed." in second.content
    event = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert event.actor == operator


def test_identical_connection_posts_queue_one_verification_and_one_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    _not_found(plant)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    payload = connection_input(plant)

    assert client.post(url, payload).status_code == 302
    assert client.post(url, connection_input(plant)).status_code == 302
    assert not EpiasConnection.objects.exists()
    provider = FixtureClient()
    _deliver_check(monkeypatch, provider)
    assert _confirm_verified(client, url, plant).status_code == 302

    assert PlantEvent.objects.filter(plant=plant, action="epias_connected").count() == 1
    assert list(EpiasConnectionRevision.objects.values_list("revision", "provider_plant_id")) == [
        (1, PROVIDER_PLANT.id)
    ]
    jobs = set(EpiasCollectionJob.objects.values_list("pk", "status"))
    assert len(jobs) == 2
    assert {status for _, status in jobs} == {"pending"}
    assert client.post(url, payload).status_code == 400
    assert set(EpiasCollectionJob.objects.values_list("pk", "status")) == jobs
    assert provider.calls == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"epias-provider_plant_id": 0},
        {"epias-provider_plant_id": 2**63},
        {"epias-settlement_plant_id": 2**63},
        {"epias-provider_plant_id": "not-an-id"},
        {"epias-expected_version": ""},
    ],
)
def test_invalid_epias_fields_never_reach_provider(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, object]
) -> None:
    system, _ = make_plant(monkeypatch)
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    client, _ = verified_admin()
    data = connection_input(**changes)
    response = client.post(reverse("admin:workspace_plant", args=(system.region.pk,)), data)
    assert response.status_code == 400
    assert set(response.context["epias_form"].errors) == {
        key.removeprefix("epias-") for key in changes
    }
    for field, value in data.items():
        assert response.context["epias_form"].data[field] == str(value)
    assert not response.context["action_form"].is_bound
    assert provider.calls == 0
    assert not EpiasConnection.objects.exists()
    assert not EpiasCollectionJob.objects.exists()


@pytest.mark.parametrize(
    "error",
    ["provider", "credentials", "rejected", "mismatch", "configuration", "stale", "missing"],
)
def test_connection_errors_are_safe_and_preserve_input(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    system, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    _not_found(plant)
    private_detail = "private-password-and-provider-response"
    raised = {
        "credentials": EpiasCredentialsError(CREDENTIALS_MISSING),
        "rejected": EpiasCredentialsError(CREDENTIALS_REJECTED),
    }

    def unavailable() -> None:
        raise raised.get(error, EpiasError(private_detail, retryable=False))

    provider = FixtureClient(
        unavailable if error in {"provider", "credentials", "rejected"} else lambda: None
    )
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    if error == "missing":

        def removed_plant(*args: object, **kwargs: object) -> None:
            raise Plant.DoesNotExist(private_detail)

        monkeypatch.setattr("pyracast.platform_admin.plant_review.connect_epias", removed_plant)
    if error == "configuration":
        system.region.status = "suspended"
        system.region.save(update_fields=("status",))
    data = connection_input(
        plant,
        **{
            "epias-provider_plant_id": PROVIDER_PLANT.id if error == "stale" else 99,
            **({"epias-expected_version": "stale-version"} if error == "stale" else {}),
        },
    )
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    response = client.post(url, data)
    assert provider.calls == 0
    refused = error in {"configuration", "missing", "stale"}
    if refused:
        assert response.status_code == 400
        for field, value in data.items():
            assert response.context["epias_form"].data[field] == str(value)
    else:
        assert response.status_code == 302
        _deliver_check(monkeypatch, provider)
        response = client.get(url)
    expected = {
        "provider": "Checking EIC",
        "credentials": "Checking EIC",
        "rejected": "Checking EIC",
        "mismatch": "plant ID and EIC did not match",
        "configuration": "technical details changed",
        "stale": "The EIC code details changed.",
        "missing": "technical details are unavailable or changed",
    }
    assert expected[error].encode() in response.content
    assert private_detail.encode() not in response.content
    assert not EpiasConnection.objects.exists()
    assert not EpiasCollectionJob.objects.exists()
    assert provider.calls == (0 if refused else 1)


@pytest.mark.parametrize("action", ["epias_connect", "epias_disconnect"])
@pytest.mark.parametrize(
    "identity",
    ["anonymous", "member", "staff", "unverified_admin", "inactive", "revoked_mfa"],
)
def test_connection_mutations_require_live_verified_admin(
    monkeypatch: pytest.MonkeyPatch, action: str, identity: str
) -> None:
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=8,
        eic="40X0000000000002",
        name="Saved plant",
        connected_by=system.admin,
    )
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    client = Client()
    if identity in {"inactive", "revoked_mfa"}:
        client, actor = verified_admin()
        if identity == "inactive":
            actor.is_active = False
            actor.save(update_fields=("is_active",))
        else:
            Authenticator.objects.filter(user=actor).delete()
    elif identity == "member":
        client.force_login(system.member)
    elif identity != "anonymous":
        actor = User.objects.create_user(
            username=identity, is_staff=True, is_superuser=identity == "unverified_admin"
        )
        client.force_login(actor)
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        connection_input(action=action),
    )
    assert response.status_code == 302
    assert provider.calls == 0
    connection.refresh_from_db()
    assert connection.enabled
    assert connection.provider_plant_id == 8
    assert connection.eic == "40X0000000000002"
    assert not PlantEvent.objects.filter(action__startswith="epias_").exists()


@pytest.mark.parametrize("action", ["epias_connect", "epias_disconnect"])
def test_connection_mutations_enforce_csrf(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=8,
        eic="40X0000000000002",
        name="Saved plant",
        connected_by=system.admin,
    )
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    client, _ = verified_admin(enforce_csrf_checks=True)
    response = client.post(
        reverse("admin:workspace_plant", args=(system.region.pk,)),
        connection_input(action=action),
    )
    assert response.status_code == 403
    assert provider.calls == 0
    connection.refresh_from_db()
    assert connection.enabled
    assert connection.provider_plant_id == 8
    assert not PlantEvent.objects.filter(action__startswith="epias_").exists()


def test_pending_or_missing_plant_disables_connection_without_provider_io() -> None:
    system = make_system()
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(system.region.pk,))
    page = client.get(url)
    assert not _production_controls(page.content.decode())
    assert client.post(url, connection_input()).status_code == 400
    holder = f"/admin/plants/{system.region.pk}/code-holder/"
    assert client.get(holder).status_code == 404
    submitted_plant(system)
    page = client.get(url)
    assert not _production_controls(page.content.decode())
    assert client.post(url, connection_input()).status_code == 400
    assert not EpiasConnection.objects.exists()
    assert client.put(url).status_code == 405


CONSOLE_EIC = "40X000000000001R"
LONG_DIRECTORY_NAME = "Northern Ridge Solar Production and Grid Connection Station " * 4
PRODUCTION_ACTIONS = ("epias_connect", "epias_connect_proposal", "epias_reconnect", "epias_retry")


def _console_plant(
    monkeypatch: pytest.MonkeyPatch, *, approved: bool, eic: str
) -> tuple[System, Plant]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=approved)
    start = NOW.date() - timedelta(days=2)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=start, name="Array"),
        Values(100, 130, start),
    )
    if eic:
        propose_code(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            code=eic,
            from_creation=True,
        )
    return system, plant


def _production_controls(html: str) -> list[str]:
    return [
        action for action in findall(r'value="(epias_\w+)"', html) if action in PRODUCTION_ACTIONS
    ]


def _approval_summary_text(html: str) -> str | None:
    match = search(
        r'<p class="production-state production-state--approval">\s*'
        r'<a href="#production-data-title">(.*?)</a>',
        html,
        DOTALL,
    )
    return " ".join(match.group(1).split()) if match else None


def _lookup_for(plant: Plant) -> PlantCodeProposal:
    return PlantCodeProposal.objects.open().get(plant=plant)


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        ("blank", "Not connected"),
        ("pending", "Checking EIC"),
        ("matched", f"EIC matched: {LONG_DIRECTORY_NAME.strip()}"),
        ("unnamed", "EIC matched without a registered name"),
        ("not_found", "EIC not found"),
        ("ambiguous", "EIC matches several plants"),
    ],
)
def test_both_approval_forms_show_current_eic_without_controlling_approval(
    monkeypatch: pytest.MonkeyPatch, outcome: str, message: str
) -> None:
    system, plant = _console_plant(
        monkeypatch, approved=False, eic="" if outcome == "blank" else CONSOLE_EIC
    )
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    provider = FixtureClient(lambda: pytest.fail("Review and approval must not read directories."))
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)

    first = client.get(url)
    assert first.status_code == 200, first.content
    assert b"Production data" in first.content
    lookup = None
    if outcome != "blank":
        lookup = _lookup_for(plant)
        if outcome != "pending":
            lookup.outcome = "matched" if outcome == "unnamed" else outcome
            if outcome == "unnamed":
                lookup.provider_plant_id = PROVIDER_PLANT.id
            lookup.looked_up_at = NOW
            if outcome == "matched":
                lookup.provider_plant_id = PROVIDER_PLANT.id
                lookup.epias_name = LONG_DIRECTORY_NAME.strip()
                lookup.freeze_offer()
            elif outcome == "ambiguous":
                lookup.candidates = [
                    {"directory": "realtime", "id": item.id, "name": item.name}
                    for item in (PROVIDER_PLANT, OTHER_PLANT)
                ]
            lookup.save()

    page = client.get(url)
    assert page.status_code == 200, page.content
    assert page.content.count(b'value="approve"') == 1
    html = unescape(page.content.decode())
    if outcome == "matched":
        assert html.count(message) == 1
        assert html.count(LONG_DIRECTORY_NAME.strip()) == 2
        assert _approval_summary_text(html) == (
            f"Production data: Matched in EPİAŞ (awaiting customer) · EIC {CONSOLE_EIC}"
        )
        page_tr = unescape(client.get(url, headers={"Accept-Language": "tr"}).content.decode())
        assert _approval_summary_text(page_tr) == (
            f"Üretim verisi: EPİAŞ'ta eşleşti (müşteri onay\u0131 bekleniyor) · EIC {CONSOLE_EIC}"
        )
    else:
        assert html.count(message) == 1
        if outcome == "blank":
            assert _approval_summary_text(html) is None
        else:
            assert _approval_summary_text(html) == (
                f"Production data: Not connected · EIC {CONSOLE_EIC}"
            )
            if outcome == "not_found":
                page_tr = unescape(
                    client.get(url, headers={"Accept-Language": "tr"}).content.decode()
                )
                assert _approval_summary_text(page_tr) == (
                    f"Üretim verisi: Bağl\u0131 değil · EIC {CONSOLE_EIC}"
                )
    assert _production_controls(html) == (["epias_retry"] if outcome == "unnamed" else [])
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()
    fields = form_fields(page.content, "approve")
    assert form_fields(client.get(url).content, "approve") == fields
    stale = client.post(url, fields | {"action": "approve", "expected_revision": "99"})
    assert stale.status_code == 400, stale.content
    response = client.post(url, fields | {"action": "approve"})
    assert response.status_code == 302, response.content
    system.region.refresh_from_db()
    assert system.region.status == "approved"
    if lookup is not None:
        refreshed = _lookup_for(plant)
        assert (refreshed.pk, refreshed.outcome) == (lookup.pk, lookup.outcome)
    assert provider.calls == 0


@pytest.mark.parametrize("reconnect", [False, True], ids=["connect", "legacy-reconnect"])
def test_console_submits_verification_before_any_directory_work(
    monkeypatch: pytest.MonkeyPatch, reconnect: bool
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic="" if reconnect else CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    connection = None
    if reconnect:
        connection = EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=PROVIDER_PLANT.id,
            eic=CONSOLE_EIC,
            name=PROVIDER_PLANT.name,
            enabled=False,
            reconnect_required=True,
            connected_by=operator,
        )
        action = "epias_reconnect"
    else:
        action = "epias_connect"

    page = client.get(url)
    assert b"Production data" in page.content
    if not reconnect:
        lookup = _lookup_for(plant)
        lookup.outcome = "not_found"
        lookup.looked_up_at = NOW
        lookup.freeze_offer()
        lookup.save()
        page = client.get(url)
        assert b"EIC not found" in page.content
    assert _production_controls(page.content.decode()) == [action]
    fields = form_fields(page.content, action)
    assert fields["epias-expected_version"] == plant_code_state(plant).version
    if not reconnect:
        fields.update({"epias-provider_plant_id": str(PROVIDER_PLANT.id)})
    payload = fields | {"action": action}

    response = client.post(url, payload)
    assert response.status_code == 302
    assert response.headers["Location"] == f"{url}#production-data-title"
    assert provider.calls == 0
    assert not EpiasConnection.objects.filter(plant=plant, enabled=True).exists()
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()
    pending = client.get(url)
    assert pending.content.count(b"Checking EIC") == 1
    assert not _production_controls(pending.content.decode())

    _deliver_check(monkeypatch, provider)
    assert provider.calls == 1
    assert not EpiasConnection.objects.filter(plant=plant, enabled=True).exists()
    assert _confirm_verified(client, url, plant).status_code == 302
    enabled = EpiasConnection.objects.get(plant=plant, enabled=True)
    assert enabled.connected_by == operator
    assert enabled.provider_plant_id == PROVIDER_PLANT.id
    if connection is not None:
        assert connection.pk == enabled.pk
    completed = client.get(url)
    assert b"Waiting for production readings" in completed.content
    assert b"Checking EIC" not in completed.content
    stale = client.post(url, payload)
    assert stale.status_code in {400, 409}, stale.content
    assert provider.calls == 1


def test_console_retry_returns_to_checking_without_reading_the_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    page = client.get(url)
    assert b"Production data" in page.content
    lookup = _lookup_for(plant)
    lookup.outcome = "matched"
    lookup.provider_plant_id = 71
    lookup.epias_name = ""
    lookup.looked_up_at = NOW
    lookup.save()
    provider = FixtureClient(lambda: pytest.fail("Retry must submit without a directory request."))
    monkeypatch.setattr("pyracast.metering.market_directory.get_epias_client", lambda: provider)
    action = "epias_retry"
    page = client.get(url)
    assert b"EIC matched without a registered name" in page.content
    assert _production_controls(page.content.decode()) == [action]
    fields = form_fields(page.content, action) | {"action": action}

    response = client.post(url, fields)
    assert (response.status_code, response.headers["Location"]) == (
        302,
        f"{url}#production-data-title",
    )
    pending = _lookup_for(plant)
    assert (pending.pk, pending.outcome) == (lookup.pk, "pending")
    page = client.get(url)
    assert page.content.count(b"Checking EIC") == 1
    assert not _production_controls(page.content.decode())
    response = client.post(url, fields)
    assert response.status_code in {302, 400, 409}, response.content
    after_repeat = _lookup_for(plant)
    assert (after_repeat.pk, after_repeat.available_at, after_repeat.outcome) == (
        pending.pk,
        pending.available_at,
        "pending",
    )
    assert provider.calls == 0


def test_console_counts_file_days_from_import_records_and_earlier_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert plant.current_configuration_id is not None
    scope = (Member(system.member), system.tenant.pk, plant.region_id, plant.pk)
    hour = timedelta(hours=1)
    first = NOW - timedelta(days=2)
    second = first + timedelta(days=1)
    zone = ZoneInfo(system.region.timezone)
    import_file(
        system,
        plant,
        [
            ObservationInput(first, first + hour, Decimal(0), source="Imported meter"),
            ObservationInput(first + hour, first + 2 * hour, Decimal(1), source="Imported meter"),
        ],
    )
    correction = change_production(
        *scope,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        changes=[
            ProductionChange(second, second + hour, None, "set", Decimal(1), source="CSV import")
        ],
    )
    page = client.get(url)
    assert page.status_code == 200, page.content
    assert b"1 day from file" in page.content
    assert b"2 days from file" not in page.content

    PlantEvent.objects.create(
        plant=plant,
        actor=system.member,
        action="production_changed",
        details={"origin": "csv_import", "created_ids": correction["ids"]},
    )
    english = client.get(url)
    imported = date_format(second.astimezone(zone).date(), "j M Y")
    assert f"2 days from file, the last {imported}" in english.content.decode()
    turkish = client.get(url, headers={"Accept-Language": "tr"})
    assert "Dosyadan 2 gün" in turkish.content.decode()

    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=PROVIDER_PLANT.id,
        settlement_plant_id=891,
        eic=CONSOLE_EIC,
        name=PROVIDER_PLANT.name,
        connected_by=operator,
    )
    configuration_start = plant.current_configuration
    assert configuration_start is not None
    before_start = datetime.combine(
        configuration_start.production_start - timedelta(days=1), datetime.min.time(), zone
    )
    _archive_day(
        connection,
        first,
        EpiasSourceKind.REALTIME_GENERATION,
        provider_id=7,
        value="0",
        other_readings=(
            {"total_mwh": 1},
            {
                "total_mwh": "-1",
                "period_start": second.isoformat(),
                "period_end": (second + hour).isoformat(),
            },
            {
                "total_mwh": "1",
                "period_start": before_start.isoformat(),
                "period_end": (before_start + hour).isoformat(),
            },
        ),
    )
    _archive_day(
        connection, first, EpiasSourceKind.SETTLEMENT_INJECTION, provider_id=891, value="1"
    )
    _archive_day(connection, second, EpiasSourceKind.REALTIME_GENERATION, provider_id=7, value=None)
    _archive_day(
        connection, second, EpiasSourceKind.SETTLEMENT_INJECTION, provider_id=903, value="1"
    )

    page = client.get(url)
    held = date_format(first.astimezone(zone).date(), "j M Y")
    assert f"1 day · latest {held}" in page.content.decode()
    assert page.content.count(b"2 days from file") == 1


def _archive_day(
    connection: EpiasConnection,
    starts: datetime,
    source: EpiasSourceKind,
    *,
    provider_id: int,
    value: str | None,
    other_readings: tuple[dict[str, object], ...] = (),
) -> None:
    configuration = connection.plant.current_configuration
    assert configuration is not None
    identity = {"id": provider_id, "eic": connection.eic}
    day = starts.astimezone(ZoneInfo(configuration.timezone)).date()
    job = EpiasCollectionJob.objects.create(
        connection=connection,
        plant=connection.plant,
        configuration=configuration,
        connection_revision=connection.revision,
        source_kind=source,
        target_date=day,
        provider_plant=identity,
        scheduled_for=NOW,
        available_at=NOW,
        status="succeeded",
    )
    EpiasSnapshot.objects.create(
        job=job,
        connection=connection,
        configuration=configuration,
        source_kind=source,
        target_date=day,
        provider_plant=identity,
        attempt=1,
        collected_at=NOW,
        available_at=NOW,
        readings=[
            {
                "period_start": starts.isoformat(),
                "period_end": (starts + timedelta(hours=1)).isoformat(),
                "total_mwh": value,
            },
            *other_readings,
        ],
        raw_payload={},
        content_sha256="a" * 64,
    )


@pytest.mark.parametrize("owner_connected", [True, False], ids=["owned", "also-declared"])
def test_console_review_excludes_other_plants_with_the_same_code(
    monkeypatch: pytest.MonkeyPatch, owner_connected: bool
) -> None:
    system, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert b"Production data" in client.get(url).content
    start = NOW.date() - timedelta(days=2)
    other_region = submit_site(
        Member(system.member),
        system.tenant.pk,
        PlantParameters(production_start=start, name="Other array"),
        Values(100, 130, start),
        latitude=41,
        longitude=29,
    )
    other_plant = Plant.objects.get(region=other_region)
    propose_code(
        Member(system.member),
        system.tenant.pk,
        other_region.pk,
        other_plant.pk,
        code=CONSOLE_EIC,
        from_creation=True,
    )
    approve_region(operator, other_region.pk, NOW, verified_market_code=False)
    other = Plant.objects.get(region=other_region)
    for claimant in (plant, other):
        lookup = _lookup_for(claimant)
        lookup.outcome = "matched"
        lookup.provider_plant_id = PROVIDER_PLANT.id
        lookup.epias_name = PROVIDER_PLANT.name
        lookup.looked_up_at = NOW
        lookup.freeze_offer()
        lookup.save()
    if owner_connected:
        EpiasConnection.objects.create(
            plant=other,
            provider_plant_id=PROVIDER_PLANT.id,
            eic=CONSOLE_EIC,
            name=PROVIDER_PLANT.name,
            connected_by=operator,
        )
    html = unescape(client.get(url).content.decode())
    other_url = reverse("admin:workspace_plant", args=(other_region.pk,))
    assert f"EIC matched: {PROVIDER_PLANT.name}" in html
    assert "EIC also declared for:" not in html
    assert "EIC connected to another plant:" not in html
    assert other_url not in html
    assert not _production_controls(html)
    assert "code-holder/" not in html
    assert "Other array" not in html


def test_a_registration_in_review_names_the_silent_workspace_that_runs_its_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    silent_system, silent = make_plant(monkeypatch, label="silent")
    connect(silent, silent_system.admin)
    _, plant = _console_plant(monkeypatch, approved=False, eic=CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    line = "This plant's code already runs in"

    def review() -> str:
        return unescape(client.get(url).content.decode())

    assert line not in review()

    only_pyracast_looks(silent_system)
    page = review()
    assert f"{line} {silent_system.tenant.name}. Nobody outside Pyracast sees it." in page
    assert reverse("admin:workspace_tenant", args=(silent_system.tenant.pk,)) in page
    controls = _production_controls(page)

    present_version(monkeypatch, METHOD)
    facts = enroll(silent_system, silent, monkeypatch, with_feed=False)
    first = NOW.date() + timedelta(days=1)
    issue(facts, first, NOW, 5)
    since = date_format(first, "j M Y")
    page = review()
    assert f"{line} {silent_system.tenant.name}, with forecasts since {since}." in page
    assert _production_controls(page) == controls

    approve_region(operator, plant.region_id, NOW, verified_market_code=False)
    assert line not in review()


@pytest.mark.parametrize("case", ["customer's plant beside it", "suspended", "own workspace"])
def test_a_registration_in_review_names_no_workspace_to_invite_into_without_a_silent_record(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    silent_system, silent = make_plant(monkeypatch, label="silent")
    connect(silent, silent_system.admin)
    only_pyracast_looks(silent_system)
    _, plant = _console_plant(monkeypatch, approved=False, eic=CONSOLE_EIC)
    assert silent_record_of(plant) is not None

    if case == "customer's plant beside it":
        mail_to(sibling_plant(silent_system))
    elif case == "suspended":
        Region.objects.filter(pk=silent.region_id).update(status=RegionStatus.SUSPENDED)
    else:
        Region.objects.filter(pk=plant.region_id).update(tenant=silent_system.tenant, latitude=39.5)
        plant = Plant.objects.get(pk=plant.pk)

    assert silent_record_of(plant) is None


def test_console_reviews_conflicting_verified_identity_without_changing_the_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    client, operator = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    assert b"Production data" in client.get(url).content
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=716,
        eic=CONSOLE_EIC,
        name=PROVIDER_PLANT.name,
        connected_by=operator,
    )
    lookup = _lookup_for(plant)
    lookup.outcome = "matched"
    lookup.provider_plant_id = 916
    lookup.epias_name = OTHER_PLANT.name
    lookup.looked_up_at = NOW
    lookup.freeze_offer()
    lookup.save()

    page = client.get(url)
    html = unescape(page.content.decode())
    assert "Connected · Review EIC match" in html
    assert OTHER_PLANT.name in html
    assert "916" in html
    assert _production_controls(html) == ["epias_connect_proposal", "epias_reconnect"]
    connection.refresh_from_db()
    assert connection.enabled
    assert connection.provider_plant_id == 716
    assert not EpiasCollectionJob.objects.filter(plant=plant).exists()

    lookup.outcome = "ambiguous"
    lookup.provider_plant_id = connection.provider_plant_id
    lookup.candidates = [
        {"directory": "settlement", "id": 716, "name": "Settlement A"},
        {"directory": "settlement", "id": 834, "name": "Settlement B"},
    ]
    lookup.save()
    candidates = unescape(client.get(url).content.decode())
    assert "Connected · Review EIC match" in candidates
    candidate_text = " ".join(strip_tags(candidates).split())
    for name, settlement_id in (("Settlement A", 716), ("Settlement B", 834)):
        assert (
            f"{name} Real-time · Now: 716 · Found: 716 Settlement · Now: — · Found: {settlement_id}"
            in candidate_text
        )
    assert candidates.count(">Use this match</button>") == 2
    assert _production_controls(candidates) == ["epias_connect", "epias_connect", "epias_reconnect"]
    assert candidates.count('name="epias-provider_plant_id" value="716"') == 2
    assert 'name="epias-settlement_plant_id" value="716"' in candidates
    assert 'name="epias-settlement_plant_id" value="834"' in candidates

    lookup.outcome = "matched"
    lookup.candidates = []
    lookup.manual_error = "epias_provider_failure"
    lookup.save()
    with_error = unescape(client.get(url).content.decode())
    assert "EPİAŞ is currently unavailable" in with_error
    assert "epias_retry" in _production_controls(with_error)
    lookup.retired_at = NOW
    lookup.resolution = "superseded"
    lookup.save(update_fields=("retired_at", "resolution"))
    recovered = unescape(client.get(url).content.decode())
    assert "Connected" in recovered
    assert "EPİAŞ is currently unavailable" not in recovered


@pytest.mark.parametrize(
    ("realtime", "settlement", "message", "choices"),
    [
        ([], [], "EIC not found", []),
        ([7], [81, 82], "EIC matches several plants", [81, 82]),
        ([7, 8], [], "EIC matches several plants", [7, 8]),
    ],
)
def test_manual_identity_mismatch_shows_the_verified_recovery_choices(
    monkeypatch: pytest.MonkeyPatch,
    realtime: list[int],
    settlement: list[int],
    message: str,
    choices: list[int],
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    lookup = _lookup_for(plant)
    lookup.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    lookup.manual_candidates = [
        {"id": identifier, "directory": directory, "name": f"Unit {identifier}"}
        for directory, ids in (("realtime", realtime), ("settlement", settlement))
        for identifier in ids
    ]
    lookup.save()
    client, _ = verified_admin()
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    page = client.get(url)
    assert page.status_code == 200
    html = page.content.decode()
    assert message in html
    assert _production_controls(html) == ["epias_connect"] * max(1, len(choices))
    for identifier in choices:
        assert f"Unit {identifier}" in html


def test_a_plant_without_a_code_proposal_shows_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic=CONSOLE_EIC)
    _lookup_for(plant).delete()
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_plant", args=(plant.region_id,)))
    assert b"Not connected" in page.content
    assert not PlantCodeProposal.objects.filter(plant=plant).exists()
    holder = f"/admin/plants/{plant.region_id}/code-holder/"
    assert holder.encode() not in page.content
    assert client.get(holder, {"eic": CONSOLE_EIC}).status_code == 404


def test_connected_feed_exposes_each_ambiguous_settlement_identity_to_the_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = _console_plant(monkeypatch, approved=True, eic="")
    client, operator = verified_admin()
    EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=716,
        eic=CONSOLE_EIC,
        connected_by=operator,
        settlement_candidates=[
            {"id": value, "name": f"Settlement {value}", "directory": "settlement"}
            for value in (81, 82)
        ],
    )
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    html = client.get(url).content.decode()
    assert "Review EIC match" in html
    assert reviewed_market_code(plant) is None
    for value in (81, 82):
        assert f'name="epias-settlement_plant_id" value="{value}"' in html
    response = client.post(
        url,
        {
            "action": "epias_reconnect",
            "epias-expected_version": "",
        },
    )
    assert response.status_code == 400
    assert not PlantCodeProposal.objects.filter(verification__isnull=False).exists()


@pytest.mark.parametrize("language", ["en", "tr"])
def test_replacement_preview_and_collection_use_only_the_verified_pair(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    _, plant = _console_plant(monkeypatch, approved=True, eic="")
    assert plant.current_configuration is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=plant.current_configuration.pk),
        production_start=NOW.date() - timedelta(days=40),
    )
    plant.current_configuration.refresh_from_db()
    client, operator = verified_admin()
    from tests.support.meter_periods import Meter

    UserLanguagePreference.objects.create(user=operator, language=language)
    connection = attach(monkeypatch, plant, operator, NOW, Meter(11, 21, CONSOLE_EIC))
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    recheck_fields = form_fields(client.get(url).content, "epias_reconnect") | {
        "action": "epias_reconnect"
    }
    assert client.post(url, recheck_fields).status_code == 302

    renamed = EpiasPlant(12, CONSOLE_EIC, "Renamed Solar", "Solar")

    class RenamedClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (renamed,)

    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    check_proposal(proposal.pk, client=cast(EpiasClient, RenamedClient()))

    page = client.get(url)
    html = unescape(page.content.decode())
    candidate_block = html.split('id="production-candidate-1"', 1)[1].split("</div>", 1)[0]
    candidate_text = " ".join(strip_tags(candidate_block).split())
    assert ("Real-time · 12" if language == "en" else "Gerçek zamanl\u0131 · 12") in candidate_text
    assert "21" not in candidate_text

    confirm_fields = form_fields(page.content, "epias_connect_proposal") | {
        "action": "epias_connect_proposal"
    }
    assert client.post(url, confirm_fields).status_code == 302

    connection.refresh_from_db()
    assert (connection.provider_plant_id, connection.settlement_plant_id) == (12, None)
    jobs = EpiasCollectionJob.objects.filter(connection=connection, connection_revision=2)
    realtime_ids = set(
        jobs.filter(source_kind="realtime_generation").values_list("provider_plant__id", flat=True)
    )
    settlement_ids = set(
        jobs.filter(source_kind="settlement_injection").values_list("provider_plant__id", flat=True)
    )
    assert realtime_ids == {12}
    assert settlement_ids == set()


def test_recheck_confirmation_plan_and_version_use_the_same_connection_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.platform_admin import plant_review as plant_review_module
    from pyracast.platform_admin.production_review import production_review as real_review

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    _, plant = _console_plant(monkeypatch, approved=True, eic="")
    client, operator = verified_admin()
    from tests.support.meter_periods import Meter

    connection = attach(monkeypatch, plant, operator, NOW, Meter(716, 888, CONSOLE_EIC))
    PlantCodeProposal.objects.create(
        plant=plant,
        eic=CONSOLE_EIC,
        proposed_by=operator,
        proposed_at=NOW,
        origin="platform",
        manual_only=True,
        outcome="matched",
        provider_plant_id=716,
        settlement_plant_id=None,
        epias_name="Renamed Solar",
        offer_realtime_id=716,
        offer_settlement_id=None,
        offer_registered_name="Renamed Solar",
        available_at=NOW,
        looked_up_at=NOW,
    )

    class SameRealtimeClient(FixtureClient):
        def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
            return (EpiasPlant(716, CONSOLE_EIC, "Renamed Solar", "Solar"),)

    client_directory = cast(EpiasClient, SameRealtimeClient())
    for scope in DirectoryScope:
        assert publish(scope, client_directory, NOW).status == "succeeded"

    EpiasConnection.objects.filter(pk=connection.pk).update(settlement_plant_id=None)

    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    def enrich() -> None:
        try:
            EpiasConnection.objects.filter(pk=connection.pk).update(settlement_plant_id=888)
        finally:
            connections.close_all()

    enriched = False

    def enrich_between_reads(target: Any, moment: datetime) -> Any:
        nonlocal enriched
        if not enriched:
            enriched = True
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(enrich).result()
        return real_review(target, moment)

    monkeypatch.setattr(plant_review_module, "production_review", enrich_between_reads)
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    page = client.get(url)
    assert enriched is True
    assert "Settlement · 888" not in unescape(page.content.decode())
    page = client.get(url)
    html = unescape(page.content.decode())
    candidate_block = html.split('id="production-candidate-1"', 1)[1].split("</div>", 1)[0]
    candidate_text = " ".join(strip_tags(candidate_block).split())
    assert "Real-time · 716" in candidate_text
    assert "Settlement · 888" in candidate_text

    # An intervening enrichment AFTER page preparation must invalidate the page's version.
    confirm_fields = form_fields(page.content, "epias_connect_proposal") | {
        "action": "epias_connect_proposal"
    }
    EpiasConnection.objects.filter(pk=connection.pk).update(settlement_plant_id=999)
    stale_response = client.post(url, confirm_fields)
    assert stale_response.status_code == 400
    connection.refresh_from_db()
    assert (connection.provider_plant_id, connection.settlement_plant_id) == (716, 999)

    EpiasConnection.objects.filter(pk=connection.pk).update(settlement_plant_id=888)
    assert client.post(url, confirm_fields).status_code == 302
    connection.refresh_from_db()
    assert (connection.provider_plant_id, connection.settlement_plant_id) == (716, 888)


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("other", ["proposal", "released"])
def test_only_local_ambiguity_needs_a_console_decision(
    monkeypatch: pytest.MonkeyPatch, language: str, other: str
) -> None:
    _, a = make_plant(monkeypatch, label="north", eic=CONSOLE_EIC)
    system, b = make_plant(monkeypatch, label="south", eic=CONSOLE_EIC)
    _, third = make_plant(monkeypatch, label="west", eic=CONSOLE_EIC)
    PlantCodeProposal.objects.filter(plant__in=(a, b)).update(
        outcome="matched",
        provider_plant_id=PROVIDER_PLANT.id,
        epias_name=PROVIDER_PLANT.name,
        offer_realtime_id=PROVIDER_PLANT.id,
        offer_registered_name=PROVIDER_PLANT.name,
        looked_up_at=NOW,
    )
    if other == "released":
        attach(monkeypatch, b, system.admin, NOW)
        release(monkeypatch, b, system.admin, NOW)
    PlantCodeProposal.objects.filter(plant=third).update(
        outcome="ambiguous",
        looked_up_at=NOW,
        candidates=[
            {"directory": "realtime", "id": identifier, "name": name}
            for identifier, name in ((7, "West one"), (8, "West two"))
        ],
    )
    client, operator = verified_admin()
    UserLanguagePreference.objects.create(user=operator, language=language)
    url = reverse("admin:workspace_plant", args=(a.region_id,))
    html = unescape(client.get(url).content.decode())
    turkish = language == "tr"
    matched = "EIC eşleşti" if turkish else "EIC matched"
    assert f"{matched}: {PROVIDER_PLANT.name}" in html
    assert (
        "EIC başka santralde de bildirildi:" if turkish else "EIC also declared for:"
    ) not in html
    assert (
        "Önceki bağlant\u0131y\u0131 kontrol edin" if turkish else "Review previous connection"
    ) not in html
    assert reverse("admin:workspace_plant", args=(b.region_id,)) not in html
    assert b.name not in html
    assert "epias_connect_proposal" not in html
    refusal = _confirm_verified(client, url, a)
    assert refusal.status_code == 400
    assert not EpiasConnection.objects.filter(plant=a).exists()
    assert plant_code_state(a).proposal.state == "found"
    if other == "proposal":
        assert plant_code_state(b).proposal.state == "found"
    third_url = reverse("admin:workspace_plant", args=(third.region_id,))
    ambiguous = "EIC birden çok santralle eşleşti" if turkish else "EIC matches several plants"
    assert ambiguous in client.get(third_url).content.decode()
    with override(language):
        assert waiting_steps(NOW) == {third.region_id: (WaitingStep.PLANT_CODE_UNRESOLVED,)}
        (link,) = waiting_step_actions(NOW)[third.region_id]
        assert link.label == ("Santral kodunu kontrol edin" if turkish else "Check the plant code")
        assert link.url == f"{third_url}#production-data-title"


@pytest.mark.parametrize("language", ["en", "tr"])
def test_production_review_shows_only_the_local_connection(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from pyracast.trash import restore_region, trash_region
    from tests.support.meter_periods import detach

    system, a = make_plant(monkeypatch, label="north", eic=CONSOLE_EIC)
    other, b = make_plant(monkeypatch, label="south")
    proposal = _lookup_for(a)
    proposal.outcome = "matched"
    proposal.provider_plant_id = PROVIDER_PLANT.id
    proposal.epias_name = PROVIDER_PLANT.name
    proposal.looked_up_at = NOW
    proposal.freeze_offer()
    proposal.save()
    version = workspace_code_state(a).version
    attach(monkeypatch, b, other.admin, NOW)
    client, operator = verified_admin()
    UserLanguagePreference.objects.create(user=operator, language=language)
    tr = language == "tr"
    url = reverse("admin:workspace_plant", args=(a.region_id,))
    south = reverse("admin:workspace_plant", args=(b.region_id,))
    html = unescape(client.get(url).content.decode())
    assert b.name not in html
    assert south not in html
    assert other.tenant.name not in html
    assert ("EIC eşleşti" if tr else "EIC matched") in html
    assert "code-holder/" not in html
    assert ("Kod tutucusunu kontrol et" if tr else "Check code holder") not in html
    proposal.accepted_eic = proposal.eic
    proposal.accepted_realtime_id = proposal.provider_plant_id
    proposal.accepted_registered_name = proposal.epias_name
    proposal.accepted_by = system.member
    proposal.accepted_at = NOW
    proposal.accepted_origin = "workspace"
    proposal.accepted_version = version
    proposal.save()
    accepted = unescape(client.get(url).content.decode())
    assert ("EIC kabul edildi" if tr else "EIC accepted") in accepted
    assert b.name not in accepted
    assert south not in accepted
    restoring = "Yeniden bağlant\u0131 bekleniyor" if tr else "Reconnection pending"
    assert restoring not in client.get(south).content.decode()
    access = Member(other.member)
    trash_region(access, other.tenant.pk, b.region_id)
    restore_region(access, other.tenant.pk, b.region_id)
    assert restoring in client.get(south).content.decode()
    assert restoring not in client.get(url).content.decode()
    attach(monkeypatch, b, other.admin, NOW)
    detach(monkeypatch, b, other.admin, NOW)
    assert restoring not in client.get(south).content.decode()


def test_the_console_has_no_cross_plant_code_lookup() -> None:
    from django.urls import NoReverseMatch

    with pytest.raises(NoReverseMatch):
        reverse("admin:workspace_plant_code_holder", args=(1,))


@pytest.mark.parametrize("language", ["en", "tr"])
def test_market_controls_show_public_names_and_preserve_incidents_when_stopped(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from django.contrib.admin.models import LogEntry

    from pyracast.metering.models import (
        MeterCollection,
        MeterIncident,
        MeterPeriod,
        MeterRequirement,
    )

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    client, operator = verified_admin()
    page = "/admin/market-collection/"
    headers = {"Accept-Language": language}
    tr = language == "tr"
    empty = client.get(page, headers=headers)
    assert empty.status_code == 200
    assert (
        "Henüz sayaç ak\u0131ş\u0131 yok." if tr else "No meter feeds yet."
    ) in empty.content.decode()
    assert PROVIDER_PLANT.eic
    feed = MeterCollection.objects.create(
        eic=PROVIDER_PLANT.eic,
        provider_plant_id=7,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    day = NOW.date() - timedelta(days=1)
    period = MeterPeriod.objects.create(collection=feed, period_start=day, period_end=day)
    incident = MeterIncident.objects.create(
        collection=feed, period=period, fault_kind="response_changed", opened_at=NOW
    )
    stop = f"{page}{feed.pk}/stop/"
    reopen = f"{page}{feed.pk}/reopen/"
    check = f"{page}incidents/{incident.pk}/recheck/"
    body = client.get(page, headers=headers).content.decode()
    assert ("Aç\u0131k sorunlar" if tr else "Open incidents") in body
    assert ("Yeniden kontrol et" if tr else "Check again") in body
    assert ("Eksik kalan dönemler" if tr else "Remaining gaps") in body
    assert ("Yan\u0131t biçimi değişti." if tr else "The response format changed.") in body
    assert stop in body
    assert reopen not in body
    assert feed.eic in body
    assert health_count("open_market_incidents", NOW) == 1
    for invalid in (" ", "x" * 501):
        assert client.post(stop, {"reason": invalid, "expected_version": 1}).status_code == 400
    action = {"reason": "maintenance", "expected_version": 1}
    assert client.post(f"{page}99999999/stop/", action).status_code == 404
    assert client.post(f"{page}incidents/99999999/recheck/").status_code == 404
    assert client.post(stop, {**action, "expected_version": "invalid"}).status_code == 409
    already_active = client.post(reopen, action, headers=headers)
    assert already_active.status_code == 409
    assert ("Toplama zaten etkin." if tr else "Collection is already active.") in (
        already_active.content.decode()
    )
    assert client.post(stop, action).status_code == 302
    assert client.post(stop, action).status_code == 409
    already_stopped = client.post(stop, {**action, "expected_version": 2}, headers=headers)
    assert already_stopped.status_code == 409
    assert ("Toplama zaten durdurulmuş." if tr else "Collection is already stopped.") in (
        already_stopped.content.decode()
    )
    assert client.post(check).status_code == 409
    assert health_count("open_market_incidents", NOW) == 0
    assert health_count("paused_market_incidents", NOW) == 1
    body = client.get(page, headers=headers).content.decode()
    assert reopen in body
    assert check not in body
    assert stop not in body
    assert client.post(reopen, action).status_code == 409
    assert client.post(reopen, {**action, "expected_version": 2}).status_code == 302
    assert health_count("open_market_incidents", NOW) == 1
    assert MeterRequirement.objects.filter(period=period).count() == 1
    assert client.post(check).status_code == 302
    from tests.support.job_states import background_meter_competing, fail_meter_requirements

    assert MeterRequirement.objects.filter(period=period).count() == 1
    first_reqs = list(MeterRequirement.objects.filter(period=period, status="pending"))
    bg_1, bg_1_next = background_meter_competing(NOW, after=first_reqs)
    fail_meter_requirements(
        first_reqs,
        now=NOW,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=bg_1,
        expect_next=bg_1_next,
    )
    assert client.post(check).status_code == 302
    second_reqs = list(MeterRequirement.objects.filter(period=period, status="pending"))
    bg_2, bg_2_next = background_meter_competing(NOW, after=second_reqs)
    fail_meter_requirements(
        second_reqs,
        now=NOW,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=bg_2,
        expect_next=bg_2_next,
    )
    assert client.post(check).status_code == 302
    assert MeterRequirement.objects.filter(period=period, reason="incident_recheck").count() == 1
    incident.refresh_from_db()
    assert not incident.resolved_at
    entries = LogEntry.objects.filter(user=operator)
    assert entries.count() == 3
    assert {entry.object_repr for entry in entries} == {f"{feed.eic} realtime_generation 7"}
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=1))
    assert client.post(check).status_code == 302
    assert MeterRequirement.objects.filter(period=period, reason="incident_recheck").count() == 2
    incident.resolved_at = NOW + timedelta(hours=1)
    incident.save(update_fields=("resolved_at",))
    assert client.post(check).status_code == 409
    assert health_count("open_market_incidents", NOW + timedelta(hours=1)) == 0


@pytest.mark.parametrize(
    ("language", "line"),
    [
        ("en", "Months still missing</dt><dd>Aug 2026, Sep 2026</dd>"),
        ("tr", "Hâlâ gelmeyen aylar</dt><dd>Ağu 2026, Eyl 2026</dd>"),
    ],
)
def test_market_collection_names_settlement_months_still_missing_a_month_later(
    monkeypatch: pytest.MonkeyPatch, language: str, line: str
) -> None:
    from pyracast.metering.models import MeterCollection, MeterPeriod
    from tests.support.metering_settlement import link_settlement

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    link = link_settlement(monkeypatch)
    feed = MeterCollection.objects.get(eic=link.eic, source_kind="settlement_injection")
    periods = MeterPeriod.objects.filter(collection=feed)
    periods.update(coverage_state="empty")
    for month, state in ((7, "complete"), (8, "partial")):
        periods.filter(period_start=date(2026, month, 1)).update(coverage_state=state)
    client, _ = verified_admin()

    body = client.get("/admin/market-collection/", headers={"Accept-Language": language})

    assert line in body.content.decode()


def test_market_collection_refuses_active_subscriptions_visits_and_workspace_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.exceptions import PermissionDenied

    from pyracast.metering.collection_controls import set_collection_active
    from pyracast.metering.models import MeterCollection
    from tests.support.metering import connected
    from tests.support.support_visits import operator_in_visit

    system, plant, link = connected(monkeypatch)
    feed = MeterCollection.objects.get(eic=link.eic)
    page = "/admin/market-collection/"
    stop = f"{page}{feed.pk}/stop/"
    action = {"reason": "maintenance", "expected_version": 1}
    client, _ = verified_admin()
    body = client.get(page).content.decode()
    assert stop not in body
    assert plant.name in body
    assert client.post(stop, action).status_code == 409
    unconfirmed, _ = expired_admin()
    assert unconfirmed.post(stop, action).status_code == 403
    visitor, _ = operator_in_visit(system.tenant)
    assert visitor.get(page).status_code == 200
    assert visitor.post(stop, action).status_code == 409
    customer = Client()
    assert customer.get(page).headers["Location"] == f"/admin/login/?next={page}"
    assert customer.post(stop, action).headers["Location"] == f"/admin/login/?next={stop}"
    customer.force_login(system.member)
    assert customer.get(page).status_code == 302
    assert customer.post(stop, action).status_code == 302
    assert customer.post(f"{page}{plant.pk}/stop/", action).status_code == 302
    with pytest.raises(PermissionDenied):
        set_collection_active(
            system.member.pk, feed.pk, active=False, expected_version=1, reason="Stop"
        )
    feed.refresh_from_db()
    assert feed.status == "active"
    assert feed.state_version == 1


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("status", [503, None])
def test_a_market_incident_shows_no_request_codes(
    language: str,
    status: int | None,
) -> None:
    from pyracast.epias import EpiasError
    from pyracast.metering.models import (
        MeterCollection,
        MeterIncident,
        MeterPeriod,
        MeterRequirement,
        MeterTransmission,
    )
    from tests.support.job_states import fail_meter_requirement

    client, _ = verified_admin()
    assert PROVIDER_PLANT.eic
    feed = MeterCollection.objects.create(
        eic=PROVIDER_PLANT.eic,
        provider_plant_id=7,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    day = NOW.date() - timedelta(days=1)
    period = MeterPeriod.objects.create(collection=feed, period_start=day, period_end=day)
    req = MeterRequirement.objects.create(
        period=period,
        reason="repair",
        check_key="repair",
        available_at=NOW,
        scheduled_for=NOW,
    )
    error = (
        EpiasError("epias_request_failed", retryable=False, http_status=503)
        if status
        else EpiasError("epias_request_failed", retryable=False, transport="timeout")
    )
    req = fail_meter_requirement(
        req,
        now=NOW,
        mode="sent_failure",
        error=error,
        competing=(),
        expect_next=None,
    )
    cause = MeterTransmission.objects.get(requirement=req, generation=req.generation)
    MeterIncident.objects.create(
        collection=feed,
        period=period,
        fault_kind="repair_exhausted",
        opened_at=NOW,
        causal_transmission=cause,
    )
    page = "/admin/market-collection/"
    headers = {"Accept-Language": language}
    body = client.get(page, headers=headers).content.decode()
    # The request's codes are for the records, not for this page.
    assert cause.outcome_code not in body
    assert "HTTP 503" not in body
    directory = MeterIncident.objects.create(
        collection=feed, fault_kind="directory_omitted", opened_at=NOW
    )
    refused = client.post(f"{page}incidents/{directory.pk}/recheck/", headers=headers)
    assert refused.status_code == 409
    assert ("Dizin" if language == "tr" else "Directory") in refused.content.decode()
