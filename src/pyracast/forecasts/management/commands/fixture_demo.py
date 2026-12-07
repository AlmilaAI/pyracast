from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Platform, is_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.calculation import calculate
from pyracast.connections.models import SiteBinding
from pyracast.connections.operations import create_account
from pyracast.forecasts.jobs.collect import collect
from pyracast.forecasts.quota import QuotaExceededError
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values, local_day
from pyracast.plants.models import MountingType, Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.publication import PUBLICATION
from pyracast.providers import FixtureProvider
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region
from pyracast.regions.operations import submit_region

REGION = "Synthetic Ankara"


def _region(actor: User, tenant: Tenant) -> Region:
    existing = Region.objects.active().filter(tenant=tenant, name=REGION).first()
    return existing or submit_region(
        Platform(actor),
        tenant.pk,
        name=REGION,
        latitude=39.9,
        longitude=32.8,
    )


def _plant(actor: User, region: Region) -> Plant:
    existing = Plant.objects.filter(region=region).first()
    return existing or create_plant(
        Platform(actor),
        region.tenant_id,
        region.pk,
        PlantParameters(
            name="Synthetic plant",
            production_start=local_day(timezone.now(), region.timezone),
            mounting_type=MountingType.TRACKING,
        ),
        Values(1, 1),
    )


def _binding(actor: User, region: Region) -> SiteBinding:
    with transaction.atomic():
        region = Region.objects.active().select_for_update().get(pk=region.pk)
        binding = SiteBinding.objects.filter(region=region, region_revision=region.revision).first()
        if binding is None:
            if region.approved_revision == region.revision:
                raise CommandError("The demo plant is already approved without a provider site.")
            account = create_account(actor, provider="fixture", external_account_id="fixture-demo")
            binding = SiteBinding.objects.create(
                region=region,
                region_revision=region.revision,
                latitude=region.latitude,
                longitude=region.longitude,
                timezone=region.timezone,
                provider_account=account,
                site_id="synthetic",
                capacity_kw=1000,
                dc_capacity_kw=1000,
                capacity_semantics_verified=True,
                settings_verification_reference="fixture-development-only",
            )
            record_audit(
                AuditAction.BINDING_CONFIGURED,
                actor=actor,
                region=region,
                revision=region.revision,
                details={"binding_id": binding.pk},
            )
    if binding.validated_at is None:
        binding = validate_binding(actor, binding.pk, FixtureProvider(), timezone.now())
    return binding


def _workspace(actor: User) -> Tenant:
    name = f"Fixture demonstration (user {actor.pk})"
    for tenant in Tenant.objects.select_for_update().filter(name=name).order_by("pk"):
        if not tenant.membership_set.exists():
            return tenant
    return Tenant.objects.create(name=name)


def run_demo(actor: User) -> str:
    with transaction.atomic():
        User.objects.select_for_update().get(pk=actor.pk)
        tenant = _workspace(actor)
        region = _region(actor, tenant)
        _plant(actor, region)
    binding = _binding(actor, region)
    # A plant issuance needs a configuration older than the snapshot, so each step reads the clock.
    job = approve_region(actor, region.pk, binding.pk, timezone.now()).job
    if job is None:
        raise CommandError("The demo plant has no provider forecast job.")
    if job.status != "succeeded" and not collect(
        job.pk, FixtureProvider(), calculate, timezone.now(), hooks=PUBLICATION
    ):
        job.refresh_from_db()
        if job.status != "succeeded":
            raise CommandError(f"The demo collection ended as {job.status}; run the command again.")
    return f"/admin/workspaces/{tenant.pk}/"


class Command(BaseCommand):
    help = "Create or resume a synthetic plant forecast in a local development database."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)

    def handle(self, *args: Any, **options: Any) -> str:
        if not settings.DEBUG:
            raise CommandError("Fixture demonstration requires PYRACAST_DEBUG=1.")
        actor = User.objects.filter(username=options["username"]).first()
        if actor is None or not is_platform_admin(actor):
            raise CommandError("Create an active staff superuser first.")
        try:
            return run_demo(actor)
        except (ValidationError, PermissionDenied, QuotaExceededError) as error:
            raise CommandError(f"Fixture demonstration stopped: {error}") from error
