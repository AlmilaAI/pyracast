from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (("links", "0003_installer_link"),)

    operations = (
        migrations.AddField(
            model_name="device",
            name="close_time",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="device",
            name="last_data_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="device",
            name="missed_since",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="device",
            name="open_time",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="data_since",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="login_notice_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="sourcegrant",
            name="permission_notice_at",
            field=models.DateTimeField(null=True),
        ),
    )
