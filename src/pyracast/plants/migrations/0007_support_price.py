from typing import ClassVar

import django.db.models.lookups
from django.db import migrations, models

import pyracast.db

KINDS = [
    ("epdk_licence", "EPDK generation licence"),
    ("call_letter_or_connection", "Call letter or connection agreement"),
    ("system_usage_agreement", "System usage agreement"),
    ("epias_record", "EPİAŞ registration record"),
    ("support_price", "Source of the support price"),
    ("other", "Other"),
]
SOURCES = (
    'strict $.keyvalue() ? (!(@.key == "licence_kind" || @.key == "licence_power_mwe" || '
    '@.key == "connection_power_mw" || @.key == "seller" || @.key == "seller_other" || '
    '@.key == "scheme" || @.key == "scheme_ends_on" || @.key == "support_price" || '
    '@.key == "purchase_start" || @.key == "grid_level" || '
    '@.key == "feeds_consumer_at_connection_point") || @.value.type() != "string" || '
    '(@.value != "declared" && @.value != "derived" && @.value != "assumed"))'
)

# Without their prices two dated rows can be equal, which the next edit refuses; and the checks
# of before know neither this source nor this kind of evidence.
REFUSE_WHILE_PRICED = """
DO $$ BEGIN
IF EXISTS (SELECT FROM plants_plantregimerow WHERE support_price IS NOT NULL)
OR EXISTS (SELECT FROM plants_plantregimeevidence WHERE kind = 'support_price') THEN
    RAISE EXCEPTION 'Support prices are recorded, so this step does not go back.';
END IF;
END $$;
"""


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("plants", "0006_past_days_start")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveConstraint(
            model_name="plantregimeevidence", name="plantregimeevidence_kind_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantregimerow", name="plantregimerow_field_sources_chk"
        ),
        migrations.AddField(
            model_name="plantregimerow",
            name="support_price",
            field=models.DecimalField(decimal_places=6, max_digits=12, null=True),
        ),
        migrations.AddField(
            model_name="plantregimerow",
            name="support_price_unit",
            field=models.CharField(
                choices=[("us_cent_kwh", "US cents/kWh"), ("tl_mwh", "TL/MWh")],
                max_length=12,
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="plantregimeevidence",
            name="kind",
            field=models.CharField(choices=KINDS, max_length=32),
        ),
        migrations.AddConstraint(
            model_name="plantregimeevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", [kind for kind, _ in KINDS])),
                name="plantregimeevidence_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(("support_price_unit__in", ["us_cent_kwh", "tl_mwh"])),
                name="plantregimerow_support_price_unit_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("field_sources__support_price__isnull", True),
                        ("support_price__isnull", True),
                        ("support_price_unit__isnull", True),
                    ),
                    models.Q(
                        ("field_sources__support_price__isnull", False),
                        ("licence_kind", "licensed"),
                        ("scheme__in", ["yekdem", "yeka"]),
                        ("scheme__isnull", False),
                        ("support_price__gt", 0),
                        ("support_price__isnull", False),
                        ("support_price__lt", 1000000),
                        ("support_price_unit__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_support_price_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("field_sources"), "object"),
                    models.Q(
                        pyracast.db.JsonPathExists("field_sources", models.Value(SOURCES)),
                        _negated=True,
                    ),
                ),
                name="plantregimerow_field_sources_chk",
            ),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, REFUSE_WHILE_PRICED),
    ]
