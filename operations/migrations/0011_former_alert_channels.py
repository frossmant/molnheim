from django.db import migrations

# what the two channels were told of (operations.events.FORMER, as it was then)
EVENTS = ["vm.fault", "host.offline", "host.usage", "host.hardware", "backup.failed", "backup.missing", "snapshot.failed", "job.uncertain",
          "panel.certificate"]
CHANNELS = [("ALERT_EMAILS", "E-mail", "email", "mailed", lambda value: {"to": value, "prefix": "Molnheim:"}),
            ("ALERT_WEBHOOK", "Webhook", "webhook", "posted", lambda value: {
                "url": value, "format": "json", "method": "POST", "headers": "", "secret": "", "verify": True})]


def make_targets(apps, schema_editor):
    """The alert addresses and the webhook of the Settings page as targets, told of the same, and what they were sent."""
    db = schema_editor.connection.alias
    settings = apps.get_model("appsettings", "AppSettings").objects.using(db)
    targets, alerts, deliveries = (apps.get_model("operations", name).objects.using(db) for name in ("NotifyTarget", "Alert", "Delivery"))
    for key, name, kind, field, config in CHANNELS:
        value = (settings.filter(key=key).values_list("value", flat=True).first() or "").strip()
        if not value:
            continue
        target = targets.create(name=name, kind=kind, config=config(value), events=EVENTS, repeat=0)
        for alert in alerts.all():
            sent = getattr(alert, field)
            deliveries.create(alert=alert, target=target, sent_at=(alert.sent_at or alert.created_at) if sent else None, tries=0 if sent else alert.tries)


class Migration(migrations.Migration):
    dependencies = [("operations", "0010_notification_targets"), ("appsettings", "0035_molnheim_theme")]

    operations = [migrations.RunPython(make_targets, migrations.RunPython.noop)]
