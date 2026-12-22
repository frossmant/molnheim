from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("operations", "0006_claim_resource_text")]

    operations = [
        migrations.AddIndex(
            model_name="operation",
            index=models.Index(fields=["-finished_at", "-id"], name="operation_recent_end"),
        ),
    ]
