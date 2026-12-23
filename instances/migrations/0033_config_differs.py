from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0032_create_and_hardware")]
    operations = [
        migrations.AddField("instance", "config_differs", models.BooleanField(default=False, editable=False)),
    ]
