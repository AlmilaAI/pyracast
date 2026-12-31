from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0007_centrerun_layout_sha256"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="CountryRun",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("source", models.PositiveSmallIntegerField()),
                ("starts_at", models.DateTimeField()),
                ("next_ask_at", models.DateTimeField(null=True)),
                ("failures", models.PositiveSmallIntegerField(db_default=0, default=0)),
                ("road", models.CharField(blank=True, default="", max_length=6)),
                ("published_at", models.DateTimeField(null=True)),
                ("read_at", models.DateTimeField(null=True)),
                ("downloaded_bytes", models.PositiveBigIntegerField(default=0)),
                ("sha256", models.CharField(blank=True, default="", max_length=64)),
                ("content", models.BinaryField(null=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("source", "starts_at"), name="countryrun_run_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            next_ask_at__isnull=True,
                            published_at__isnull=False,
                            read_at__isnull=False,
                            sha256__regex="^[0-9a-f]{64}$",
                            content__isnull=False,
                        )
                        & ~models.Q(road="")
                        | models.Q(next_ask_at__isnull=False, content__isnull=True),
                        name="countryrun_content_chk",
                    ),
                ],
            },
        ),
    ]
