from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("media_library", "0003_pendingupload")]

    operations = [
        migrations.AddField(
            model_name="mediaasset",
            name="discard_on_composer_cancel",
            field=models.BooleanField(default=False, db_default=False, editable=False),
        ),
    ]
