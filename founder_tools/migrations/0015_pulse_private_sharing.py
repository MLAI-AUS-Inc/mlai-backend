import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('founder_tools', '0014_admin_startup_portfolio'),
        ('organizations', '0003_organization_billing_user'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='StartupUpdateViewer',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('kind', models.CharField(choices=[('person', 'Person'), ('email', 'Email'), ('group', 'Group')], max_length=8)),
                ('email', models.EmailField(blank=True, default='', max_length=254)),
                ('group', models.CharField(blank=True, default='', max_length=16)),
                ('source', models.CharField(blank=True, default='', max_length=16)),
                ('note', models.CharField(blank=True, default='', max_length=200)),
                ('token_generation', models.PositiveIntegerField(default=1)),
                ('emails_muted_at', models.DateTimeField(blank=True, null=True)),
                ('invited_at', models.DateTimeField(auto_now_add=True)),
                ('first_opened_at', models.DateTimeField(blank=True, null=True)),
                ('last_opened_at', models.DateTimeField(blank=True, null=True)),
                ('revoked_at', models.DateTimeField(blank=True, null=True)),
                ('invited_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='update_viewers', to='organizations.organization')),
                ('user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'indexes': [
                    models.Index(fields=['user', 'revoked_at'], name='update_viewer_by_user'),
                    models.Index(fields=['email', 'revoked_at'], name='update_viewer_by_email'),
                ],
                'constraints': [
                    models.UniqueConstraint(condition=models.Q(('kind', 'person'), ('revoked_at__isnull', True)), fields=('organization', 'user'), name='uniq_live_update_viewer_person'),
                    models.UniqueConstraint(condition=models.Q(('kind', 'email'), ('revoked_at__isnull', True)), fields=('organization', 'email'), name='uniq_live_update_viewer_email'),
                    models.UniqueConstraint(condition=models.Q(('kind', 'group'), ('revoked_at__isnull', True)), fields=('organization', 'group'), name='uniq_live_update_viewer_group'),
                ],
            },
        ),
        migrations.CreateModel(
            name='PulseShareSuppression',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('email_sha256', models.CharField(max_length=64, unique=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name='PulseShareDelivery',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('update_id', models.PositiveBigIntegerField(default=0)),
                ('key', models.CharField(max_length=120, unique=True)),
                ('state', models.CharField(choices=[('queued', 'Queued'), ('sending', 'Sending'), ('sent', 'Sent'), ('failed', 'Failed'), ('cancelled', 'Cancelled')], default='queued', max_length=12)),
                ('created_at', models.DateTimeField()),
                ('available_at', models.DateTimeField()),
                ('leased_at', models.DateTimeField(blank=True, null=True)),
                ('attempts', models.PositiveSmallIntegerField(default=0)),
                ('viewer', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='deliveries', to='founder_tools.startupupdateviewer')),
            ],
            options={
                'indexes': [models.Index(fields=['state', 'available_at'], name='pulse_share_delivery_due')],
            },
        ),
    ]
