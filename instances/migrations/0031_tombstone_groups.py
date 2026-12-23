from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0030_vm_permissions")]
    operations = [migrations.AddField("instancetombstone", "groups", models.JSONField(default=list))]
