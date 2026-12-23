"""The default role Virtual machine administrator gets the two new VM permissions, unless somebody has
the role already: nobody gains a permission by an update."""
from django.db import migrations

NEW = {"hardware_instances": "Can add and remove disks and network cards", "create_instances": "Can create instances"}


def add(apps, schema_editor):
    db = schema_editor.connection.alias
    Permission, Role = apps.get_model("auth", "Permission"), apps.get_model("accounts", "Role")
    kind = apps.get_model("contenttypes", "ContentType").objects.using(db).get_or_create(
        app_label="instances", model="permissionset")[0]
    rows = [Permission.objects.using(db).get_or_create(content_type=kind, codename=codename, defaults={"name": name})[0]
            for codename, name in NEW.items()]
    role = Role.objects.using(db).filter(name="Virtual machine administrator", groups__user=None).first()
    if role is not None and not role.groups.filter(user__isnull=False).exists():
        role.permissions.add(*rows)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0023_quota_otp_expiry"), ("instances", "0032_create_and_hardware")]
    operations = [migrations.RunPython(add, migrations.RunPython.noop)]
