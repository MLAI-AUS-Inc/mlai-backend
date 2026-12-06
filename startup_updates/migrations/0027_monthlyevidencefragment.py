from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("startup_updates", "0026_shared_update_benefits")]

    operations = [
        migrations.CreateModel(
            name="MonthlyEvidenceFragment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("section", models.CharField(default="source_evidence", max_length=32)),
                ("ordinal", models.PositiveBigIntegerField()),
                ("offset", models.PositiveBigIntegerField()),
                ("entry_key", models.TextField()),
                ("entry_bytes", models.PositiveBigIntegerField()),
                ("data", models.BinaryField()),
                ("snapshot", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="evidence_fragments",
                    to="startup_updates.monthlyevidencesnapshot",
                )),
            ],
            options={"constraints": [models.UniqueConstraint(
                fields=("snapshot", "section", "ordinal", "offset"), name="monthly_evidence_fragment_pos",
            )]},
        ),
    ]
