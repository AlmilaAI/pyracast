import json
import os
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from allauth.mfa.totp.internal.auth import generate_totp_secret
from django.contrib.auth.models import User
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.adapters import AccountAdapter
from pyracast.accounts.authorization import Member
from pyracast.accounts.mfa import MFAAdapter
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.calculation import calculate
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob, ForecastSnapshot
from pyracast.forecasts.validation import validate_binding
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.inputs import WeatherSite, prepare, undated_plant_facts
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import Row, Values
from pyracast.plants.forecast_archive import forecast_cutoff
from pyracast.plants.forecasting import forecast_payload, power_intervals
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
)
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.transfer import transfer_model
from pyracast.providers import FixtureProvider
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import request_location_change, submit_region
from tests.support.approvals import approve_region
from tests.support.domain import FakeAdapter, System, make_system, plant_today, seed_binding
from tests.support.gateway import Gateway
from tests.support.jobs import collect
from tests.support.method_issues import enrol_capacity
from tests.support.notifications import freeze, store
from tests.support.plant_operations import publish_snapshot, snapshot_for
from tests.support.sites import submit_site

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "browser-test-" + "x" * 40
# The integration config's globalTimeout stays below this, so Playwright reports a hung spec first.
SPEC_TIMEOUT_SECONDS = 300


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@contextmanager
def live_settings(origin: str) -> Iterator[None]:
    with override_settings(
        CSRF_TRUSTED_ORIGINS=[origin],
        SESSION_COOKIE_SECURE=False,
        CSRF_COOKIE_SECURE=False,
        SESSION_COOKIE_NAME="sessionid",
        CSRF_COOKIE_NAME="csrftoken",
        PYRACAST_PUBLIC_ORIGIN=origin,
        SOCIALACCOUNT_PROVIDERS={
            provider: {
                "APP": {"client_id": f"browser-{provider}", "secret": "browser-secret"},
                "SCOPE": ["openid", "email"] if provider == "google" else ["User.Read"],
                "OAUTH_PKCE_ENABLED": True,
                "VERIFIED_EMAIL": False,
            }
            for provider in ("google", "microsoft")
        },
        MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
        SECURE_SSL_REDIRECT=False,
    ):
        yield


def capture_codes(mailbox: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    mailbox.write_text("[]", encoding="utf-8")
    messages: list[dict[str, str]] = []
    send_mail = AccountAdapter.send_mail

    def capture(
        adapter: AccountAdapter, template_prefix: str, email: str, context: dict[str, Any]
    ) -> None:
        send_mail(adapter, template_prefix, email, context)
        code = context.get("code")
        if isinstance(code, str):

            def record() -> None:
                messages.append({"email": email, "template": template_prefix, "code": code})
                mailbox.write_text(json.dumps(messages), encoding="utf-8")

            transaction.on_commit(record)

    monkeypatch.setattr(AccountAdapter, "send_mail", capture)
    return mailbox


def run_spec(spec: str, gateway: Gateway, *, origin: str | None = None, **environment: str) -> None:
    npm = shutil.which("npm")
    assert npm is not None, "Node.js and npm run the browser scenarios"
    port = free_port()
    gateway.frontend = f"http://127.0.0.1:{port}"
    results = ROOT / "web" / "integration-results"
    results.mkdir(parents=True, exist_ok=True)
    output_dir = tempfile.mkdtemp(prefix=f"{Path(spec).stem}-", dir=results)
    subprocess.run(  # noqa: S603 -- npm is resolved locally and arguments are fixed.
        [npm, "run", "test:integration", "--prefix", "web", "--", f"integration/{spec}"],
        cwd=ROOT,
        env=os.environ
        | environment
        | {
            "BROWSER_ORIGIN": origin or gateway.origin,
            "BROWSER_WEB_PORT": str(port),
            "BROWSER_OUTPUT_DIR": output_dir,
        },
        check=True,
        timeout=SPEC_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True)
class Accounts:
    system: System
    password: str
    admin_codes: str
    console: User
    console_codes: str


def with_second_factor(user: User) -> str:
    """Two recovery codes, comma-separated, of an account that also has an authenticator: a
    code minted from the clock can reach the server in the next step and be refused."""
    Authenticator.objects.create(
        user=user, type="totp", data={"secret": MFAAdapter().encrypt(generate_totp_secret())}
    )
    return ",".join(RecoveryCodes.activate(user).generate_codes()[:2])


def seed_accounts() -> Accounts:
    system = make_system()
    system.member.set_password(PASSWORD)
    system.member.email = "member@example.com"
    system.member.save(update_fields=["password", "email"])
    system.admin.email = "browser-admin@example.com"
    system.admin.set_password(PASSWORD)
    system.admin.save(update_fields=["email", "password"])
    console = User.objects.create_superuser(
        username="console-admin", email="console-admin@example.com", password=PASSWORD
    )
    for user in (system.member, system.admin, console):
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    return Accounts(
        system, PASSWORD, with_second_factor(system.admin), console, with_second_factor(console)
    )


@dataclass(frozen=True)
class ForecastDays:
    now: datetime
    target: date
    today: date
    history: date


def seed_forecast_days(system: System) -> ForecastDays:
    now = timezone.now()
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), now)
    job = approve_region(
        system.admin, system.region.pk, system.binding.pk, now, verified_market_code=False
    ).job
    assert job is not None
    assert collect(job.pk, FixtureProvider(), calculate, timezone.now())
    today = job.target_date - timedelta(days=1)
    publish_snapshot(snapshot_for(system, today))
    history = job.target_date - timedelta(days=2)
    history_job = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        target_date=history,
        scheduled_for=now,
        available_at=now,
    )
    assert collect(history_job.pk, FixtureProvider(), calculate, timezone.now())
    return ForecastDays(now, job.target_date, today, history)


def seeded_hourly_rows(binding: SiteBinding, day: date) -> int:
    snapshot = ForecastSnapshot.objects.get(
        binding=binding, job__target_date=day, source_kind="forecast"
    )
    day_start, _ = local_day_bounds(day, binding.timezone)
    positive_hours = sorted(
        {
            int((datetime.fromisoformat(row["start"]) - day_start).total_seconds()) // 3600
            for row in snapshot.normalized_intervals
            if (row.get("power_kw") or 0) > 0
        }
    )
    if positive_hours:
        return positive_hours[-1] - positive_hours[0] + 1
    return len(
        {
            int((datetime.fromisoformat(row["start"]) - day_start).total_seconds()) // 3600
            for row in snapshot.normalized_intervals
            if row.get("power_kw") is not None
        }
    )


def issue_forecast_days(plant: Plant, days: ForecastDays, actor: User) -> None:
    configuration = plant.current_configuration
    assert configuration is not None
    now = timezone.now()
    _, today_end = local_day_bounds(days.today, configuration.timezone)
    slot = min(now, today_end - timedelta(seconds=1))
    series = ForecastSeries.OPEN_BLEND_V2
    rows = (Row(1, days.history, 100, 130),)
    capacity = enrol_capacity(plant, actor, now, rows)
    facts = PlantMethodFacts.objects.create(
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        plant=plant,
        revision=1,
        altitude_m=100,
        history_from=days.history,
        recorded_at=now,
        actor=actor,
        reason="Use the declared plant capacity",
    )
    site = WeatherSite(
        undated_plant_facts(
            float(plant.region.latitude),
            float(plant.region.longitude),
            configuration.timezone,
            facts,
        ),
        facts,
        capacity,
        slot=slot,
        mode=Mode.PAID,
        measurement_basis=configuration.measurement_basis,
    )
    prepared = prepare(site, now, {}, target_days=(days.today, days.target))
    model = transfer_model(configuration, None, rows)
    for day in (days.today, days.target):
        snapshot = ForecastSnapshot.objects.get(
            binding=configuration.binding, job__target_date=day, source_kind="forecast"
        )
        payloads = {
            str(resolution): forecast_payload(
                configuration, snapshot, None, day, resolution, model_version=model, rows=rows
            )
            for resolution in (60,)
        }
        steps = power_intervals(snapshot, configuration, model_version=model, rows=rows)
        MethodIssue.objects.create(
            plant=plant,
            capacity=capacity,
            facts=facts,
            configuration=configuration,
            version=series,
            slot_at=slot,
            reference_at=slot,
            issued_at=now,
            target_date=day,
            cutoff_at=forecast_cutoff(day, configuration),
            mode="paid",
            status=MethodIssueStatus.ISSUED,
            payloads=payloads,
            outage_scenarios={"60": None},
            steps=[
                {
                    "start": row.start.isoformat(),
                    "end": row.end.isoformat(),
                    "power_mw": row.power_mw,
                }
                for row in steps
            ],
            inputs={
                **prepared.manifest,
                "target_runs": prepared.target_runs[day.isoformat()],
            },
        )


@dataclass(frozen=True)
class OtherWorkspace:
    tenant: Tenant
    owner: User
    removable: User
    region: Region


def seed_other_workspace() -> OtherWorkspace:
    owner = User.objects.create_user(username="other")
    tenant = Tenant.objects.create(name="Other")
    Membership.objects.create(user=owner, tenant=tenant, role=WorkspaceRole.ADMIN)
    removable = User.objects.create_user(username="removable", email="removable@example.test")
    Membership.objects.create(user=removable, tenant=tenant)
    region = submit_region(
        Member(owner),
        tenant.pk,
        name="Private",
        latitude=40,
        longitude=29,
    )
    return OtherWorkspace(tenant, owner, removable, region)


@dataclass(frozen=True)
class Review:
    region: Region
    location_change: RegionLocationChangeRequest


def seed_review(accounts: Accounts, other: OtherWorkspace) -> Review:
    system = accounts.system
    now = timezone.now()
    region = submit_site(
        Member(other.owner),
        other.tenant.pk,
        PlantParameters(
            production_start=plant_today(),
            name="Review solar plant",
        ),
        Values(12, 12, mounting_type="fixed", inverter_capacity_mw=10),
        latitude=39.5,
        longitude=28.5,
    )
    binding = seed_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="review-plant",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), now)
    location_change = request_location_change(
        Member(other.owner),
        region.pk,
        other.tenant.pk,
        expected_revision=region.revision,
        latitude=39.6,
        longitude=28.6,
        reason="Confirm the revised survey coordinates.",
    )
    reminder = ReminderSchedule.objects.create(
        configured_by=other.owner,
        region=region,
        times=["10:00"],
        effective_from=now,
    )
    store(reminder, ["operations-recipient@example.test"])
    uncertain = NotificationDelivery.objects.create(
        schedule=reminder,
        region_revision=binding.region_revision,
        status="uncertain",
        scheduled_for=now - timedelta(minutes=5),
        preparation_deadline=now + timedelta(minutes=10),
        available_at=now,
        attempts=1,
        last_error="mail_outcome_uncertain",
    )
    freeze(uncertain, ["operations-recipient@example.test"])
    return Review(region, location_change)
