from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tiktok_inbox", "0004_uploadfence_revocation")]
    operations = [
        migrations.AlterField(
            model_name="uploadgrant",
            name="disconnect_key",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
        migrations.AlterField(
            model_name="uploadfence",
            name="revocation",
            field=models.CharField(blank=True, db_default="", default="", max_length=12),
        ),
    ]
