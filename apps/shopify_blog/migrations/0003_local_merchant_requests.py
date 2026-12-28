import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('organizations', '0002_organization_billing_email'),
        ('shopify_blog', '0002_sandbox_editor_schedule'),
        ('workspaces', '0003_alter_workspace_primary_color_and_more'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='SandboxDraftRequest',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('generation', models.PositiveBigIntegerField()),
                ('client_key', models.UUIDField()),
                ('payload_sha256', models.CharField(max_length=64)),
                ('attempted', models.BooleanField(default=False)),
                ('confirmed_draft_id', models.UUIDField(null=True)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('target', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='shopify_blog.sandboxblogtarget')),
            ],
        ),
        migrations.AddField(
            model_name='sandboxdraft',
            name='origin_request',
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to='shopify_blog.sandboxdraftrequest'),
        ),
        migrations.CreateModel(
            name='SandboxMerchant',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('shop', models.SlugField()),
                ('generation', models.PositiveBigIntegerField(default=0)),
                ('active', models.BooleanField(default=False)),
                ('fixture_outcome', models.CharField(choices=[('ack', 'Ack'), ('lost_ack', 'Lost Ack'), ('no_receipt', 'No Receipt')], default='ack', max_length=16)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='organizations.organization')),
                ('principal', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ('workspace', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='workspaces.workspace')),
            ],
        ),
        migrations.AddField(
            model_name='sandboxdraftrequest',
            name='merchant',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='shopify_blog.sandboxmerchant'),
        ),
        migrations.AddConstraint(
            model_name='sandboxmerchant',
            constraint=models.UniqueConstraint(fields=('workspace', 'shop'), name='sb_merchant_workspace_shop'),
        ),
        migrations.AddConstraint(
            model_name='sandboxdraftrequest',
            constraint=models.UniqueConstraint(fields=('merchant', 'generation', 'client_key'), name='sb_request_per_grant'),
        ),
    ]
