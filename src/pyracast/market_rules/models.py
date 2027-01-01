from django.conf import settings
from django.db import models
from django.utils import timezone


class MarketDecision(models.Model):
    first_day = models.DateField()
    title = models.CharField(max_length=240)
    gazette_url = models.URLField(max_length=500)
    article = models.CharField(max_length=200)
    is_final = models.BooleanField()
    note = models.CharField(max_length=500, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    undoes = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    source_id = models.CharField(max_length=80, blank=True)
    read_on = models.DateField()


class MarketRuleValue(models.Model):
    decision = models.ForeignKey(MarketDecision, on_delete=models.PROTECT, related_name="rates")
    code = models.CharField(max_length=80)
    number = models.DecimalField(max_digits=14, decimal_places=6, null=True)
    choice = models.CharField(max_length=20, null=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=("decision", "code"), name="marketrulevalue_code_uniq"),
            models.CheckConstraint(
                condition=models.Q(number=None) | models.Q(choice=None),
                name="marketrulevalue_one_kind_chk",
            ),
        )


class DollarRate(models.Model):
    """One calendar day of the central bank; no rate says that it issued no bulletin that day."""

    day = models.DateField(unique=True)
    # TL for one US dollar, for bank transfers (ForexBuying).
    buying = models.DecimalField(max_digits=10, decimal_places=6, null=True)
    # The bank's own number, such as 2026/248.
    bulletin = models.CharField(max_length=12, null=True)
    read_at = models.DateTimeField()

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=models.Q(buying__isnull=True, bulletin__isnull=True)
                | models.Q(
                    buying__isnull=False,
                    bulletin__isnull=False,
                    buying__gt=0,
                    # Also refuses NaN, which PostgreSQL holds above every number.
                    buying__lt=10_000,
                    bulletin__regex=r"^[0-9]{4}/[0-9]{1,3}$",
                ),
                name="dollarrate_bulletin_chk",
            ),
        )
