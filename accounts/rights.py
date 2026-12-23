"""What a user may do: the fixed permissions, and the one rule for VMs.

A permission is something the code checks; CATALOG is all of them. A role (Role) is a named set
of permissions, a group is linked to roles, and its members have those roles' permissions. A
superuser has every permission, on everything.

Where a group's VM permissions count is its inventory (GroupInventory): everything, or the sites,
clusters, VM groups and VMs chosen. One without an inventory gives them on the VMs given to each member. So
does a user's own permission. A VM can also be given to a user with rights on that VM alone
(UserInstance's flags).

Django keeps the permissions that count without an inventory as the group's own (accounts.apps),
so has_perm() finds them: every panel permission, and the VM permissions of groups without one.
Whether a user may do something to a VM is vm_rights(), never has_perm().
"""
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

# a right on a VM: the UserInstance flag that gives it on one VM, the permission that gives it
# on every VM the user sees
VM_RIGHTS = {
    "details": ("is_details", "details_instances"),
    "power": ("is_power", "power_instances"),
    "console": ("is_console", "console_instances"),
    "media": ("is_media", "media_instances"),
    "change": ("is_change", "change_instances"),
    "console_settings": ("is_vnc", "console_settings"),
    "hardware": ("is_hardware", "hardware_instances"),
    "snapshot": ("is_snapshot", "snapshot_instances"),
    "backup": ("is_backup", "backup_instances"),
    "clone": ("is_clone", "clone_instances"),
    "delete": ("is_delete", "delete_instances"),
    # no flag of their own: by a role only
    "passwordless": (None, "passwordless_console"),
    "edit_templates": (None, "edit_templates"),
}
# the rights in words, for the access page
RIGHT_NAMES = [
    ("details", _("Details")), ("power", _("Power controls")), ("console", _("Open console")),
    ("passwordless", _("Console without a password")), ("media", _("Mount ISO images")), ("change", _("Change settings")),
    ("hardware", _("Disks and network cards")), ("console_settings", _("Change console settings")),
    ("snapshot", _("Snapshots")), ("backup", _("Backups")), ("clone", _("Clone")), ("delete", _("Delete the VM")),
    ("edit_templates", _("Edit templates")),
]
VM_FLAGS = tuple(flag for flag, _codename in VM_RIGHTS.values() if flag)

# (section, [(app, codename, name, what it lets a user do)]), as the role form shows them
CATALOG = [
    (_("Virtual machines"), [
        ("instances", "view_instances", _("See all virtual machines"),
         _("Every VM and host in the lists, as a group with the full inventory has")),
        ("instances", "details_instances", _("See virtual machine details and statistics"),
         _("The Overview and Stats tabs, addresses and guest system. Without it a virtual machine's page shows only what the user may do")),
        ("instances", "power_instances", _("Start and stop virtual machines"),
         _("Start, shut down, restart and force off")),
        ("instances", "console_instances", _("Open virtual machine consoles"), _("See the screen and use the keyboard")),
        ("instances", "passwordless_console", _("Open consoles without a password"),
         _("The panel fills in the VM's console password")),
        ("instances", "media_instances", _("Mount ISO images"),
         _("Insert an ISO image of the host's pools into the VM's CD-ROM drives, or eject it, from the console")),
        ("instances", "change_instances", _("Edit virtual machine settings and resources"),
         _("vCPUs, memory, disk size, root password, SSH keys, title and description")),
        ("instances", "hardware_instances", _("Add and remove disks and network cards"),
         _("New disks in any VM storage pool of the host within the disk quota, and cards on any network of the host; also needs editing the VM")),
        ("instances", "console_settings", _("Change console settings"),
         _("Console type, password and keyboard; also needs opening consoles and editing the VM")),
        ("instances", "snapshot_instances", _("Snapshot virtual machines"),
         _("Take, revert and delete snapshots; also needs editing the VM")),
        ("instances", "backup_instances", _("Back up virtual machines"),
         _("Back up and restore within the backup quota, on targets open to VM owners; also needs editing the VM")),
        ("instances", "clone_instances", _("Clone virtual machines"),
         _("Templates the user sees, and VMs they may edit, within their quota")),
        ("instances", "create_instances", _("Create virtual machines"),
         _("On the hosts and in the VM groups of the group's inventory, within the quota. A group without an inventory gives it nowhere")),
        ("instances", "delete_instances", _("Delete virtual machines"), _("With their disks, when chosen")),
        ("instances", "edit_templates", _("Edit templates"),
         _("Without it, templates can be cloned but not edited or deleted")),
    ]),
    (_("Monitoring and account"), [
        ("accounts", "change_password", _("Change their own password"), _("On their profile page")),
        ("accounts", "monitor_hosts", _("See host health"),
         _("All host names, health, hardware sensors, certificate warnings and resource history")),
        ("accounts", "view_events", _("Read events"), _("Alerts and recent audit entries across all users")),
        ("accounts", "download_diagnostics", _("Download diagnostics"), _("A sanitized system report")),
    ]),
    (_("Molnheim administration"), [
        ("accounts", "manage_settings", _("Change the panel's settings"), _("The Settings tab")),
        ("accounts", "manage_users", _("Manage users"),
         _("Create, edit, block and delete users and reset their passwords. Never superusers, or users with "
           "more access than their own. Groups and roles stay a superuser's")),
        ("accounts", "read_logs", _("Read the audit log"), _("Every user's actions, with names and addresses")),
        ("accounts", "manage_tags", _("Manage tags"), _("Rename and delete the tags of VMs and hosts")),
        ("accounts", "manage_panel_backup", _("Manage panel backups"),
         _("Run, schedule, verify and delete backups of the panel itself")),
        ("accounts", "view_health", _("See system health"), _("Version, disk space, job worker and SSH host keys")),
    ]),
]


def in_vm_group(path, group):
    """Whether the VM group path is group or one inside it: "A / B" is inside "A"."""
    return path == group or path.startswith(group + " / ")


class Access:
    """One of a user's groups with an inventory: its VM permissions and the VMs they count on."""

    def __init__(self, group, hosts):
        inventory = group.inventory
        self.name = group.name
        self.codenames = {p.codename for role in group.roles.all() for p in role.permissions.all()}
        self.everything = inventory.everything
        self.hosts = set() if inventory.everything else inventory.host_ids(hosts)
        self.vms = set() if inventory.everything else {vm.pk for vm in inventory.instances.all()}
        self.vm_groups = [] if inventory.everything else inventory.hosts_of_vm_groups(hosts)

    def covers(self, instance):
        return (self.everything or instance.compute_id in self.hosts or instance.pk in self.vms
                or any(instance.compute_id in hosts and in_vm_group(instance.vm_group, path) for hosts, path in self.vm_groups))


def create_places(user):
    """[(host, VM group)] where a user who is no superuser may make VMs: the hosts of the inventories of
    their groups with that permission ("" for no VM group), and the VM groups chosen there."""
    from computes.models import Compute

    creating = [access for access in group_access(user) if "create_instances" in access.codenames] if user.is_active else []
    if not creating:
        return []
    hosts = {host.pk: host for host in Compute.objects.order_by("name").prefetch_related("tags")}
    places = {}
    for access in creating:
        for pk in hosts if access.everything else access.hosts & hosts.keys():
            places[pk, ""] = None
        for members, path in access.vm_groups:
            places.update({(pk, path): None for pk in members & hosts.keys()})
    return sorted(((hosts[pk], path) for pk, path in places if not hosts[pk].maintenance and not hosts[pk].read_only),
                  key=lambda place: (place[0].name, place[1]))


def group_access(user):
    """The user's groups with an inventory, read once for the user object, as has_perm() does."""
    if not hasattr(user, "_group_access"):
        from computes.models import Compute

        groups = user.groups.filter(inventory__isnull=False).select_related("inventory").prefetch_related(
            "roles__permissions", "inventory__clusters", "inventory__instances") if user.is_authenticated else ()
        groups = list(groups)
        hosts = list(Compute.objects.prefetch_related("tags")) if any(not g.inventory.everything for g in groups) else []
        user._group_access = [Access(group, hosts) for group in groups]
    return user._group_access


def sees_all(user):
    """Whether the user sees every VM, and the hosts."""
    return user.is_superuser or user.has_perm("instances.view_instances") or (
        user.is_active and any(access.everything for access in group_access(user)))


def visible_vms(user, vms=None):
    """The VMs (of vms) the user sees, each once."""
    from .models import Instance, UserInstance

    vms = Instance.objects.all() if vms is None else vms
    if sees_all(user):
        return vms
    chosen = Q(pk__in=UserInstance.objects.filter(user=user).values("instance"))
    for access in group_access(user):
        chosen |= Q(compute__in=access.hosts) | Q(pk__in=access.vms)
        for hosts, path in access.vm_groups:
            chosen |= Q(compute__in=hosts) & (Q(vm_group=path) | Q(vm_group__startswith=path + " / "))
    return vms.filter(chosen)


def may_somewhere(user, right):
    """Whether the user has the right on some VM: for what is not one VM's."""
    from .models import UserInstance

    flag, codename = VM_RIGHTS[right]
    return (user.is_superuser or user.has_perm(f"instances.{codename}")
            or (user.is_active and any(codename in access.codenames for access in group_access(user)))
            or (flag is not None and UserInstance.objects.filter(user=user, **{flag: True}).exists()))


def vm_rights(user, instance):
    """The user's rights on the VM (keys of VM_RIGHTS), or None if they may not see it. The one
    rule behind the pages, the jobs, the console and the API; a read-only host is checked beside it."""
    if not user.is_active:
        return None
    if user.is_superuser:
        return frozenset(VM_RIGHTS)
    if "userinstance_set" in getattr(instance, "_prefetched_objects_cache", {}):  # the lists
        given = next((ui for ui in instance.userinstance_set.all() if ui.user_id == user.pk), None)
    else:
        given = instance.userinstance_set.filter(user=user).first()
    covering = [access for access in group_access(user) if access.covers(instance)]
    anywhere = given is not None or user.has_perm("instances.view_instances")
    if not anywhere and not covering:
        return None
    rights = {right for right, (flag, codename) in VM_RIGHTS.items()
              if (given is not None and flag and getattr(given, flag))
              or (anywhere and user.has_perm(f"instances.{codename}"))
              or any(codename in access.codenames for access in covering)}
    if user.is_staff:  # what LDAP sets (doc/ldap.md), and what template editors made before roles have
        rights.add("edit_templates")
    if instance.is_template:
        # cloned, not run: its console settings and backups are no user's
        rights -= {"console_settings", "backup", "hardware"}
        if "edit_templates" not in rights:
            rights -= {"change", "delete"}
    if "change" not in rights:
        # cloning copies the disks; a template is there to be cloned
        rights -= {"console_settings", "snapshot", "backup", "hardware"} | (set() if instance.is_template else {"clone"})
    if "console" not in rights:
        rights -= {"console_settings", "passwordless"}
    return frozenset(rights)


def sources(user, instance):
    """[(where from, the rights it gives)] of the user's rights on the VM, for the access page: what
    vm_rights puts together, before it takes away those that need another."""
    if user.is_superuser:
        return [(_("Superuser"), frozenset(VM_RIGHTS))]
    found = []
    given = instance.userinstance_set.filter(user=user).first()
    if given is not None:
        found.append((_("Given on this VM"), {right for right, (flag, _codename) in VM_RIGHTS.items() if flag and getattr(given, flag)}))
    for access in group_access(user):
        if access.covers(instance):
            found.append((access.name, {right for right, (_flag, codename) in VM_RIGHTS.items() if codename in access.codenames}))
    if given is not None or user.has_perm("instances.view_instances"):
        own = {p.codename for p in user.user_permissions.all()}
        found.append((_("Extra permissions"), {right for right, (_flag, codename) in VM_RIGHTS.items() if codename in own}))
        for group in user.groups.filter(inventory__isnull=True).prefetch_related("permissions"):
            codenames = {p.codename for p in group.permissions.all()}
            found.append((group.name, {right for right, (_flag, codename) in VM_RIGHTS.items() if codename in codenames}))
    if user.is_staff:
        found.append((_("Template editor"), {"edit_templates"}))
    return [(name, rights) for name, rights in found if rights]


def group_vms(group, vms=None):
    """The VMs that count in a group's quota, templates not: those of its inventory, or without one
    those given to its members."""
    from computes.models import Compute
    from .models import Instance

    vms = Instance.objects.filter(is_template=False).select_related("compute") if vms is None else vms
    if not hasattr(group, "inventory"):
        return list(vms.filter(userinstance__user__groups=group).distinct())
    access = Access(group, list(Compute.objects.prefetch_related("tags")))
    return [vm for vm in vms if access.covers(vm)]


def groups_with(instance):
    """The names of the groups whose inventory has the VM, for its Users tab."""
    from .models import GroupInventory

    inventories = GroupInventory.objects.select_related("group").prefetch_related(
        "clusters", "instances", "group__roles__permissions")
    return sorted(inventory.group.name for inventory in inventories
                  if Access(inventory.group, [instance.compute]).covers(instance))


# --- who may manage whom: a user manager (accounts.manage_users) gives nobody more than they have

def _own_permissions(user):
    return user.get_all_permissions()


def gives_group(user, group):
    """Whether the user may put others in the group: a superuser any, a user manager one they are
    in, or one without an inventory whose every permission is theirs."""
    if user.is_superuser or group in user.groups.all():
        return True
    if hasattr(group, "inventory"):
        return False
    return {f"{p.content_type.app_label}.{p.codename}" for p in group.permissions.all()} <= _own_permissions(user)


def manages(user, target):
    """Whether the user may change the target's account: with its password they could be it, so only
    one with no more than they have."""
    if user.is_superuser:
        return True
    if not user.has_perm("accounts.manage_users") or target.is_superuser or target.is_staff > user.is_staff or target == user:
        return False
    own = {f"{p.content_type.app_label}.{p.codename}" for p in target.user_permissions.select_related("content_type")}
    return own <= _own_permissions(user) and all(gives_group(user, group) for group in target.groups.all())
