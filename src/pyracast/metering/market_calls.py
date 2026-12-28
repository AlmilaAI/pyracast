from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy

from pyracast.db import choices_check


class MarketCall(models.TextChoices):
    SIGN_IN = "sign_in", "Sign-in"
    PLANT_LIST = "plant_list", "Plant list"
    UNITS_BY_PLANT = "units_by_plant", "Units by plant"
    UNITS_BY_ORG = "units_by_org", "Units by organization"
    ORGANIZATION_LIST = "organization_list", "Organization list"
    UNIT_CHECK = "unit_check", "Unit check"
    PLAN = "plan", "Plan"
    REALTIME_DIRECTORY = "realtime_directory", "Realtime directory"
    SETTLEMENT_DIRECTORY = "settlement_directory", "Settlement directory"
    REALTIME_GENERATION = "realtime_generation", "Realtime generation"
    SETTLEMENT_INJECTION = "settlement_injection", "Settlement injection"
    DAY_AHEAD_PRICE = "day_ahead_price", "Day-ahead price"
    SYSTEM_MARGINAL = "system_marginal", "System marginal price"
    SYSTEM_DIRECTION = "system_direction", "System direction"


class OfficialScheduleCall(models.TextChoices):
    SIGN_IN = "sign_in", "Sign-in"
    PLANT_LIST = "plant_list", "Plant list"
    UNITS_BY_PLANT = "units_by_plant", "Units by plant"
    UNITS_BY_ORG = "units_by_org", "Units by organization"
    ORGANIZATION_LIST = "organization_list", "Organization list"
    UNIT_CHECK = "unit_check", "Unit check"
    PLAN = "plan", "Plan"


UNIT_NOT_LISTED = "unit_not_listed"


class EpiasJobError(models.TextChoices):
    CAPACITY_REFUSED = "capacity_refused", gettext_lazy("Exceeds plant capacity")
    RETRY_WINDOW_EXPIRED = "retry_window_expired", gettext_lazy("Retry window expired")
    ATTEMPTS_EXHAUSTED = "attempts_exhausted", gettext_lazy("Attempts exhausted")
    PROVIDER_FAILURE = "epias_provider_failure", gettext_lazy("Epias provider failure")
    CREDENTIALS_MISSING = "epias_credentials_missing", gettext_lazy("EPIAS credentials missing")
    CREDENTIALS_REJECTED = "epias_credentials_rejected", gettext_lazy("EPIAS credentials rejected")
    UNPUBLISHED_DATA = "unpublished_data", gettext_lazy("Unpublished data")
    PARTIAL_DATA = "partial_data", gettext_lazy("Partial data")
    RESPONSE_CHANGED = "epias_response_changed", gettext_lazy("Market response changed")


def refusal_constraints(
    calls: type[models.TextChoices] = MarketCall,
) -> tuple[models.CheckConstraint, ...]:
    return (
        choices_check("last_call", calls, blank=True),
        models.CheckConstraint(
            condition=Q(
                last_call_status__regex=r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"
            ),
            name="%(class)s_last_call_status_chk",
        ),
        models.CheckConstraint(
            condition=Q(last_call="", last_call_status="")
            | (~Q(last_call="") & ~Q(last_call_status="")),
            name="%(class)s_last_call_pair_chk",
        ),
    )


class EpiasJobStatus(models.TextChoices):
    PENDING = "pending", gettext_lazy("Pending")
    RUNNING = "running", gettext_lazy("Running")
    SUCCEEDED = "succeeded", gettext_lazy("Succeeded")
    FAILED = "failed", gettext_lazy("Failed")
    SUPERSEDED = "superseded", gettext_lazy("Superseded")
    AWAITING_PUBLICATION = "awaiting_publication", gettext_lazy("Awaiting publication")
