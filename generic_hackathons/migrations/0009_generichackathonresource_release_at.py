from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("generic_hackathons", "0008_generichackathonteamjoin"),
    ]

    operations = [
        migrations.AddField(
            model_name="generichackathonresource",
            name="release_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Hidden from participants until this time. Leave blank to show it now.",
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="generichackathonresource",
            name="url",
            field=models.URLField(blank=True, max_length=500, null=True),
        ),
    ]
