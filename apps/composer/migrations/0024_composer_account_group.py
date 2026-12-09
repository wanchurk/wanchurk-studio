import uuid

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("composer", "0023_platformpost_youtube_video_checked_at"),
        ("members", "0003_invitation_last_sent_at_invitation_send_count"),
        ("social_accounts", "0026_alter_analyticsplatformconfig_platform_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="ComposerAccountGroup",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=80)),
                ("accounts", models.ManyToManyField(related_name="+", to="social_accounts.socialaccount")),
                ("membership", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="account_groups", to="members.workspacemembership")),
            ],
            options={
                "ordering": ["name", "pk"],
                "constraints": [models.UniqueConstraint(fields=("membership", "name"), name="composer_member_group_name_uniq")],
            },
        ),
    ]
