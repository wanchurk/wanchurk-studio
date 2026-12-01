from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("analytics", "0004_youtubeperiodreport")]

    operations = [
        migrations.CreateModel(
            name="TikTokStatsGrant",
            fields=[
                ("token_key", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("expires_at", models.DateTimeField(db_index=True)),
            ],
        ),
    ]
