from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("vmbackups", "0011_run_keeps_job_end")]
    operations = [
        migrations.AlterField(model_name="backuptarget", name="name", field=models.CharField(max_length=128, unique=True)),
    ]
