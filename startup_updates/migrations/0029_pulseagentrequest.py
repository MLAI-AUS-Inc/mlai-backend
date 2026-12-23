import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """One new table for "Draft with <agent>" requests. Touches no existing data."""

    dependencies = [
        ("agent_runtime", "0002_dot_accounts"),
        ("organizations", "0003_organization_billing_user"),
        ("startup_updates", "0028_monthlyupdatequality"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PulseAgentRequest",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("company_id", models.UUIDField()),
                (
                    "agent_name",
                    models.CharField(blank=True, default="", max_length=120),
                ),
                ("app_id", models.CharField(max_length=64)),
                ("channel_id", models.CharField(max_length=64)),
                ("binding_revision", models.CharField(max_length=128)),
                ("event_id", models.CharField(max_length=255)),
                ("scope", models.CharField(max_length=16)),
                ("month", models.DateField()),
                ("base_update_id", models.BigIntegerField(blank=True, null=True)),
                ("base_revision_id", models.BigIntegerField(blank=True, null=True)),
                (
                    "financial_refresh_id",
                    models.CharField(blank=True, default="", max_length=100),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("waiting", "waiting"),
                            ("needs_you", "needs_you"),
                            ("saved", "saved"),
                            ("unreadable", "unreadable"),
                            ("expired", "expired"),
                            ("superseded", "superseded"),
                        ],
                        default="waiting",
                        max_length=16,
                    ),
                ),
                ("code", models.CharField(blank=True, default="", max_length=64)),
                ("reason", models.CharField(blank=True, default="", max_length=300)),
                ("saved_update_id", models.BigIntegerField(blank=True, null=True)),
                ("next_check_at", models.DateTimeField()),
                ("lease_token", models.UUIDField(blank=True, null=True)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                ("deadline_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "installation",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="agent_runtime.agentinstallation",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="organizations.organization",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["state", "next_check_at"], name="pulse_agent_due_idx"
                    ),
                    models.Index(
                        fields=["user", "company_id", "month"],
                        name="pulse_agent_owner_idx",
                    ),
                ],
            },
        ),
    ]
