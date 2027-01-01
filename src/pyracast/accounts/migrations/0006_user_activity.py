import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

BACKFILL_SQL = """
INSERT INTO accounts_useractivity (user_id, last_used_at)
SELECT session.user_id, MAX(session.last_seen_at)
FROM usersessions_usersession AS session
JOIN auth_user AS account ON account.id = session.user_id
WHERE account.is_active
GROUP BY session.user_id
ON CONFLICT (user_id) DO NOTHING
"""


class Migration(migrations.Migration):
    dependencies = (
        ("accounts", "0005_workspace_deletion"),
        ("usersessions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    )

    operations = (
        migrations.CreateModel(
            name="UserActivity",
            fields=[
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        serialize=False,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                ("last_used_at", models.DateTimeField()),
            ],
        ),
        migrations.RunSQL(BACKFILL_SQL, migrations.RunSQL.noop),
    )
