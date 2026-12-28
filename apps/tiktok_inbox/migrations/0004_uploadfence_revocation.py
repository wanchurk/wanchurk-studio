from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tiktok_inbox", "0003_original_upload")]
    operations = [
        migrations.AddField(
            model_name="uploadgrant",
            name="disconnect_key",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="uploadfence",
            name="revocation",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
    ]
