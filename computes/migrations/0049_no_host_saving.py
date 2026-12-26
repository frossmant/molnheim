from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("computes", "0048_only_shut_down")]  # apart from it: PostgreSQL changes no table with rows deleted in the same transaction
    operations = [
        migrations.RemoveField(model_name="powergroup", name="action"),
        migrations.RemoveField(model_name="powergroup", name="everyone"),
        migrations.DeleteModel(name="PowerSaving"),
        migrations.DeleteModel(name="HostRest"),
    ]
