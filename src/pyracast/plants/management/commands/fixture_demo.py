from typing import Any

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Platform, is_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.method_forecasts.weather_feeds import open_feeds_for_approval
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values, local_day
from pyracast.plants.models import (
    LicenceKind,
    MountingType,
    Plant,
    PlantRegimeEvidence,
    RegimeEvidenceKind,
    SellerKind,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime, check_initial_regime, record_regime_evidence
from pyracast.regions.models import Region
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


def _plant(actor: User, region: Region, *, regime: InitialRegime | None = None) -> Plant:
    existing = Plant.objects.filter(region=region).first()
    return existing or create_plant(
        Platform(actor),
        region.tenant_id,
        region.pk,
        PlantParameters(
            name="Synthetic plant",
            production_start=local_day(timezone.now(), region.timezone),
        ),
        Values(1, 1, mounting_type=MountingType.TRACKING),
        regime=regime,
    )


def _workspace(actor: User) -> Tenant:
    name = f"Fixture demonstration (user {actor.pk})"
    for tenant in Tenant.objects.select_for_update().filter(name=name).order_by("pk"):
        if not tenant.membership_set.exists():
            return tenant
    return Tenant.objects.create(name=name)


def run_demo(actor: User, *, regime: InitialRegime | None = None) -> str:
    with transaction.atomic():
        User.objects.select_for_update().get(pk=actor.pk)
        tenant = _workspace(actor)
        region = _region(actor, tenant)
        plant = _plant(actor, region, regime=regime)
        if regime is not None and not PlantRegimeEvidence.objects.filter(plant=plant).exists():
            record_regime_evidence(
                actor,
                plant.pk,
                kind=RegimeEvidenceKind.OTHER,
                reference="fixture-development-only",
            )
    approve_region(
        actor,
        region.pk,
        timezone.now(),
        on_approved=open_feeds_for_approval,
        verified_market_code=False,
    )
    return f"/admin/workspaces/{tenant.pk}/"


class Command(BaseCommand):
    help = "Create or resume an approved synthetic plant in a local development database."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--licence-kind", choices=LicenceKind.values, default=None)
        parser.add_argument("--seller", choices=SellerKind.values, default=None)

    def handle(self, *args: Any, **options: Any) -> str:
        if not settings.DEBUG:
            raise CommandError("Fixture demonstration requires PYRACAST_DEBUG=1.")
        licence_kind: str | None = options["licence_kind"]
        seller: str | None = options["seller"]
        if (licence_kind is None) != (seller is None):
            raise CommandError(
                "Fixture demonstration stopped: pass both --licence-kind and --seller together."
            )
        regime: InitialRegime | None = None
        if licence_kind is not None and seller is not None:
            regime = InitialRegime(licence_kind=licence_kind, seller=seller)
            try:
                check_initial_regime(regime)
            except ValidationError as error:
                raise CommandError(f"Fixture demonstration stopped: {error}") from error
        actor = User.objects.filter(username=options["username"]).first()
        if actor is None or not is_platform_admin(actor):
            raise CommandError("Create an active staff superuser first.")
        try:
            return run_demo(actor, regime=regime)
        except (ValidationError, PermissionDenied) as error:
            raise CommandError(f"Fixture demonstration stopped: {error}") from error
