from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("social_accounts", "0026_alter_analyticsplatformconfig_platform_and_more")]
    operations = [
        migrations.AddField(
            model_name="socialaccount",
            name="instagram_business_id",
            field=models.CharField(blank=True, editable=False, max_length=64, null=True),
        ),
    ]
