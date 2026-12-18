from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("common", "0001_initial")]

    operations = [
        migrations.CreateModel(
            name="FirstRun",
            fields=[
                ("id", models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False, serialize=False)),
                ("challenge_hash", models.CharField(max_length=64, blank=True)),
                ("challenge_expires_at", models.DateTimeField(null=True)),
                ("code_hash", models.CharField(max_length=64, blank=True)),
                ("session_hash", models.CharField(max_length=64, blank=True)),
                ("expires_at", models.DateTimeField(null=True)),
                ("completed_at", models.DateTimeField(null=True)),
                ("site_name", models.CharField(max_length=50, blank=True)),
            ],
            options={"constraints": [models.CheckConstraint(condition=models.Q(id=1), name="common_single_first_run")]},
        ),
    ]
