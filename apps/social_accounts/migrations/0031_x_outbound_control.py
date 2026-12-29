from django.db import migrations, models


def initialize_control(apps, schema_editor):
    db = schema_editor.connection.alias
    # Never enable a missing or manually hidden X channel during migration.
    apps.get_model("social_accounts", "PlatformVisibility").objects.using(db).get_or_create(
        platform="x", defaults={"is_visible": False}
    )
    apps.get_model("social_accounts", "XOutboundControl").objects.using(db).create(pk=1)


class Migration(migrations.Migration):
    dependencies = [("social_accounts", "0030_x_channel")]
    operations = [
        migrations.CreateModel(
            name="XOutboundControl",
            fields=[
                ("id", models.PositiveSmallIntegerField(primary_key=True, serialize=False)),
                ("pending", models.UUIDField(editable=False, null=True)),
            ],
            options={"db_table": "social_accounts_xoutboundcontrol"},
        ),
        migrations.RunPython(initialize_control, migrations.RunPython.noop),
    ]
