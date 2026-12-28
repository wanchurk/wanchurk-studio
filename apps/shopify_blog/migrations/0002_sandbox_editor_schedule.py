import django.db.models.deletion
import uuid
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('shopify_blog', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='sandboxblogtarget',
            name='merchant_timezone',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='sandboxdraft',
            name='cover_asset_id',
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='sandboxdraft',
            name='cover_sha256',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='sandboxdraft',
            name='seo_description',
            field=models.CharField(blank=True, default='', max_length=1024),
        ),
        migrations.AddField(
            model_name='sandboxdraft',
            name='seo_title',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.CreateModel(
            name='SandboxSchedule',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('due_utc', models.DateTimeField()),
                ('timezone_name', models.CharField(max_length=64)),
                ('draft', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='local_plan', to='shopify_blog.sandboxdraft')),
            ],
        ),
    ]
