"""Retire the seasonal video models without touching historical data."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("community_chat", "0031_wrapped_media_intel")]

    # Preserve all three tables, their constraints, and existing consent evidence.
    # Any future data disposition requires a separate review.
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.DeleteModel(name="WrappedEvent"),
                migrations.DeleteModel(name="WrappedRequest"),
                migrations.DeleteModel(name="WrappedCleanup"),
                migrations.AlterField(
                    model_name="communitymemberconsent",
                    name="purpose",
                    field=models.CharField(
                        max_length=32,
                        choices=[
                            ("adult_eligibility", "18+ eligibility"),
                            ("terms", "Terms"),
                            ("code_of_conduct", "Code of Conduct"),
                            ("marketing_email", "Marketing email"),
                        ],
                    ),
                ),
            ],
        ),
    ]
