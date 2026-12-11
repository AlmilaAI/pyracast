from typing import Literal, Self, TypedDict

from django.conf import settings
from django.db import connection, models
from django.db.models import F, Q
from django.utils import timezone

from pyracast.db import choices_check
from pyracast.eic import EIC_PATTERN
from pyracast.metering.market_calls import MarketCall

EIC_LOCK_SPACE = 0x50594549


class DirectoryCandidate(TypedDict):
    directory: Literal["realtime", "settlement"]
    id: int
    name: str


class LookupOutcome(models.TextChoices):
    PENDING = "pending", "Pending"
    MATCHED = "matched", "Matched"
    NOT_FOUND = "not_found", "Not found"
    AMBIGUOUS = "ambiguous", "Ambiguous"
    FAILED = "failed", "Failed"


class VerificationAction(models.TextChoices):
    CONNECT = "connect", "Connect"
    RECONNECT = "reconnect", "Reconnect"


def _directory_work_checks() -> tuple[models.CheckConstraint, ...]:
    return (
        models.CheckConstraint(
            condition=Q(lease_token__isnull=True, lease_expires_at__isnull=True)
            | Q(lease_token__isnull=False, lease_expires_at__isnull=False),
            name="%(class)s_lease_chk",
        ),
        models.CheckConstraint(
            condition=Q(last_call="", last_call_status="")
            | (~Q(last_call="") & ~Q(last_call_status="")),
            name="%(class)s_refusal_pair_chk",
        ),
        models.CheckConstraint(
            condition=Q(
                last_call_status__regex=r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"
            ),
            name="%(class)s_refusal_status_chk",
        ),
    )


class EicLookupQuerySet[M: EicLookup = EicLookup, Row = M](models.QuerySet[M, Row]):
    def current(self) -> Self:
        return self.filter(
            retired_at__isnull=True,
            parameters_revision=F("plant__parameters_revision"),
        )


class EicLookup(models.Model):
    plant = models.ForeignKey("plants.Plant", on_delete=models.PROTECT)
    parameters_revision = models.PositiveIntegerField()
    eic = models.CharField(max_length=16)
    outcome = models.CharField(max_length=12, choices=LookupOutcome, default=LookupOutcome.PENDING)
    provider_plant_id = models.PositiveBigIntegerField(null=True)
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    epias_name = models.CharField(max_length=300, blank=True)
    candidates = models.JSONField(default=list)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField()
    looked_up_at = models.DateTimeField(null=True)
    retired_at = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    last_call = models.CharField(max_length=24, choices=MarketCall, blank=True)
    last_call_status = models.CharField(max_length=12, blank=True)
    manual_only = models.BooleanField(default=False)
    manual_error = models.CharField(max_length=60, blank=True)
    manual_candidates = models.JSONField(default=list)
    manual_last_call = models.CharField(max_length=24, choices=MarketCall, blank=True)
    manual_last_call_status = models.CharField(max_length=12, blank=True)

    objects = EicLookupQuerySet.as_manager()

    @staticmethod
    def lock_codes(*codes: str) -> None:
        nonempty = sorted(set(codes) - {""})
        if not nonempty:
            return
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT hashtext(code) FROM unnest(%s::text[]) AS eics(code) ORDER BY 1",
                [nonempty],
            )
            for (key,) in cursor.fetchall():
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [EIC_LOCK_SPACE, key])

    @classmethod
    def record_declaration(
        cls, plant_id: int, previous_revision: int, revision: int, eic: str
    ) -> None:
        previous = (
            cls.objects.select_for_update()
            .filter(
                plant_id=plant_id,
                parameters_revision=previous_revision,
                retired_at__isnull=True,
            )
            .first()
        )
        if previous is not None:
            EicVerification.objects.filter(lookup=previous).delete()
            if not previous.manual_only and previous.eic == eic:
                previous.parameters_revision = revision
                previous.manual_error, previous.manual_candidates = "", []
                previous.save(
                    update_fields=("parameters_revision", "manual_error", "manual_candidates")
                )
                return
            previous.retired_at = timezone.now()
            previous.lease_token = previous.lease_expires_at = None
            previous.save(update_fields=("retired_at", "lease_token", "lease_expires_at"))
        if eic:
            cls.objects.get_or_create(
                plant_id=plant_id,
                parameters_revision=revision,
                defaults={"eic": eic, "available_at": timezone.now()},
            )

    @classmethod
    def cancel_plant_work(cls, plant_id: int) -> None:
        EicVerification.objects.filter(lookup__plant_id=plant_id).delete()
        cls.objects.filter(plant_id=plant_id, retired_at__isnull=True).update(
            lease_token=None,
            lease_expires_at=None,
            manual_error="",
            manual_candidates=[],
        )

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=("plant", "parameters_revision"), name="eiclookup_declaration_uniq"
            ),
            choices_check("outcome", LookupOutcome),
            choices_check("last_call", MarketCall, blank=True),
            choices_check("manual_last_call", MarketCall, blank=True),
            models.CheckConstraint(
                condition=Q(parameters_revision__gte=1, eic__regex=f"^{EIC_PATTERN}$"),
                name="eiclookup_declaration_chk",
            ),
            *_directory_work_checks(),
            models.CheckConstraint(
                condition=~Q(outcome=LookupOutcome.MATCHED)
                | Q(provider_plant_id__isnull=False, provider_plant_id__gte=1),
                name="eiclookup_matched_plant_chk",
            ),
            models.CheckConstraint(
                condition=Q(manual_last_call="", manual_last_call_status="")
                | (~Q(manual_last_call="") & ~Q(manual_last_call_status="")),
                name="eiclookup_manual_refusal_pair_chk",
            ),
            models.CheckConstraint(
                condition=Q(manual_only=False)
                | Q(provider_plant_id__isnull=True, lease_token__isnull=True),
                name="eiclookup_manual_only_chk",
            ),
        )
        indexes = (
            models.Index(
                fields=("available_at", "id"),
                condition=Q(
                    outcome=LookupOutcome.PENDING, retired_at__isnull=True, manual_only=False
                ),
                name="eiclookup_due_idx",
            ),
        )


class EicVerification(models.Model):
    lookup = models.OneToOneField(EicLookup, on_delete=models.CASCADE, related_name="verification")
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    action = models.CharField(max_length=10, choices=VerificationAction)
    parameters_revision = models.PositiveIntegerField()
    connection_revision = models.PositiveIntegerField(null=True)
    expected_eic = models.CharField(max_length=16)
    provider_plant_id = models.PositiveBigIntegerField()
    settlement_plant_id = models.PositiveBigIntegerField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField()
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    last_call = models.CharField(max_length=24, choices=MarketCall, blank=True)
    last_call_status = models.CharField(max_length=12, blank=True)

    class Meta:
        constraints = (
            choices_check("action", VerificationAction),
            choices_check("last_call", MarketCall, blank=True),
            models.CheckConstraint(
                condition=Q(
                    parameters_revision__gte=1,
                    provider_plant_id__gte=1,
                    expected_eic__regex=f"^{EIC_PATTERN}$",
                )
                & (Q(settlement_plant_id__isnull=True) | Q(settlement_plant_id__gte=1))
                & (
                    Q(action=VerificationAction.CONNECT, connection_revision__isnull=True)
                    | Q(connection_revision__isnull=False, connection_revision__gte=1)
                ),
                name="eicverification_identity_chk",
            ),
            *_directory_work_checks(),
        )
        indexes = (models.Index(fields=("available_at", "id"), name="eicverification_due_idx"),)
