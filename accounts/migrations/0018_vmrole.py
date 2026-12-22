from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0017_roles")]
    operations = [migrations.CreateModel(name="VMRole", fields=[
        ("id", models.BigAutoField(primary_key=True, serialize=False)),
        ("name", models.CharField(max_length=64, unique=True)),
        ("parent", models.ForeignKey("accounts.vmrole", blank=True, null=True, on_delete=models.PROTECT)),
        *[(key, models.BooleanField(default=False)) for key in ("is_power", "is_console", "is_change", "is_delete", "is_vnc")],
    ])]
