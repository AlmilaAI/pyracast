from typing import ClassVar

import django.db.models.lookups
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

import pyracast.db
from pyracast.schema_objects import operations

UNREAD_FIELDS = (
    "acceptance_date",
    "aggregator_code",
    "aggregator_name",
    "call_letter_date",
    "call_letter_reference",
    "connection_agreement_date",
    "has_scheme_addition",
    "imbalance_cost_share_pct",
    "licence_power_mwm",
    "scheme_addition",
    "scheme_other",
    "scheme_version",
    "seller_fee_currency",
    "seller_fee_per_mwh",
)
UNREAD_MODELS = ("BalanceGroupMembership", "MarketParticipant", "PlantConsumptionSite")
REPLACED_CHECKS = (
    "plantregimerow_licence_mwm_chk",
    "plantregimerow_imbalance_share_chk",
    "plantregimerow_seller_fee_chk",
    "plantregimerow_fee_currency_chk",
    "plantregimerow_unlicensed_power_chk",
    "plantregimerow_licensed_dates_chk",
    "plantregimerow_aggregator_fields_chk",
    "plantregimerow_commercial_terms_chk",
    "plantregimerow_scheme_other_chk",
    "plantregimerow_scheme_details_chk",
    "plantregimerow_scheme_addition_chk",
    "plantregimerow_nonblank_text_chk",
    "plantregimerow_field_sources_chk",
)


def refuse_recorded_values(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    rows = pyracast.db.stored_rows(apps, editor, "plants.PlantRegimeRow")
    recorded = [
        field for field in UNREAD_FIELDS if rows.filter(**{f"{field}__isnull": False}).exists()
    ] + [
        model
        for model in UNREAD_MODELS
        if pyracast.db.stored_rows(apps, editor, f"plants.{model}").exists()
    ]
    if recorded:
        raise RuntimeError(f"Recorded values would be lost: {', '.join(recorded)}")


def forget_dropped_models(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    pyracast.db.forget_content_types(
        apps, editor, Q(app_label="plants", model__in=[name.lower() for name in UNREAD_MODELS])
    )


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("plants", "0048_drop_calibration"),
    ]

    operations: ClassVar[list[Operation]] = [
        pyracast.db.Precondition(refuse_recorded_values),
        *operations("plants", "0049_drop_unread_licence_fields"),
        *(migrations.DeleteModel(name=name) for name in UNREAD_MODELS),
        migrations.RemoveConstraint(
            model_name="plantregimerow", name="plantregimerow_id_plant_uniq"
        ),
        *(
            migrations.RemoveConstraint(model_name="plantregimerow", name=name)
            for name in REPLACED_CHECKS
        ),
        *(migrations.RemoveField(model_name="plantregimerow", name=name) for name in UNREAD_FIELDS),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("licence_kind", "licensed"),
                    ("licence_power_mwe__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_unlicensed_power_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("licence_kind", "unlicensed"),
                    ("purchase_start__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_licensed_dates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("scheme__in", ["yekdem", "yeka", "other"]), ("scheme__isnull", False)
                    ),
                    ("scheme_ends_on__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_scheme_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("seller_other__isnull", True),
                    models.Q(("seller_other__regex", "^\\s*$"), _negated=True),
                    _connector="OR",
                ),
                name="plantregimerow_nonblank_text_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("field_sources"), "object"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "field_sources",
                            models.Value(
                                'strict $.keyvalue() ? (!(@.key == "licence_kind" '
                                '|| @.key == "licence_power_mwe" '
                                '|| @.key == "connection_power_mw" '
                                '|| @.key == "seller" || @.key == "seller_other" '
                                '|| @.key == "scheme" || @.key == "scheme_ends_on" '
                                '|| @.key == "purchase_start" || @.key == "grid_level" '
                                '|| @.key == "feeds_consumer_at_connection_point") '
                                '|| @.value.type() != "string" '
                                '|| (@.value != "declared" && @.value != "derived" '
                                '&& @.value != "assumed"))'
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="plantregimerow_field_sources_chk",
            ),
        ),
        migrations.RunPython(forget_dropped_models, migrations.RunPython.noop),
    ]
