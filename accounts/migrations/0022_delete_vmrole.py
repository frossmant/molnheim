from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("accounts", "0021_fill_roles")]
    operations = [migrations.DeleteModel("VMRole")]
