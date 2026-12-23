from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0024_new_vm_permissions")]
    operations = [
        migrations.AddField(
            model_name="userattributes", name=name,
            field=models.CharField(max_length=16, default="", blank=True, editable=False),
        )
        for name in ("density", "vm_layout", "health_group")
    ]
