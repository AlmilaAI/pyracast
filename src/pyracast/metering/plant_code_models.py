from typing import Literal, Self, TypedDict

from django.apps import apps
from django.conf import settings
from django.db import models
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.db import choices_check
from pyracast.eic import EIC_PATTERN
from pyracast.plants.events import DisconnectCause


class DirectoryCandidate(TypedDict):
    directory: Literal["realtime", "settlement"]
    id: int
    name: str


class LookupOutcome(models.TextChoices):
    PENDING = "pending", "Pending"
    MATCHED = "matched", "Matched"
    NOT_FOUND = "not_found", "Not found"
    AMBIGUOUS = "ambiguous", "Ambiguous"


class ProposalResolution(models.TextChoices):
    CONNECTED = "connected", "Connected"
    WITHDRAWN = "withdrawn", "Withdrawn"
    REPLACED = "replaced", "Replaced"
    SUPERSEDED = "superseded", "Superseded"


class VerificationAction(models.TextChoices):
    CONNECT = "connect", "Connect"
    RECONNECT = "reconnect", "Reconnect"
    RESOLVE_CONTRADICTION = "resolve_contradiction", "Resolve contradiction"


class ProposalOrigin(models.TextChoices):
    WORKSPACE = ActingRole.WORKSPACE.value, "Workspace"
    SUPPORT_VISIT = ActingRole.SUPPORT_VISIT.value, "Support visit"
    PLATFORM = ActingRole.PLATFORM.value, "Platform"
    SYSTEM = ActingRole.SYSTEM.value, "System"


class PlantCodeProposalQuerySet[M: PlantCodeProposal = PlantCodeProposal, Row = M](
    models.QuerySet[M, Row]
):
    def open(self) -> Self:
        return self.filter(retired_at__isnull=True)

    def needs_review(self) -> Self:
        connection_model = apps.get_model("metering", "EpiasConnection")
        own_live = connection_model.objects.filter(
            Q(enabled=True) | Q(reconnect_required=True),
            plant_id=OuterRef("plant_id"),
            eic=OuterRef("eic"),
        )
        rt_differs = Exists(own_live.exclude(provider_plant_id=OuterRef("provider_plant_id")))
        st_differs = Exists(
            own_live.filter(settlement_plant_id__isnull=False).exclude(
                settlement_plant_id=OuterRef("settlement_plant_id")
            )
        )
        stopped = Exists(
            connection_model.objects.filter(
                plant_id=OuterRef("plant_id"),
                eic=OuterRef("eic"),
                enabled=False,
                disconnect_cause=DisconnectCause.OPERATOR,
            )
        )
        offer_matches = Q(
            offer_realtime_id=F("provider_plant_id"),
            offer_registered_name=F("epias_name"),
        ) & (
            Q(offer_settlement_id=F("settlement_plant_id"))
            | Q(offer_settlement_id=None, settlement_plant_id=None)
        )
        acceptance_matches = Q(
            accepted_eic=F("eic"),
            accepted_realtime_id=F("provider_plant_id"),
            accepted_registered_name=F("epias_name"),
        ) & (Q(accepted_settlement_id=None) | Q(accepted_settlement_id=F("settlement_plant_id")))
        matched_review = Q(outcome=LookupOutcome.MATCHED) & (
            Q(epias_name__regex=r"^\s*$")
            | ~offer_matches
            | (Q(accepted_at__isnull=False) & ~acceptance_matches)
            | Q(operator_verified=True)
            | Q(_rt_differs=True)
            | (Q(settlement_plant_id__isnull=False) & Q(_st_differs=True))
            | Q(_stopped=True)
        )
        return (
            self.filter(verification__isnull=True)
            .alias(
                _rt_differs=rt_differs,
                _st_differs=st_differs,
                _stopped=stopped,
            )
            .filter(
                Q(
                    outcome__in=(
                        LookupOutcome.NOT_FOUND,
                        LookupOutcome.AMBIGUOUS,
                    )
                )
                | Q(manual_only=True)
                | ~Q(manual_error="")
                | matched_review
            )
        )


OFFER_FIELDS = ("offer_realtime_id", "offer_settlement_id", "offer_registered_name")
ACCEPTANCE_FIELDS = (
    "accepted_by",
    "accepted_at",
    "accepted_origin",
    "accepted_version",
    "accepted_receipt_digest",
    "accepted_eic",
    "accepted_realtime_id",
    "accepted_settlement_id",
    "accepted_registered_name",
)


def _identity_fields(prefix: str) -> Q:
    return Q(
        **{
            f"{prefix}_realtime_id__isnull": False,
            f"{prefix}_realtime_id__gte": 1,
            f"{prefix}_registered_name__regex": r"\S",
        }
    ) & (Q(**{f"{prefix}_settlement_id__isnull": True}) | Q(**{f"{prefix}_settlement_id__gte": 1}))


class PlantCodeProposal(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    eic = models.CharField(max_length=16)
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    proposed_at = models.DateTimeField(null=True)
    origin = models.CharField(max_length=20, choices=ProposalOrigin, blank=True)
    agreed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    agreed_at = models.DateTimeField(null=True)
    agreed_origin = models.CharField(
        max_length=20, choices=ProposalOrigin, blank=True, default="", db_default=""
    )
    agreed_registered_name = models.CharField(max_length=300, blank=True, default="", db_default="")
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    accepted_at = models.DateTimeField(null=True)
    accepted_origin = models.CharField(max_length=20, choices=ProposalOrigin, blank=True)
    accepted_version = models.CharField(max_length=64, blank=True)
    accepted_receipt_digest = models.BinaryField(max_length=32, null=True)
    offer_realtime_id = models.PositiveBigIntegerField(null=True)
    offer_settlement_id = models.PositiveBigIntegerField(null=True)
    offer_registered_name = models.CharField(max_length=300, blank=True, default="")
    accepted_eic = models.CharField(max_length=16, blank=True, default="")
    accepted_realtime_id = models.PositiveBigIntegerField(null=True)
    accepted_settlement_id = models.PositiveBigIntegerField(null=True)
    accepted_registered_name = models.CharField(max_length=300, blank=True, default="")
    restored_from = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="+")
    operator_verified = models.BooleanField(default=False)
    resolution = models.CharField(max_length=16, choices=ProposalResolution, blank=True)
    connected_revision = models.PositiveIntegerField(null=True)
    outcome = models.CharField(max_length=12, choices=LookupOutcome, default=LookupOutcome.PENDING)
    provider_plant_id = models.PositiveBigIntegerField(null=True)
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    epias_name = models.CharField(max_length=300, blank=True)
    candidates = models.JSONField(default=list)
    available_at = models.DateTimeField()
    realtime_edition = models.ForeignKey(
        "metering.DirectoryEdition", null=True, on_delete=models.PROTECT, related_name="+"
    )
    settlement_edition = models.ForeignKey(
        "metering.DirectoryEdition", null=True, on_delete=models.PROTECT, related_name="+"
    )
    requested_at = models.DateTimeField(default=timezone.now)
    looked_up_at = models.DateTimeField(null=True)
    retired_at = models.DateTimeField(null=True)
    manual_only = models.BooleanField(default=False)
    manual_error = models.CharField(max_length=60, blank=True)
    manual_candidates = models.JSONField(default=list)

    objects = PlantCodeProposalQuerySet.as_manager()

    def freeze_offer(self) -> None:
        self.offer_realtime_id = self.provider_plant_id
        self.offer_settlement_id = self.settlement_plant_id
        self.offer_registered_name = self.epias_name

    def clear_acceptance(self) -> None:
        if self.accepted_at is None:
            return
        self.accepted_by = None
        self.accepted_at = None
        self.accepted_origin = ""
        self.accepted_version = ""
        self.accepted_receipt_digest = None
        self.accepted_eic = ""
        self.accepted_realtime_id = None
        self.accepted_settlement_id = None
        self.accepted_registered_name = ""
        self.restored_from = None
        self.save(update_fields=(*ACCEPTANCE_FIELDS, "restored_from"))

    @classmethod
    def cancel_plant_work(cls, plant_id: int) -> None:
        EicVerification.objects.filter(lookup__plant_id=plant_id).delete()
        cls.objects.filter(plant_id=plant_id, retired_at__isnull=True).update(
            manual_error="",
            manual_candidates=[],
        )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant",),
                condition=Q(retired_at__isnull=True),
                name="plantcodeproposal_open_plant_uniq",
            ),
            choices_check("outcome", LookupOutcome),
            choices_check("origin", ProposalOrigin, blank=True),
            choices_check("agreed_origin", ProposalOrigin, blank=True),
            choices_check("accepted_origin", ProposalOrigin, blank=True),
            choices_check("resolution", ProposalResolution, blank=True),
            models.CheckConstraint(
                condition=Q(eic__regex=f"^{EIC_PATTERN}$"),
                name="plantcodeproposal_eic_chk",
            ),
            models.CheckConstraint(
                condition=~Q(outcome=LookupOutcome.MATCHED)
                | Q(provider_plant_id__isnull=False, provider_plant_id__gte=1),
                name="plantcodeproposal_matched_plant_chk",
            ),
            models.CheckConstraint(
                condition=Q(retired_at__isnull=True, resolution="")
                | (Q(retired_at__isnull=False) & ~Q(resolution="")),
                name="plantcodeproposal_retired_resolution_chk",
            ),
            models.CheckConstraint(
                condition=Q(proposed_by__isnull=True, proposed_at__isnull=True, origin="")
                | (Q(proposed_by__isnull=False, proposed_at__isnull=False) & ~Q(origin="")),
                name="plantcodeproposal_proposed_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    agreed_by__isnull=True,
                    agreed_at__isnull=True,
                    agreed_origin="",
                    agreed_registered_name="",
                )
                | Q(
                    agreed_by__isnull=False,
                    agreed_at__isnull=False,
                    agreed_origin__in=(ProposalOrigin.WORKSPACE, ProposalOrigin.SUPPORT_VISIT),
                    agreed_registered_name__regex=r"\S",
                ),
                name="plantcodeproposal_agreed_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    offer_realtime_id__isnull=True,
                    offer_settlement_id__isnull=True,
                    offer_registered_name="",
                )
                | _identity_fields("offer"),
                name="plantcodeproposal_offer_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    accepted_eic="",
                    accepted_realtime_id__isnull=True,
                    accepted_settlement_id__isnull=True,
                    accepted_registered_name="",
                )
                | (Q(accepted_eic=F("eic")) & _identity_fields("accepted")),
                name="plantcodeproposal_accepted_proof_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    accepted_by__isnull=True,
                    accepted_at__isnull=True,
                    accepted_origin="",
                    accepted_version="",
                    accepted_realtime_id__isnull=True,
                )
                | (
                    Q(accepted_by__isnull=False, accepted_at__isnull=False)
                    & ~Q(accepted_origin="")
                    & (
                        Q(accepted_version__regex=r"^[0-9a-f]{64}$")
                        | Q(accepted_version="", restored_from__isnull=False)
                    )
                    # Retired decisions predate the separate identity fields.
                    & (
                        Q(retired_at__isnull=False)
                        | Q(accepted_realtime_id__isnull=False, offer_realtime_id__isnull=False)
                    )
                ),
                name="plantcodeproposal_accepted_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    resolution=ProposalResolution.CONNECTED,
                    connected_revision__isnull=False,
                    connected_revision__gte=1,
                )
                | (
                    ~Q(resolution=ProposalResolution.CONNECTED) & Q(connected_revision__isnull=True)
                ),
                name="plantcodeproposal_connected_revision_chk",
            ),
            models.CheckConstraint(
                condition=Q(operator_verified=False)
                | Q(provider_plant_id__isnull=False, manual_error=""),
                name="plantcodeproposal_operator_verified_chk",
            ),
        )
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=Q(
                    outcome=LookupOutcome.PENDING, retired_at__isnull=True, manual_only=False
                ),
                name="plantcodeproposal_due_idx",
            ),
        )


class EicVerification(models.Model):
    lookup = models.OneToOneField(
        PlantCodeProposal, on_delete=models.CASCADE, related_name="verification"
    )
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    action = models.CharField(max_length=24, choices=VerificationAction)
    contradiction = models.ForeignKey(
        "metering.EpiasMeterEvidence", null=True, on_delete=models.PROTECT, related_name="+"
    )
    connection_revision = models.PositiveIntegerField(null=True)
    expected_eic = models.CharField(max_length=16)
    provider_plant_id = models.PositiveBigIntegerField()
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    requested_at = models.DateTimeField()

    class Meta:
        constraints = (
            choices_check("action", VerificationAction),
            models.CheckConstraint(
                condition=Q(
                    provider_plant_id__gte=1,
                    expected_eic__regex=f"^{EIC_PATTERN}$",
                )
                & (Q(settlement_plant_id__isnull=True) | Q(settlement_plant_id__gte=1))
                & (
                    Q(action=VerificationAction.CONNECT, connection_revision__isnull=True)
                    | Q(connection_revision__isnull=False, connection_revision__gte=1)
                )
                & (
                    Q(action=VerificationAction.RESOLVE_CONTRADICTION, contradiction__isnull=False)
                    | (
                        ~Q(action=VerificationAction.RESOLVE_CONTRADICTION)
                        & Q(contradiction__isnull=True)
                    )
                ),
                name="eicverification_identity_chk",
            ),
        )
        indexes = (models.Index(fields=("requested_at", "id"), name="eicverification_due_idx"),)
