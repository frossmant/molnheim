"""What SUSE Multi-Linux Manager (SUSE Manager) or Uyuni knows of the VMs and hosts: the patches they miss."""
import hashlib

from django.db import models

from computes.models import Compute
from instances.models import Instance
from molnheim.sealed import SealedField


class PatchServer(models.Model):
    """The server the panel asks; there is one at most."""
    url = models.CharField(max_length=255)  # https://host[:port]
    username = models.CharField(max_length=64)
    password = SealedField(max_length=255)  # never shown again, nor logged
    ca = models.TextField(blank=True, default="")  # PEM: what its certificate is checked with, empty: as the system does
    enabled = models.BooleanField(default=True)
    installs = models.BooleanField(default=False)  # the panel may have it install patches (patches.install)
    asked = models.BooleanField(default=False)  # to be read at the worker's next pass
    tried_at = models.DateTimeField(null=True)
    read_at = models.DateTimeField(null=True)  # the last reading that ended
    error = models.TextField(blank=True, default="")
    unread = models.PositiveIntegerField(default=0)  # systems the last reading could not read

    @classmethod
    def current(cls):
        return cls.objects.order_by("pk").first()


class PatchState(models.Model):
    """A system registered there; instance or compute: the VM or host it is, neither when the panel does not have it."""
    system = models.PositiveIntegerField(unique=True)  # its number there
    name = models.CharField(max_length=255)
    instance = models.OneToOneField(Instance, null=True, on_delete=models.CASCADE, related_name="patch_state")
    compute = models.OneToOneField(Compute, null=True, on_delete=models.CASCADE, related_name="patch_state")
    checked_in = models.DateTimeField(null=True)
    read_at = models.DateTimeField(null=True)
    security = models.PositiveIntegerField(default=0)
    other = models.PositiveIntegerField(default=0)
    packages = models.PositiveIntegerField(default=0)
    reboot = models.BooleanField(default=False)  # it waits for a restart to use what was installed
    patches = models.JSONField(default=list)  # [{name, synopsis, kind, date, reboot}], security first, the newest first
    accepted = models.CharField(max_length=64, blank=True, default="")  # the sign an administrator acknowledged

    @property
    def host(self):
        return self.instance.compute if self.instance_id else self.compute

    @property
    def total(self):
        return self.security + self.other

    @property
    def security_names(self):
        return [patch["name"] for patch in self.patches if patch["kind"] == "security"]

    @property
    def sign(self):
        """What an acknowledgement holds for: another security patch, or a restart due, is told of again."""
        return hashlib.sha256("\n".join([str(self.reboot), *sorted(self.security_names)]).encode()).hexdigest()


class Advisory(models.Model):
    """The CVEs a security patch closes, asked for once."""
    name = models.CharField(max_length=255, unique=True)
    cves = models.JSONField(default=list)


class PatchPlan(models.Model):
    """An installation at a chosen time, once or every week (patches.plans)."""
    state = models.ForeignKey(PatchState, on_delete=models.CASCADE, related_name="plans")
    due = models.DateTimeField(db_index=True)
    weekly = models.BooleanField(default=False)
    which = models.CharField(max_length=10)
    names = models.JSONField(default=list)
    restart = models.BooleanField(default=False)
    snapshot = models.BooleanField(default=False)
    owner = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL, related_name="+")


class BeforeSnapshot(models.Model):
    """A snapshot taken before an installation; installed_at: when that went well, from which its days count."""
    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="+")
    name = models.CharField(max_length=255)
    owner = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL, related_name="+")
    installed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["instance", "name"], name="one_snapshot_before_patches")]
