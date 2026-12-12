from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [("roo", "0051_committee_portfolios")]

    operations = [
        migrations.CreateModel(
            name="BoostModerationWork",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(max_length=255, unique=True)),
                ("kind", models.CharField(max_length=24)),
                ("state", models.CharField(max_length=24)),
                ("data", models.JSONField(default=dict)),
                ("due_at", models.DateTimeField(default=timezone.now)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"indexes": [models.Index(fields=["kind", "state", "due_at"], name="roo_boost_work_due_idx")]},
        ),
    ]
