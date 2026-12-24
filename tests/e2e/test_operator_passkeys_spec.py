import base64
import json
import time
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from allauth.account.internal.flows import login
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from cryptography.hazmat.primitives import serialization
from django.conf import settings
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts import security
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import SupportVisit, Tenant
from pyracast.connections.operations import create_account
from pyracast.forecasts.models import HistoricalReferenceImport
from pyracast.forecasts.validation import validate_binding
from pyracast.method_forecasts.models import RetrospectiveRequest
from pyracast.notifications.models import NotificationSettings, ReminderSchedule
from pyracast.plants.capacity import Values
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin import plant_review
from pyracast.regions.models import Region
from tests.support.account_sessions import account, with_totp
from tests.support.auth_lifecycle import PASSWORD
from tests.support.browser import live_settings, run_spec
from tests.support.domain import FakeAdapter, seed_binding, with_provider_site
from tests.support.gateway import Gateway
from tests.support.historical_reference_import import allow_import
from tests.support.notifications import store
from tests.support.passkeys import PasskeyDevice
from tests.support.retrospective import DAY, retrospective_plant
from tests.support.sites import submit_site

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def platform_operator(name: str) -> User:
    operator = account(name)
    operator.is_staff = operator.is_superuser = True
    operator.save(update_fields=["is_staff", "is_superuser"])
    return operator


def bridge_codes(operator: User) -> list[str]:
    with_totp(operator)
    return RecoveryCodes.activate(operator).generate_codes()


def browser_credential() -> tuple[int, str]:
    operator = platform_operator("console-passkey-operator")
    device = PasskeyDevice()
    key = device.seed(operator, "Phone")
    encoded = {
        "credentialId": base64.b64encode(device.identifier).decode(),
        "userHandle": base64.b64encode(device.user_handle).decode(),
        "privateKey": base64.b64encode(
            device.key.private_bytes(
                serialization.Encoding.DER,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        ).decode(),
    }
    return key.pk, json.dumps(encoded)


def with_reminders(region: Region, count: int) -> None:
    schedule = ReminderSchedule.objects.create(
        region=region, enabled=True, effective_from=timezone.now()
    )
    store(schedule, [f"recipient-{index}@example.test" for index in range(count)])


def test_an_operator_uses_passkeys_in_the_console_under_csp(
    web_gateway: Gateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    operator = platform_operator("console-enrolling-operator")
    codes = bridge_codes(operator)
    bridge = platform_operator("console-bridge-operator")
    bridge_recovery_codes = bridge_codes(bridge)
    key_id, credential = browser_credential()
    tenant = Tenant.objects.create(name="Support workspace")
    with monkeypatch.context() as fixture_clock:
        plain, plant, _facts = retrospective_plant(fixture_clock)
        system = with_provider_site(plain)
    review = submit_site(
        Member(system.member),
        system.tenant.pk,
        PlantParameters(name="Valley plant", production_start=DAY),
        Values(1, 1),
        latitude=39,
        longitude=36,
    )
    review_account = create_account(
        system.admin, provider="fixture", external_account_id="console-review", api_key=""
    )
    review_binding = seed_binding(
        system.admin,
        review.pk,
        provider_account_id=review_account.pk,
        site_id="console-review-site",
        capacity_kw=1,
    )
    validate_binding(system.admin, review_binding.pk, FakeAdapter(), timezone.now())
    plant.name = "Ridge plant"
    plant.save(update_fields=["name"])
    with_reminders(system.region, 4)
    with_reminders(review, 3)
    allow_import(system)

    proof_offset = tmp_path / "console-proof-offset"
    proof_offset.write_text("0", encoding="ascii")

    clock = SimpleNamespace(
        time=lambda: time.time() + int(proof_offset.read_text(encoding="ascii"))
    )
    monkeypatch.setattr(security, "time", clock)
    monkeypatch.setattr(login, "time", clock)
    monkeypatch.setattr(plant_review, "adapter_for", lambda _binding: FakeAdapter())

    history = json.dumps(
        {
            "estimated_actuals": [
                {
                    "period_end": "2026-11-07T23:00:00+02:00",
                    "period": "PT30M",
                    "pv_power_rooftop": 0.5,
                }
            ],
        }
    )
    NotificationSettings.objects.update_or_create(pk=1, defaults={"max_recipients": 5})
    origin = f"http://localhost:{web_gateway.server_port}"
    # Every browser context shares the gateway's loopback address and its passkey login budget.
    with live_settings(origin), override_settings(MFA_RATE_LIMITS={"webauthn_login": "30/m/ip"}):
        run_spec(
            "operator-passkeys.spec.ts",
            web_gateway,
            origin=origin,
            BROWSER_OPERATOR_EMAIL=operator.email,
            BROWSER_OPERATOR_PASSWORD=PASSWORD,
            BROWSER_OPERATOR_CODES=",".join(codes[:2]),
            BROWSER_OPERATOR_TENANT=str(tenant.pk),
            BROWSER_BRIDGE_EMAIL=bridge.email,
            BROWSER_BRIDGE_CODES=",".join(bridge_recovery_codes[:5]),
            BROWSER_CONSOLE_CREDENTIAL=credential,
            BROWSER_CONSOLE_LAST_KEY=str(key_id),
            BROWSER_CONSOLE_PROOF_CLOCK=str(proof_offset),
            BROWSER_CONSOLE_PROOF_SECONDS=str(settings.ACCOUNT_REAUTHENTICATION_TIMEOUT),
            BROWSER_CONSOLE_FORM_TENANT=str(system.tenant.pk),
            BROWSER_CONSOLE_REVIEW_PLANT=str(review.pk),
            BROWSER_CONSOLE_REFERENCE_PLANT=str(system.region.pk),
            BROWSER_CONSOLE_HISTORY=history,
        )
    assert list(Authenticator.objects.filter(user=operator).values_list("type", flat=True)) == [
        "webauthn"
    ]
    assert (
        SupportVisit.objects.get(user=operator, tenant_id=tenant.pk).reason == "Check the forecast"
    )
    assert NotificationSettings.objects.get(pk=1).max_recipients == 2
    imported = HistoricalReferenceImport.objects.get(binding=system.binding)
    assert imported.source_name == "console-history.json"
    assert imported.content_sha256 == sha256(history.encode()).hexdigest()
    retrospective = RetrospectiveRequest.objects.get(plant=plant)
    assert (retrospective.first_day, retrospective.last_day) == (DAY, DAY + timedelta(days=1))
