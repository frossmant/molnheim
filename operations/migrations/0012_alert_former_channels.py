from django.db import migrations


class Migration(migrations.Migration):
    """What an alert had of its two channels is with its deliveries now."""

    dependencies = [("operations", "0011_former_alert_channels")]

    operations = [migrations.RemoveField("alert", name) for name in ("mailed", "posted", "sent_at", "tries", "error")]
