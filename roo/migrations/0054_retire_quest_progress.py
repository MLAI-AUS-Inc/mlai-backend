"""Retire Quest progress without creating or dropping a table on any installation."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("roo", "0053_google_play_purchase")]

    # 0011 was recorded even on installations without the physical table.
    # Keep any historical rows on installations that do have it.
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[migrations.DeleteModel(name="QuestProgress")],
        ),
    ]
