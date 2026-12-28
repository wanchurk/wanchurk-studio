from django.db import migrations, models

# Snapshot the union here so later runtime enum changes cannot rewrite history.
PLATFORM_CHOICES = [
    ("facebook", "Facebook"),
    ("instagram", "Instagram"),
    ("instagram_login", "Instagram (Direct)"),
    ("linkedin_personal", "LinkedIn (Personal Profile)"),
    ("linkedin_company", "LinkedIn (Company Page)"),
    ("tiktok", "TikTok"),
    ("youtube", "YouTube"),
    ("pinterest", "Pinterest"),
    ("threads", "Threads"),
    ("bluesky", "Bluesky"),
    ("google_business", "Google Business Profile"),
    ("mastodon", "Mastodon"),
    ("whatsapp", "WhatsApp"),
    ("devto", "DEV.to"),
    ("wordpress", "WordPress"),
    ("x", "X (Twitter)"),
    ("discord", "Discord"),
    ("telegram", "Telegram"),
]


class Migration(migrations.Migration):
    dependencies = [
        ("credentials", "0009_telegram_channel"),
        ("credentials", "0009_wordpress_channel"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            # Choices do not change the existing database columns.
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="platformcredential",
                    name="platform",
                    field=models.CharField(choices=PLATFORM_CHOICES, max_length=30),
                ),
            ],
        ),
    ]
