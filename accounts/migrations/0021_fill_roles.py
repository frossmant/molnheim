"""VM roles and groups' permissions become roles, and the default roles and groups are made.
Nobody gains or loses a permission: each group is linked to a role of exactly what it had, and
users keep their own permissions, their VMs' rights and is_staff."""
from django.db import migrations

# written out, not read from the code: a migration does the same on every version
PERMISSIONS = {
    "instances": {
        "clone_instances": "Can clone instances", "passwordless_console": "Can access console without password",
        "view_instances": "Can view instances", "snapshot_instances": "Can snapshot instances",
        "backup_instances": "Can back up instances", "details_instances": "Can see instance details and statistics",
        "power_instances": "Can start and stop instances",
        "console_instances": "Can open instance consoles",
        "media_instances": "Can mount ISO images",
        "change_instances": "Can edit instance settings and resources",
        "console_settings": "Can change console settings", "delete_instances": "Can delete instances",
        "edit_templates": "Can edit templates",
    },
    "accounts": {
        "change_password": "Can change password", "monitor_hosts": "Read host health and hardware history",
        "view_events": "Read system events", "download_diagnostics": "Download system diagnostics",
        "manage_settings": "Can change panel settings", "manage_users": "Can manage users",
        "read_logs": "Can read the audit log", "manage_tags": "Can manage tags",
        "manage_panel_backup": "Can manage panel backups", "view_health": "Can see system health",
    },
}
FLAGS = {"is_power": "power_instances", "is_console": "console_instances", "is_change": "change_instances",
         "is_delete": "delete_instances", "is_vnc": "console_settings"}
# role: its permissions, its default group if it has one, and whether that has the full inventory
DEFAULTS = {
    "User": (["change_password", "passwordless_console"], "Users", False),
    "Virtual machine operator": (["details_instances", "power_instances", "console_instances", "passwordless_console",
                                  "media_instances"], None, False),
    "Console user": (["console_instances", "passwordless_console"], None, False),
    "Virtual machine administrator": ([name for name in PERMISSIONS["instances"] if name != "view_instances"],
                                      "Virtual machine administrators", True),
    "Template editor": (["edit_templates"], "Template editors", False),
    "Auditor": (["details_instances", "monitor_hosts", "view_events", "read_logs"], "Auditors", True),
    "Panel administrator": ([*PERMISSIONS["accounts"], "passwordless_console"], "Panel administrators", False),
}


def fill(apps, schema_editor):
    db = schema_editor.connection.alias
    Role, VMRole = apps.get_model("accounts", "Role"), apps.get_model("accounts", "VMRole")
    Inventory = apps.get_model("accounts", "GroupInventory")
    Group, Permission = apps.get_model("auth", "Group"), apps.get_model("auth", "Permission")
    ContentType, User = apps.get_model("contenttypes", "ContentType"), apps.get_model("auth", "User")

    # Django makes a new permission's row only after all migrations: made here first, and kept by it
    rows = {}
    for app, names in PERMISSIONS.items():
        kind = ContentType.objects.using(db).get_or_create(app_label=app, model="permissionset")[0]
        for codename, name in names.items():
            rows[codename] = Permission.objects.using(db).get_or_create(
                content_type=kind, codename=codename, defaults={"name": name})[0]

    def free(name):
        taken = set(Role.objects.using(db).values_list("name", flat=True))
        return next(new for new in (name, *(f"{name[:140]} ({n})" for n in range(2, 1000))) if new not in taken)

    vm_roles = {role.pk: role for role in VMRole.objects.using(db).all()}
    for role in vm_roles.values():  # with what it inherits
        flags, seen, at = set(), set(), role
        while at is not None and at.pk not in seen:
            seen.add(at.pk)
            flags |= {flag for flag in FLAGS if getattr(at, flag)}
            at = vm_roles.get(at.parent_id)
        Role.objects.using(db).create(name=role.name).permissions.set(
            [rows["details_instances"], *(rows[FLAGS[flag]] for flag in flags)])

    for user in User.objects.using(db).filter(user_permissions=rows["view_instances"]):
        user.user_permissions.add(rows["details_instances"])
    for group in Group.objects.using(db).order_by("pk"):
        permissions = list(group.permissions.all())
        if rows["view_instances"] in permissions:  # which showed the details too, now a permission of its own
            permissions.append(rows["details_instances"])
            group.permissions.add(rows["details_instances"])
        if permissions:
            role = Role.objects.using(db).create(name=free(group.name))
            role.permissions.set(permissions)
            role.groups.add(group)

    for name, (codenames, group_name, everything) in DEFAULTS.items():
        role, created = Role.objects.using(db).get_or_create(name=name)
        if not created:  # one's own of that name
            continue
        role.permissions.set([rows[codename] for codename in codenames])
        if group_name:
            group, created = Group.objects.using(db).get_or_create(name=group_name)
            if created:
                role.groups.add(group)
                if everything:  # its VM permissions count there, not as the group's own (accounts.apps)
                    Inventory.objects.using(db).create(group=group, everything=True)
                group.permissions.set([rows[codename] for codename in codenames
                                       if not everything or codename in PERMISSIONS["accounts"]])

    if not User.objects.using(db).exists():  # a new installation: the empty group of admin.0003 says nothing
        Group.objects.using(db).filter(name="Technicians", permissions=None).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0020_roles"),
        ("instances", "0030_vm_permissions"),
        ("admin", "0003_create_group_technicians"),
        ("contenttypes", "0002_remove_content_type_name"),
    ]
    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
