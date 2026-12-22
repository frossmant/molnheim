from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0018_vmrole")]
    operations = [
        migrations.AddField("userattributes", "language", models.CharField(max_length=16, default="", blank=True, editable=False))
    ]
