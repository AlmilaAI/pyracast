from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = (("outreach", "0003_offers"),)

    operations = (
        migrations.AddField(
            model_name="contact",
            name="source",
            field=models.CharField(blank=True, db_default="", default="", max_length=120),
        ),
        migrations.AddField(
            model_name="outreachmail",
            name="opened_digest",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
    )
