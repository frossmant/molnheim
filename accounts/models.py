from computes.models import Cluster
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _
from instances.models import Instance
from knox.models import AbstractAuthToken

from .rights import VM_RIGHTS, in_vm_group


class UserInstanceManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().select_related("instance", "user")


class UserInstance(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    instance = models.ForeignKey(Instance, on_delete=models.CASCADE)
    is_details = models.BooleanField(default=True)
    is_power = models.BooleanField(default=True)
    is_console = models.BooleanField(default=True)
    is_change = models.BooleanField(default=False)
    is_delete = models.BooleanField(default=False)
    is_vnc = models.BooleanField(default=False)
    is_media = models.BooleanField(default=False)
    is_snapshot = models.BooleanField(default=False)
    is_backup = models.BooleanField(default=False)
    is_clone = models.BooleanField(default=False)
    is_hardware = models.BooleanField(default=False)

    objects = UserInstanceManager()

    def __str__(self):
        return _('Instance "%(inst)s" of user %(user)s') % {
            "inst": self.instance,
            "user": self.user,
        }

    def rights_shown(self):
        """The rights this row gives, named for the pages; those that need another one only with it."""
        names = {"is_details": _("Details"), "is_power": _("Power controls"), "is_console": _("Open console"), "is_media": _("Mount ISO images"),
                 "is_change": _("Change settings"),
                 "is_vnc": _("Change console settings"), "is_snapshot": _("Snapshots"), "is_backup": _("Backups"),
                 "is_clone": _("Clone"), "is_hardware": _("Disks and network cards"), "is_delete": _("Delete the VM")}
        needs = {"is_vnc": ("is_change", "is_console"), "is_snapshot": ("is_change",), "is_backup": ("is_change",),
                 "is_hardware": ("is_change",)}
        return [name for flag, name in names.items()
                if getattr(self, flag) and all(getattr(self, need) for need in needs.get(flag, ()))]

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "instance"], name="unique_user_instance")]


class UserSSHKey(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    keyname = models.CharField(_("key name"), max_length=25)
    keypublic = models.TextField(_("public key"), max_length=16384)

    def __str__(self):
        return self.keyname


class UserAttributes(models.Model):
    density = models.CharField(max_length=16, default="", blank=True, editable=False)
    vm_layout = models.CharField(max_length=16, default="", blank=True, editable=False)
    health_group = models.CharField(max_length=16, default="", blank=True, editable=False)
    language = models.CharField(max_length=16, default="", blank=True, editable=False)
    theme = models.CharField(max_length=64, blank=True, default="", editable=False)
    # with theme "auto": the ones for a light and for a dark system
    theme_light = models.CharField(max_length=64, blank=True, default="", editable=False)
    theme_dark = models.CharField(max_length=64, blank=True, default="", editable=False)
    vm_views = models.JSONField(default=list, blank=True, editable=False)  # [{"name", "view"}] of the VM list (saved_views.js)
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    can_clone_instances = models.BooleanField(default=True)
    must_change_password = models.BooleanField(default=False)
    # the last day the user may sign in (accounts.gate); not for a superuser
    expires_on = models.DateField(_("access ends"), null=True, blank=True)
    max_instances = models.IntegerField(
        _("max instances"),
        default=2,
        help_text=_("-1: no limit; 0: none allowed"),
        validators=[MinValueValidator(-1)],
    )
    max_cpus = models.IntegerField(
        _("max CPUs"),
        default=2,
        help_text=_("-1: no limit; 0: none allowed"),
        validators=[MinValueValidator(-1)],
    )
    max_memory = models.IntegerField(
        _("max memory (MiB)"),
        default=2048,
        help_text=_("-1: no limit; 0: none allowed"),
        validators=[MinValueValidator(-1)],
    )
    max_disk_size = models.IntegerField(
        _("max disk size (GiB)"),
        default=20,
        help_text=_("-1: no limit; 0: none allowed"),
        validators=[MinValueValidator(-1)],
    )
    max_backup_size = models.IntegerField(
        _("max backup size (GiB)"),
        default=0,
        help_text=_("-1: no limit; 0: none allowed"),
        validators=[MinValueValidator(-1)],
    )

    def __str__(self):
        return self.user.username


class PermissionSet(models.Model):
    """
    Dummy model for holding set of permissions we need to be automatically added by Django
    """

    class Meta:
        default_permissions = ()
        permissions = (
            ("change_password", _("Can change password")),
            ("monitor_hosts", "Read host health and hardware history"),
            ("view_events", "Read system events"),
            ("download_diagnostics", "Download system diagnostics"),
            ("manage_settings", "Can change panel settings"),
            ("manage_users", "Can manage users"),
            ("read_logs", "Can read the audit log"),
            ("manage_tags", "Can manage tags"),
            ("manage_panel_backup", "Can manage panel backups"),
            ("view_health", "Can see system health"),
        )

        managed = False


class ApiToken(AbstractAuthToken):
    """A token for the REST API, kept as a digest (django-rest-knox); the
    name says what uses it."""
    LIMIT = 10  # per user, expired ones not counted

    name = models.CharField(_("name"), max_length=64)
    https_only = models.BooleanField(default=False)
    last_used = models.DateTimeField(_("last used"), null=True, blank=True)

    class Meta:
        ordering = ["-created"]


class ExternalIdentity(models.Model):
    """The person of a single sign-on provider an account belongs to (accounts.oidc)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="identities")
    issuer = models.CharField(max_length=255)
    subject = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["issuer", "subject"], name="one_user_per_identity"),
                       models.UniqueConstraint(fields=["user", "issuer"], name="one_identity_per_issuer")]


class Passkey(models.Model):
    """A key of a user's device or security key (accounts.passkeys); credential and public_key base64url."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="passkeys")
    name = models.CharField(max_length=64)
    credential = models.CharField(max_length=1400, unique=True)
    public_key = models.TextField()
    sign_count = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True)

    class Meta:
        ordering = ["created_at"]


class DeviceGrant(models.Model):
    """Single-use approval, with only digests of the two pairing codes."""
    device = models.CharField(max_length=64, primary_key=True)
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=64)
    days = models.PositiveSmallIntegerField()
    expires = models.DateTimeField(db_index=True)
    user = models.ForeignKey(User, null=True, on_delete=models.CASCADE)
    stamp = models.CharField(max_length=64, blank=True)


class GroupInventory(models.Model):
    """Where a group's VM permissions count, and the VMs its members see: everything, or the sites,
    clusters, VM groups and VMs chosen. A group without one gives them on the VMs given to each member."""
    group = models.OneToOneField("auth.Group", on_delete=models.CASCADE, related_name="inventory")
    everything = models.BooleanField(default=False)
    sites = models.JSONField(default=list, blank=True)  # [[organization, site]]: a site is a name of the hosts'
    clusters = models.ManyToManyField("computes.Cluster", blank=True, related_name="+")
    vm_groups = models.JSONField(default=list, blank=True)  # [[cluster's id, path]], each with the groups inside it
    instances = models.ManyToManyField(Instance, blank=True, related_name="group_inventories")

    def host_ids(self, hosts):
        """Those of the hosts in the chosen sites and clusters."""
        sites = {tuple(site) for site in self.sites}
        clusters = list(self.clusters.all())
        return {host.pk for host in hosts if (host.customer, host.site_name) in sites
                or any(cluster.contains(host) for cluster in clusters)}

    @classmethod
    def rename_sites(cls, renamed):
        """The chosen sites after a rename or a deletion: renamed(organization, site) is the new pair,
        or None when it is gone, so that one made again later under the name is not chosen."""
        for inventory in cls.objects.select_for_update().exclude(sites=[]):
            sites = [list(new) for new in (renamed(*site) for site in inventory.sites) if new]
            if sites != inventory.sites:
                inventory.sites = sites
                inventory.save(update_fields=["sites"])


    @classmethod
    def rename_vm_group(cls, cluster, old, new):
        """The chosen VM groups of the cluster after group old, with those inside it, became new (None: gone)."""
        for inventory in cls.objects.select_for_update().exclude(vm_groups=[]):
            groups = [[pk, path] if pk != cluster.pk or not in_vm_group(path, old) else [pk, new + path[len(old):]]
                      for pk, path in inventory.vm_groups if new is not None or pk != cluster.pk or not in_vm_group(path, old)]
            if groups != inventory.vm_groups:
                inventory.vm_groups = groups
                inventory.save(update_fields=["vm_groups"])

    def hosts_of_vm_groups(self, hosts):
        """[(the ids of the hosts of the group's cluster, its path)] of the chosen VM groups."""
        clusters = Cluster.objects.in_bulk([pk for pk, _path in self.vm_groups])
        return [({host.pk for host in hosts if clusters[pk].contains(host)}, path)
                for pk, path in self.vm_groups if pk in clusters]


class GroupQuota(models.Model):
    """The most the VMs of a group may have together (accounts.rights.group_vms), beside each
    member's own quota (UserAttributes). -1: no limit."""
    group = models.OneToOneField("auth.Group", on_delete=models.CASCADE, related_name="quota")
    max_instances = models.IntegerField(default=-1, validators=[MinValueValidator(-1)])
    max_cpus = models.IntegerField(default=-1, validators=[MinValueValidator(-1)])
    max_memory = models.IntegerField(default=-1, validators=[MinValueValidator(-1)])  # MiB
    max_disk_size = models.IntegerField(default=-1, validators=[MinValueValidator(-1)])  # GiB


class Role(models.Model):
    """A named set of permissions (accounts.rights.CATALOG). Its groups' members have them (accounts.apps)."""
    id = models.BigAutoField(primary_key=True)
    name = models.CharField(_("name"), max_length=150, unique=True, error_messages={
        "unique": _("There is a role with this name already")})
    permissions = models.ManyToManyField("auth.Permission", blank=True)
    # its users set up a one-time code before they do anything else (accounts.gate)
    require_otp = models.BooleanField(default=False)
    groups = models.ManyToManyField("auth.Group", blank=True, related_name="roles")

    def __str__(self):
        return self.name

    def vm_flags(self):
        """The UserInstance flags that give a user this role on one VM."""
        codenames = {p.codename for p in self.permissions.all()}
        return {flag: codename in codenames for flag, codename in VM_RIGHTS.values() if flag}


class RecoveryCode(models.Model):
    """A code that signs its user in once in place of the authenticator app's (accounts.otp). The code itself is not kept."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="recovery_codes")
    digest = models.CharField(max_length=64)
