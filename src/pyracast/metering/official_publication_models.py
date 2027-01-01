from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from pyracast.db import choices_check, json_shape_check, lease_check
from pyracast.eic import EIC_PATTERN
from pyracast.metering.market_calls import EpiasJobStatus, OfficialScheduleCall, refusal_constraints

PROVIDER = "epias"
MARKET_ZONE = "TR1"
CONTRACT = "dpp_first_v1"
FINAL_CONTRACT = "dpp_final_v1"
OPEN_REQUESTS = ("pending", "running", "awaiting_publication")
CONTROL_REASON_MAX_LENGTH = 500


class ResourceState(models.TextChoices):
    ACTIVE = "active", _("Active")
    STOPPED = "stopped", _("Stopped")


class OfficialReopenOrigin(models.TextChoices):
    OPERATOR = "operator", _("Reopened by operator")
    SUBSCRIBER = "subscriber", _("Reopened by returning subscriber")


class OfficialProduct(models.TextChoices):
    PLANT_LIST = "plant_list", _("Plant list")
    UNITS_BY_PLANT = "units_by_plant", _("Units by plant")
    ORGANIZATION_LIST = "organization_list", _("Organization list")
    UNITS_BY_ORG = "units_by_org", _("Units by organization")
    UNIT_CHECK = "unit_check", _("Unit check")
    PLAN = "plan", _("Plan")


class OfficialPurpose(models.TextChoices):
    DAILY = "daily"
    CATALOGUE = "catalogue"
    RECHECK = "recheck"
    HISTORY = "history"
    REPAIR = "repair"
    CONSOLE = "console"


class AttemptStatus(models.TextChoices):
    STARTED = "started"
    SUCCEEDED = "succeeded"
    UNPUBLISHED = "unpublished"
    PARTIAL = "partial"
    FAILED = "failed"
    CONTRADICTION = "contradiction"
    UNCERTAIN = "uncertain"


class EditionProof(models.TextChoices):
    SINGLE_PAGE = "single_page"
    PROVIDER_REVISION = "provider_revision"
    UNPROVEN_MULTIPAGE = "unproven_multipage"


class IncidentKind(models.TextChoices):
    RESPONSE_CHANGED = "response_changed", _("Provider response changed")
    REVISION_CONFLICT = "revision_conflict", _("Revision conflict")
    IDENTITY_BROKEN = "identity_broken", _("Unit identity unresolved")
    COLLECTION_FAILED = "collection_failed", _("Collection failed")


class IncidentStatus(models.TextChoices):
    OPEN = "open"
    RESOLVED = "resolved"


class OfficialResource(models.Model):
    provider = models.CharField(max_length=32, default=PROVIDER)
    market_zone = models.CharField(max_length=16, default=MARKET_ZONE)
    contract_version = models.CharField(max_length=32, default=CONTRACT)
    uevcb_eic = models.CharField(max_length=16)
    state = models.CharField(max_length=16, choices=ResourceState, default=ResourceState.ACTIVE)
    revision = models.PositiveIntegerField(default=1)
    opened_at = models.DateTimeField()
    stopped_at = models.DateTimeField(null=True)
    stopped_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True
    )
    stop_reason = models.CharField(max_length=CONTROL_REASON_MAX_LENGTH, blank=True)
    reopened_at = models.DateTimeField(null=True)
    reopened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", null=True
    )
    reopen_reason = models.CharField(max_length=CONTROL_REASON_MAX_LENGTH, blank=True)
    reopen_origin = models.CharField(max_length=20, choices=OfficialReopenOrigin, blank=True)
    last_org_id = models.PositiveBigIntegerField(null=True)
    last_uevcb_id = models.PositiveBigIntegerField(null=True)
    last_identity_date = models.DateField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def plan_label(self) -> str:
        return str(_("Final KGÜP") if self.contract_version == FINAL_CONTRACT else _("First KGÜP"))

    class Meta:
        indexes = (
            models.Index(fields=("state", "id"), name="officialresource_state_idx"),
            models.Index(fields=("uevcb_eic",), name="officialresource_eic_idx"),
        )
        constraints = (
            choices_check("state", ResourceState),
            choices_check("reopen_origin", OfficialReopenOrigin, blank=True),
            models.UniqueConstraint(
                fields=("provider", "market_zone", "contract_version", "uevcb_eic"),
                name="officialresource_scope_uniq",
            ),
            models.CheckConstraint(
                condition=Q(uevcb_eic__regex=rf"^{EIC_PATTERN}$", revision__gte=1),
                name="officialresource_identity_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    last_org_id__isnull=True,
                    last_uevcb_id__isnull=True,
                    last_identity_date__isnull=True,
                )
                | Q(
                    last_org_id__isnull=False,
                    last_org_id__gte=1,
                    last_uevcb_id__isnull=False,
                    last_uevcb_id__gte=1,
                    last_identity_date__isnull=False,
                ),
                name="officialresource_hint_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    state="active", stopped_at__isnull=True, stopped_by__isnull=True, stop_reason=""
                )
                | Q(
                    state="stopped",
                    stopped_at__isnull=False,
                    stopped_by__isnull=False,
                    stop_reason__regex=r"\S",
                ),
                name="officialresource_stop_chk",
            ),
            models.CheckConstraint(
                condition=Q(
                    reopen_origin="",
                    reopened_at__isnull=True,
                    reopened_by__isnull=True,
                    reopen_reason="",
                )
                | Q(
                    reopen_origin="subscriber",
                    reopened_at__isnull=False,
                    reopened_by__isnull=True,
                    reopen_reason="",
                )
                | Q(
                    reopen_origin="operator",
                    reopened_at__isnull=False,
                    reopened_by__isnull=False,
                    reopen_reason__regex=r"\S",
                ),
                name="officialresource_reopen_chk",
            ),
        )


class OfficialScope(models.Model):
    resource = models.ForeignKey(OfficialResource, on_delete=models.PROTECT, null=True)
    product = models.CharField(max_length=24, choices=OfficialProduct)
    target_date = models.DateField()
    scope_key = models.CharField(max_length=128)

    class Meta:
        abstract = True
        constraints = (
            choices_check("product", OfficialProduct),
            models.CheckConstraint(
                condition=Q(product="plan", resource__isnull=False)
                | (~Q(product="plan") & Q(resource__isnull=True)),
                name="%(class)s_resource_chk",
            ),
        )


class PublicationScope(OfficialScope):
    provider = models.CharField(max_length=32, default=PROVIDER)
    market_zone = models.CharField(max_length=16, default=MARKET_ZONE)
    contract_version = models.CharField(max_length=32, default=CONTRACT)

    class Meta(OfficialScope.Meta):
        abstract = True


class OfficialRequest(PublicationScope):
    scope_params = models.JSONField(default=dict)
    purpose = models.CharField(max_length=16, choices=OfficialPurpose)
    status = models.CharField(max_length=20, choices=EpiasJobStatus, default=EpiasJobStatus.PENDING)
    available_at = models.DateTimeField()
    retry_until = models.DateTimeField(null=True)
    provider_pause_until = models.DateTimeField(null=True)
    dispatched_at = models.DateTimeField(null=True)
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    automatic_returns = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=100, blank=True)
    last_call = models.CharField(max_length=20, choices=OfficialScheduleCall, blank=True)
    last_call_status = models.CharField(max_length=12, blank=True)
    finished_at = models.DateTimeField(null=True)
    result_edition = models.ForeignKey(
        "metering.OfficialEdition", on_delete=models.PROTECT, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = (
            models.Index(fields=("status", "available_at", "id"), name="officialrequest_due_idx"),
            models.Index(fields=("scope_key", "-id"), name="officialrequest_key_idx"),
            models.Index(fields=("resource", "target_date"), name="officialrequest_res_idx"),
        )
        constraints = (
            *OfficialScope.Meta.constraints,
            *refusal_constraints(OfficialScheduleCall),
            choices_check("purpose", OfficialPurpose),
            choices_check("status", EpiasJobStatus),
            lease_check(("running",)),
            json_shape_check("scope_params", "object"),
            models.UniqueConstraint(
                fields=("scope_key",),
                condition=Q(status__in=OPEN_REQUESTS),
                name="officialrequest_open_scope_uniq",
            ),
        )


class OfficialAttempt(models.Model):
    request = models.ForeignKey(OfficialRequest, on_delete=models.PROTECT)
    permit_token = models.UUIDField(null=True)
    status = models.CharField(max_length=20, choices=AttemptStatus, default=AttemptStatus.STARTED)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    last_call = models.CharField(max_length=20, choices=OfficialScheduleCall, blank=True)
    last_call_status = models.CharField(max_length=12, blank=True)
    error_code = models.CharField(max_length=100, blank=True)
    organization_id = models.PositiveBigIntegerField(null=True)
    uevcb_id = models.PositiveBigIntegerField(null=True)
    page_count = models.PositiveIntegerField(null=True)
    page_digests = models.JSONField(default=list)
    provider_revision_token = models.CharField(max_length=128, blank=True)
    quarantine_payload = models.JSONField(null=True)

    class Meta:
        indexes = (models.Index(fields=("request", "-id"), name="officialattempt_req_idx"),)
        constraints = (
            *refusal_constraints(OfficialScheduleCall),
            choices_check("status", AttemptStatus),
            json_shape_check("page_digests", "array"),
            models.UniqueConstraint(
                fields=("request",),
                condition=Q(status="started"),
                name="officialattempt_started_uniq",
            ),
        )


class OfficialEdition(PublicationScope):
    edition_number = models.PositiveIntegerField()
    content_sha256 = models.CharField(max_length=64)
    page_count = models.PositiveIntegerField()
    page_digests = models.JSONField()
    provider_revision_token = models.CharField(max_length=128, blank=True)
    coherence_proof = models.CharField(max_length=24, choices=EditionProof)
    organization_id = models.PositiveBigIntegerField(null=True)
    uevcb_id = models.PositiveBigIntegerField(null=True)
    uevcb_eic = models.CharField(max_length=16, blank=True)
    payload = models.JSONField()
    retrieved_at = models.DateTimeField()
    attempt = models.ForeignKey(OfficialAttempt, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = (
            models.Index(fields=("resource", "-target_date"), name="officialedition_res_idx"),
        )
        constraints = (
            *OfficialScope.Meta.constraints,
            choices_check("coherence_proof", EditionProof),
            json_shape_check("page_digests", "array"),
            json_shape_check("payload", "array"),
            models.UniqueConstraint(
                fields=("scope_key", "edition_number"), name="officialedition_number_uniq"
            ),
            models.CheckConstraint(
                condition=Q(
                    page_count__gte=1,
                    edition_number__gte=1,
                    content_sha256__regex=r"^[0-9a-f]{64}$",
                ),
                name="officialedition_content_chk",
            ),
            models.CheckConstraint(
                condition=~Q(product="plan")
                | Q(
                    uevcb_eic__regex=rf"^{EIC_PATTERN}$",
                    organization_id__isnull=False,
                    organization_id__gte=1,
                    uevcb_id__isnull=False,
                    uevcb_id__gte=1,
                ),
                name="officialedition_identity_chk",
            ),
            models.CheckConstraint(
                condition=Q(coherence_proof="single_page", page_count=1)
                | Q(
                    coherence_proof="unproven_multipage",
                    page_count__gt=1,
                    provider_revision_token="",
                )
                | (
                    Q(coherence_proof="provider_revision", page_count__gt=1)
                    & ~Q(provider_revision_token="")
                ),
                name="officialedition_proof_chk",
            ),
        )


class OfficialReceipt(models.Model):
    edition = models.ForeignKey(OfficialEdition, on_delete=models.PROTECT)
    attempt = models.OneToOneField(OfficialAttempt, on_delete=models.PROTECT)
    observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = (models.Index(fields=("edition", "-observed_at"), name="officialreceipt_ed_idx"),)


class OfficialIncident(OfficialScope):
    kind = models.CharField(max_length=24, choices=IncidentKind)
    status = models.CharField(max_length=16, choices=IncidentStatus, default=IncidentStatus.OPEN)
    opened_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    last_recheck_requested_at = models.DateTimeField(null=True)
    occurrence_count = models.PositiveIntegerField(default=1)
    first_attempt = models.ForeignKey(OfficialAttempt, on_delete=models.PROTECT, related_name="+")
    last_attempt = models.ForeignKey(OfficialAttempt, on_delete=models.PROTECT, related_name="+")
    last_error = models.CharField(max_length=100)
    last_call = models.CharField(max_length=20, choices=OfficialScheduleCall, blank=True)
    last_call_status = models.CharField(max_length=12, blank=True)
    details = models.JSONField(default=dict)
    resolved_at = models.DateTimeField(null=True)
    resolved_by_edition = models.ForeignKey(OfficialEdition, on_delete=models.PROTECT, null=True)
    resolved_by_attempt = models.ForeignKey(
        OfficialAttempt, on_delete=models.PROTECT, null=True, related_name="+"
    )

    class Meta:
        indexes = (
            models.Index(fields=("status", "-last_seen_at"), name="officialincident_open_idx"),
            models.Index(fields=("resource", "status"), name="officialincident_res_idx"),
        )
        constraints = (
            *OfficialScope.Meta.constraints,
            *refusal_constraints(OfficialScheduleCall),
            choices_check("kind", IncidentKind),
            choices_check("status", IncidentStatus),
            json_shape_check("details", "object"),
            models.UniqueConstraint(
                fields=("scope_key", "kind"),
                condition=Q(status="open"),
                name="officialincident_open_uniq",
            ),
            models.CheckConstraint(
                condition=Q(occurrence_count__gte=1), name="officialincident_count_chk"
            ),
            models.CheckConstraint(
                condition=Q(
                    status="resolved",
                    resolved_at__isnull=False,
                    resolved_by_edition__isnull=False,
                    resolved_by_attempt__isnull=False,
                )
                | Q(
                    status="open",
                    resolved_at__isnull=True,
                    resolved_by_edition__isnull=True,
                    resolved_by_attempt__isnull=True,
                ),
                name="officialincident_resolution_chk",
            ),
        )
