from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0008_weather_accounts"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="HostedRunWithdrawal",
            fields=[
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="withdrawal",
                        serialize=False,
                        to="hosted_weather.hostedrun",
                    ),
                ),
                ("withdrawn_at", models.DateTimeField(db_index=True)),
                ("reason", models.CharField(max_length=500)),
                (
                    "replacement_state",
                    models.CharField(
                        choices=[
                            ("repair_queued", "Repair Queued"),
                            ("covered_by_other_version", "Covered"),
                            ("explicit_gap_fixed_lead", "Fixed"),
                            ("explicit_gap_archive_boundary", "Archive"),
                            ("explicit_gap_no_feed", "No Feed"),
                        ],
                        max_length=32,
                    ),
                ),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="hostedrunrecheck",
            name="hostedrunrecheck_cause_chk",
        ),
        migrations.RemoveConstraint(
            model_name="hostedrunrecheck",
            name="hostedrunrecheck_last_validated_outcome_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherpurchaseattempt",
            name="weatherpurchaseattempt_outcome_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherpurchaseattempt",
            name="weatherpurchaseattempt_quality_decision_chk",
        ),
        migrations.AlterField(
            model_name="hostedrunrecheck",
            name="cause",
            field=models.CharField(
                blank=True,
                choices=[
                    ("withdrawn_repair", "Withdrawn Repair"),
                    ("mature_confirmed_absence", "Mature Confirmed Absence"),
                    ("mature_unusable_stored", "Mature Unusable Stored"),
                    ("young_deferral", "Young Deferral"),
                    ("legacy_ambiguous_recheck", "Legacy Ambiguous Recheck"),
                ],
                default="",
                max_length=28,
            ),
        ),
        migrations.AlterField(
            model_name="hostedrunrecheck",
            name="last_validated_outcome",
            field=models.CharField(
                blank=True,
                choices=[
                    ("withdrawn_repeat", "Withdrawn Repeat"),
                    ("stored_usable", "Stored Usable"),
                    ("stored_unusable", "Stored Unusable"),
                    ("reused_equal", "Reused Equal"),
                    ("slot_blocked", "Slot Blocked"),
                    ("withheld_conflict", "Withheld Conflict"),
                    ("fixed_conflict_retained", "Fixed Conflict Retained"),
                    ("explicit_empty", "Explicit Empty"),
                    ("verified_absence", "Verified Absence"),
                    ("unsupported_request", "Unsupported Request"),
                    ("malformed_response", "Malformed Response"),
                    ("access_refused", "Access Refused"),
                    ("authentication_failed", "Authentication Failed"),
                    ("quota_exceeded", "Quota Exceeded"),
                    ("unknown_denial", "Unknown Denial"),
                    ("rate_limited", "Rate Limited"),
                    ("transient_failure", "Transient Failure"),
                ],
                default="",
                max_length=28,
            ),
        ),
        migrations.AlterField(
            model_name="weatherpurchaseattempt",
            name="outcome",
            field=models.CharField(
                blank=True,
                choices=[
                    ("withdrawn_repeat", "Withdrawn Repeat"),
                    ("stored_usable", "Stored Usable"),
                    ("stored_unusable", "Stored Unusable"),
                    ("reused_equal", "Reused Equal"),
                    ("slot_blocked", "Slot Blocked"),
                    ("withheld_conflict", "Withheld Conflict"),
                    ("fixed_conflict_retained", "Fixed Conflict Retained"),
                    ("explicit_empty", "Explicit Empty"),
                    ("verified_absence", "Verified Absence"),
                    ("unsupported_request", "Unsupported Request"),
                    ("malformed_response", "Malformed Response"),
                    ("access_refused", "Access Refused"),
                    ("authentication_failed", "Authentication Failed"),
                    ("quota_exceeded", "Quota Exceeded"),
                    ("unknown_denial", "Unknown Denial"),
                    ("rate_limited", "Rate Limited"),
                    ("transient_failure", "Transient Failure"),
                ],
                default="",
                max_length=28,
            ),
        ),
        migrations.AlterField(
            model_name="weatherpurchaseattempt",
            name="quality_decision",
            field=models.CharField(
                blank=True,
                choices=[
                    ("withdrawn_repeat", "Withdrawn Repeat"),
                    ("admitted", "Admitted"),
                    ("reused_equal", "Reused Equal"),
                    ("strict_coverage_gain", "Strict Coverage Gain"),
                    ("withheld_conflict", "Withheld Conflict"),
                    ("fixed_conflict_retained", "Fixed Conflict Retained"),
                    ("slot_blocked", "Slot Blocked"),
                ],
                default="",
                max_length=24,
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "cause__in",
                        [
                            "",
                            "withdrawn_repair",
                            "mature_confirmed_absence",
                            "mature_unusable_stored",
                            "young_deferral",
                            "legacy_ambiguous_recheck",
                        ],
                    )
                ),
                name="hostedrunrecheck_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_validated_outcome__in",
                        [
                            "",
                            "withdrawn_repeat",
                            "stored_usable",
                            "stored_unusable",
                            "reused_equal",
                            "slot_blocked",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "explicit_empty",
                            "verified_absence",
                            "unsupported_request",
                            "malformed_response",
                            "access_refused",
                            "authentication_failed",
                            "quota_exceeded",
                            "unknown_denial",
                            "rate_limited",
                            "transient_failure",
                        ],
                    )
                ),
                name="hostedrunrecheck_last_validated_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        [
                            "",
                            "withdrawn_repeat",
                            "stored_usable",
                            "stored_unusable",
                            "reused_equal",
                            "slot_blocked",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "explicit_empty",
                            "verified_absence",
                            "unsupported_request",
                            "malformed_response",
                            "access_refused",
                            "authentication_failed",
                            "quota_exceeded",
                            "unknown_denial",
                            "rate_limited",
                            "transient_failure",
                        ],
                    )
                ),
                name="weatherpurchaseattempt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "quality_decision__in",
                        [
                            "",
                            "withdrawn_repeat",
                            "admitted",
                            "reused_equal",
                            "strict_coverage_gain",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "slot_blocked",
                        ],
                    )
                ),
                name="weatherpurchaseattempt_quality_decision_chk",
            ),
        ),
        migrations.AddField(
            model_name="hostedrunwithdrawal",
            name="actor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="hosted_run_withdrawals",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "replacement_state__in",
                        [
                            "repair_queued",
                            "covered_by_other_version",
                            "explicit_gap_fixed_lead",
                            "explicit_gap_archive_boundary",
                            "explicit_gap_no_feed",
                        ],
                    )
                ),
                name="hostedrunwithdrawal_replacement_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__regex", "^\\s*$"), _negated=True),
                name="hostedrunwithdrawal_reason_chk",
            ),
        ),
        *operations("hosted_weather", "0009_weather_withdrawals"),
    ]
