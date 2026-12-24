from django.db import migrations
from django.utils.translation import gettext_noop as _

# key: (name, description), and what they were
NAMES = {
    "VIEW_INSTANCES_LIST_STYLE": (
        (_("List of virtual machines"), _("For administrators. Each can choose their own on their profile.")),
        ("All Instances View Style", "Instances page for administrators: VMs under their host, or one list")),
    "VM_DRBD_STATUS": (
        (_("DRBD state"), _("Shown for each VM in the list of virtual machines")),
        ("VM DRBD Status", "The Instances page shows each VM's DRBD state")),
    "LOGS_PER_PAGE": (
        (_("Rows of logs on a page"), _("On the Logs page")),
        ("Logs per Page", "Rows per page on the Logs page")),
}


def rename(which):
    def change(apps, schema_editor):
        settings = apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias)
        for key, texts in NAMES.items():
            name, description = texts[which]
            settings.filter(key=key).update(name=name, description=description)
    return change


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0038_patch_snapshots")]

    operations = [migrations.RunPython(rename(0), rename(1))]
