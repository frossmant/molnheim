from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0034_savedconfig")]
    operations = [
        migrations.AddField(model_name="instance", name="agent_issue",
                            field=models.CharField(max_length=16, default="", editable=False)),
    ]
