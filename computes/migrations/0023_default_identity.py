from django.db import migrations, models


def identify_default(apps, schema_editor):
    db = schema_editor.connection.alias
    clusters = apps.get_model("computes", "Cluster").objects.using(db)
    logs = apps.get_model("logs", "Logs").objects.using(db)
    original = dict(customer="", datacenter="Default", name="Default")
    default = clusters.filter(**original).first()
    # Previous versions recreated the original path after each sidebar rename.
    # Follow successful renames and require the destination to predate the copy.
    org, site, name = "", "Default", "Default"
    for message in logs.filter(success=True, message__contains=": rename to ").order_by("pk").values_list("message", flat=True):
        subject, _, new = message.partition(": rename to ")
        if subject == f"Organization {org or 'Default'}":
            org = new
        elif subject == f"Site {org}/{site}":
            site = new
        elif subject == f"Cluster {org or 'Default'} / {site} / {name}":
            name = new
    renamed = clusters.filter(customer=org, datacenter=site, name=name).first()
    if renamed and (not default or renamed.pk < default.pk):
        hosts = apps.get_model("computes", "Compute").objects.using(db)
        if (default and not default.vm_groups and default.placement_rule == "balanced"
                and not hosts.filter(customer="", cluster="Default").exists()):
            default.delete()
            # A prior version could also recreate the standalone site.
            if not clusters.filter(datacenter="Default").exists():
                orgs = apps.get_model("computes", "Organization").objects.using(db)
                if not orgs.filter(site="Default").exists():
                    apps.get_model("computes", "Datacenter").objects.using(db).filter(name="Default").delete()
        default = renamed
    if not default:
        default, _ = clusters.get_or_create(**original)
    clusters.filter(pk=default.pk).update(is_default=True)


class Migration(migrations.Migration):
    dependencies = [("computes", "0022_default_inventory"), ("logs", "0007_recent_indexes")]
    operations = [
        migrations.AddField(model_name="cluster", name="is_default",
                            field=models.BooleanField(editable=False, null=True, unique=True)),
        migrations.RunPython(identify_default, migrations.RunPython.noop),
    ]
