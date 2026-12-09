from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    """One new table for stored Pulse quality scores. Touches no existing data."""

    dependencies = [("startup_updates", "0027_monthlyevidencefragment")]

    operations = [
        migrations.CreateModel(
            name="MonthlyUpdateQuality",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("score", models.PositiveSmallIntegerField()),
                ("rubric_score", models.PositiveSmallIntegerField()),
                ("model_score", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("grade", models.CharField(max_length=1)),
                ("marks", models.JSONField(blank=True, default=dict)),
                ("tip", models.TextField(blank=True, default="")),
                ("model", models.CharField(blank=True, default="", max_length=64)),
                ("prompt_version", models.PositiveSmallIntegerField(default=0)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("next_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("revision", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, related_name="quality",
                    to="startup_updates.monthlyupdaterevision",
                )),
            ],
            options={"indexes": [models.Index(fields=["model_score", "next_attempt_at"], name="monthly_quality_retry_idx")]},
        ),
    ]
