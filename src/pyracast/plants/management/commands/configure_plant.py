from dataclasses import fields
from datetime import date
from typing import Any

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from pyracast.accounts.authorization import Member
from pyracast.metering.plant_codes import (
    NoProposal,
    PlantCodeState,
    StalePlantCodeError,
    propose_code,
    workspace_code_state,
)
from pyracast.method_forecasts.capacity_save import revise_plant_declaration
from pyracast.plants.capacity import CAPACITY_FIELDS, Values
from pyracast.plants.models import LicenceKind, MountingType, SellerKind
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.regime import InitialRegime, check_initial_regime
from pyracast.regions.models import Region


class Command(BaseCommand):
    help = (
        "Create a tenant plant, or revise one with --plant-id. A revision replaces technical "
        "values: an omitted option takes its default, except --eic which leaves the plant's "
        "market code untouched when omitted. With --eic, proposes the code in the same "
        "transaction. Without --expected-revision it overwrites the plant whatever changed "
        "meanwhile; with it, a plant at another parameters revision refuses the change."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--region-id", required=True, type=int)
        parser.add_argument("--name", required=True)
        parser.add_argument("--dc-capacity-mw", type=float)
        parser.add_argument("--capacities-from", type=date.fromisoformat)
        parser.add_argument("--inverter-capacity-mw", type=float)
        parser.add_argument("--export-limit-mw", type=float)
        parser.add_argument("--mounting-type", choices=MountingType.values, required=True)
        parser.add_argument("--production-start", type=date.fromisoformat, required=True)
        parser.add_argument("--eic", default="")
        parser.add_argument("--replace-proposal", type=int)
        parser.add_argument("--code-version", default=None)
        parser.add_argument(
            "--measurement-basis", choices=("net_export", "ac_generation"), default="net_export"
        )
        parser.add_argument("--plant-id", type=int)
        parser.add_argument("--licence-kind", choices=LicenceKind.values, default=None)
        parser.add_argument("--seller", choices=SellerKind.values, default=None)
        parser.add_argument(
            "--expected-revision",
            type=int,
            help="With --plant-id: the parameters revision the change was made from, 1 or more.",
        )

    def handle(self, *args: Any, **options: Any) -> None:  # noqa: C901
        expected = options["expected_revision"]
        replace_proposal: int | None = options["replace_proposal"]
        code_version: str | None = options["code_version"]
        eic: str = options["eic"]
        if code_version is not None and replace_proposal is None:
            raise CommandError(
                "Plant configuration failed: --code-version requires --replace-proposal."
            )
        if replace_proposal is not None and (code_version is None or not code_version.strip()):
            raise CommandError(
                "Plant configuration failed: --replace-proposal requires --code-version."
            )
        if replace_proposal is not None and not eic.strip():
            raise CommandError("Plant configuration failed: --replace-proposal requires --eic.")
        if expected is not None and options["plant_id"] is None:
            raise CommandError(
                "Plant configuration failed: --expected-revision requires --plant-id."
            )
        if expected is not None and expected < 1:
            raise CommandError(
                "Plant configuration failed: --expected-revision must be at least 1."
            )
        creating = options["plant_id"] is None
        licence_kind: str | None = options["licence_kind"]
        seller: str | None = options["seller"]
        if not creating and (licence_kind is not None or seller is not None):
            raise CommandError(
                "Plant configuration failed: --licence-kind and --seller apply only when creating."
            )
        if (licence_kind is None) != (seller is None):
            raise CommandError(
                "Plant configuration failed: pass both --licence-kind and --seller together."
            )
        initial_regime: InitialRegime | None = None
        if licence_kind is not None and seller is not None:
            initial_regime = InitialRegime(licence_kind=licence_kind, seller=seller)
            try:
                check_initial_regime(initial_regime)
            except ValidationError as exc:
                raise CommandError(
                    f"Plant configuration failed: {'; '.join(exc.messages)}"
                ) from exc
        if creating and any(options[name] is None for name in CAPACITY_FIELDS[:2]):
            raise CommandError(
                "Plant configuration failed: supply panel capacity and grid export limit."
            )
        if not creating and any(options[name] is not None for name in CAPACITY_FIELDS):
            raise CommandError(
                "Plant configuration failed: capacity changes are made in "
                "the plant's capacity list."
            )
        code_state: PlantCodeState | None = None
        try:
            actor = User.objects.get(username=options["username"])
            region = Region.objects.get(pk=options["region_id"])
            parameters = PlantParameters(
                **{field.name: options[field.name] for field in fields(PlantParameters)}
            )
            access = Member(actor)
            with transaction.atomic():
                if creating:
                    plant = create_plant(
                        access,
                        region.tenant_id,
                        region.pk,
                        parameters,
                        Values(
                            options["export_limit_mw"],
                            options["dc_capacity_mw"],
                            options["capacities_from"],
                            mounting_type=options["mounting_type"],
                            inverter_capacity_mw=options["inverter_capacity_mw"],
                        ),
                        regime=initial_regime,
                    )
                    revisions = str(plant.parameters_revision)
                else:
                    outcome = revise_plant_declaration(
                        access,
                        region.tenant_id,
                        region.pk,
                        options["plant_id"],
                        parameters,
                        expected_revision=expected,
                        mounting_type=options["mounting_type"],
                        inverter_capacity_mw=options["inverter_capacity_mw"],
                    )
                    plant = outcome.plant
                    revisions = (
                        f"{outcome.before} to {plant.parameters_revision}"
                        if outcome.changed
                        else f"{plant.parameters_revision} unchanged"
                    )
                if eic.strip():
                    current = workspace_code_state(plant)
                    if not isinstance(current.proposal, NoProposal):
                        if replace_proposal is None or code_version is None:
                            raise CommandError(
                                "Plant configuration failed: proposal "
                                f"{current.proposal.id} ({current.proposal.code}, "
                                f"{current.proposal.state}, version {current.version}) "
                                "is already open. Pass --replace-proposal and --code-version."
                            )
                        if (
                            replace_proposal != current.proposal.id
                            or code_version != current.version
                        ):
                            raise StalePlantCodeError(current)
                        expected_code_version = code_version
                    else:
                        if replace_proposal is not None:
                            raise StalePlantCodeError(current)
                        expected_code_version = current.version
                    code_state = propose_code(
                        access,
                        region.tenant_id,
                        region.pk,
                        plant.pk,
                        eic,
                        expected_code_version,
                        from_creation=creating,
                    )
        except StalePlantCodeError as exc:
            current = exc.current
            if isinstance(current.proposal, NoProposal):
                detail = f"version {current.version}"
            else:
                detail = (
                    f"proposal {current.proposal.id} ({current.proposal.state}), "
                    f"version {current.version}"
                )
            raise CommandError(
                f"Plant configuration failed: {exc.message} Current {detail}."
            ) from exc
        except ValidationError as exc:
            raise CommandError(f"Plant configuration failed: {'; '.join(exc.messages)}") from exc
        except (ObjectDoesNotExist, PermissionDenied) as exc:
            raise CommandError(
                "Plant configuration failed: unknown or inaccessible record."
            ) from exc
        summary = (
            f"Plant {plant.pk}, configuration {plant.current_configuration_id}, "
            f"parameters revision {revisions}."
        )
        if code_state is not None:
            if not isinstance(code_state.proposal, NoProposal):
                summary += (
                    f" Proposal {code_state.proposal.id} ({code_state.proposal.state}), "
                    f"version {code_state.version}."
                )
            else:
                summary += f" Code version {code_state.version}."
        self.stdout.write(summary)
