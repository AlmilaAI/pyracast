from typing import ClassVar

from django.db import migrations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0006_weathernext_renewal"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        # Maintained via RunSQL rather than Django GeneratedField because Django 6.1's
        # GeneratedField._check_supported() probes PostgreSQL pg_version over TCP during
        # offline `django check` / `makemigrations --check`, and does not emit NOT NULL.
        migrations.RunSQL(
            sql=(
                "ALTER TABLE weather_centres_centrerun "
                "ADD COLUMN layout_sha256 bytea "
                "GENERATED ALWAYS AS (sha256(jsonb_send(layout))) STORED NOT NULL"
            ),
            reverse_sql="ALTER TABLE weather_centres_centrerun DROP COLUMN layout_sha256",
        ),
    ]
