import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inbox", "0006_inboxmessage_api_refreshed_at"), ("social_accounts", "0030_x_channel")]
    operations = [
        migrations.CreateModel(
            name="InstagramPoll",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("channel", models.CharField(max_length=8)),
                ("last_attempt_at", models.DateTimeField()),
                ("last_success_at", models.DateTimeField(blank=True, null=True)),
                ("outcome", models.CharField(max_length=20)),
                ("failures", models.PositiveBigIntegerField(default=0)),
                ("consecutive_failures", models.PositiveBigIntegerField(default=0)),
                ("received_any", models.BooleanField(default=False)),
                ("history_complete", models.BooleanField(default=False)),
                ("continuation", models.JSONField(blank=True, default=dict)),
                ("sweep_started_at", models.DateTimeField(blank=True, null=True)),
                ("initial_interrupted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "social_account",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="instagram_polls",
                        to="social_accounts.socialaccount",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("social_account", "channel"), name="ig_poll_account_channel")
                ]
            },
        ),
    ]
