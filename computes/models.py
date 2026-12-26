# Modified for Molnheim.
import os
from collections import Counter
from computes.policy import read_only
from computes.ssh import trusted_host
from vrtManager.connection import CONN_SSH
from ipaddress import ip_address

from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator, RegexValidator
from django.db import IntegrityError, transaction
from django.db.models import CASCADE, BooleanField, CharField, CheckConstraint, DateTimeField, DecimalField, ForeignKey, IntegerField, JSONField, ManyToManyField, Model, OneToOneField, PositiveIntegerField, Q, SET_NULL, UniqueConstraint
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from libvirt import libvirtError, virConnect

from computes.validators import validate_hostname, validate_login, validate_migration_address
from molnheim.sealed import SealedField
from vrtManager import util
from vrtManager.connection import connection_manager
from vrtManager.hostdetails import wvmHostDetails


# a new or renamed tag's length, so its badge stays short in a list's row; the
# column keeps 32: names made before the limit stay until renamed
TAG_LENGTH = MaxLengthValidator(12, _("A tag has at most %(limit_value)d characters"))
TAG_NAME = RegexValidator(r"^[a-z0-9][a-z0-9._-]*\Z",
                          _("A tag is letters a-z, digits, dots, dashes and underscores, and begins with a letter or digit"))


class Tag(Model):
    """A name given to VMs and hosts, kept in lower case: one name is one tag."""

    name = CharField(_("name"), max_length=32, unique=True, validators=[TAG_NAME, TAG_LENGTH])

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @staticmethod
    def counts(rows):
        """The tag list's choices for rows (VMs or hosts, their tags read):
        [(name, how many have it)], the most used first, and how many have no tag."""
        counts = Counter(tag.name for row in rows for tag in row.tags.all())
        return sorted(counts.items(), key=lambda item: (-item[1], item[0])), sum(1 for row in rows if not row.tags.all())

    @classmethod
    def named(cls, names):
        """The tags of names, those not there yet made."""
        return [cls.objects.get_or_create(name=name)[0] for name in names]


# what the panel connects to a compute with
ENDPOINT = ("hostname", "login", "type")


class Datacenter(Model):
    name = CharField(max_length=80, primary_key=True)

    @classmethod
    def names(cls, hosts=None):
        if hosts is None:
            hosts = Compute.objects.only("datacenter").prefetch_related("tags")
        return sorted({*cls.objects.values_list("name", flat=True), *Cluster.objects.values_list("datacenter", flat=True),
                       *(h.site_name for h in hosts)})


class Organization(Model):
    site = CharField(max_length=80)
    name = CharField(max_length=80)

    class Meta:
        constraints = [UniqueConstraint(fields=["site", "name"], name="unique_site_organization")]


class Cluster(Model):
    """Named placement. Existing host and job records use the full placement tuple."""
    POLICIES = (("balanced", _("Balanced")), ("memory", _("Most free memory")),
                ("cpu", _("Most free CPUs")), ("manual", _("Manual")))
    automation = JSONField(default=dict, editable=False)
    # [{name, mode, same: whether a host's VMs may go to its own side too, both, everyone, room,
    # behaviour: {field of computes.failover.BEHAVIOUR: value}, sides: [{hosts: [key]}, …]}] (computes.redundancy)
    redundancy = JSONField(default=list, editable=False)
    failover = JSONField(default=dict, editable=False)  # {group of hosts: [the groups its VMs start again in]}; one without an entry: any host (computes.failover)
    lost_after = PositiveIntegerField(default=15, editable=False)  # minutes without an answer until a host's VMs are started elsewhere (computes.rescue)
    HERE_FIRST, HERE, AWAY = "first", "here", "away"  # what is done with a VM that crashes
    CRASHES = ((HERE_FIRST, _("On its host first, then on another")), (HERE, _("On its host only")),
               (AWAY, _("On another host at once")))
    on_crash = CharField(max_length=5, choices=CRASHES, default=HERE_FIRST, editable=False)
    crash_others = BooleanField(default=False, editable=False)  # the VMs without remote restart are started again too, on their own host
    TELL, RESTART = "tell", "restart"  # what is done with a VM whose guest is frozen
    HANGS = ((TELL, _("Only tell")), (RESTART, _("Force it off and start it again")))
    on_hang = CharField(max_length=7, choices=HANGS, default=TELL, editable=False)
    failback = BooleanField(default=False, editable=False)  # the VMs of a lost host move back to it by themselves
    reserved = JSONField(default=dict, editable=False)  # {uuid: {host, need, until}}: room promised to VMs about to start (computes.spare)
    # {at, running: [uuid], down: [uuid, of those being started again], crashes: {uuid: [when it was started again]}} (computes.rescue)
    restarts = JSONField(default=dict, editable=False)
    placement_rule = CharField(max_length=12, choices=POLICIES, default="balanced", editable=False)
    is_default = BooleanField(null=True, unique=True, editable=False)
    vm_groups = JSONField(default=list, editable=False)
    datacenter = CharField(max_length=80)
    customer = CharField(max_length=80, blank=True, default="")
    name = CharField(max_length=80)

    class Meta:
        ordering = ["datacenter", "customer", "name"]
        constraints = [UniqueConstraint(fields=["datacenter", "customer", "name"], name="unique_cluster_placement")]

    @classmethod
    def default(cls):
        try:
            return cls.objects.get(is_default=True)
        except cls.DoesNotExist:
            # Empty databases (including a flush) have no migration seed.
            cluster, _ = cls.objects.update_or_create(customer="", datacenter="Default", name="Default",
                                                       defaults={"is_default": True})
            return cluster

    @classmethod
    def of(cls, host):
        """The host's own, or None."""
        return cls.objects.filter(datacenter=host.site_name, customer=host.customer, name=host.cluster).first()

    def contains(self, host):
        return (self.datacenter, self.customer, self.name) == (host.site_name, host.customer, host.cluster)

    def __str__(self):
        return " / ".join((self.customer or "Default", self.datacenter, self.name))


class ApartRule(Model):
    """Where VMs of a cluster run (computes.apart): on different hosts, as two domain controllers, or in different groups; on the same host, as an
    application and its database; or only on some hosts or groups."""

    HOSTS, GROUPS, TOGETHER, PREFER, ONLY, NEVER = "hosts", "groups", "together", "prefer", "only", "never"
    KINDS = ((HOSTS, _("On different hosts")), (GROUPS, _("On different sides")), (TOGETHER, _("Together on one host")),
             (PREFER, _("Preferably on some hosts or sides")), (ONLY, _("Only on some hosts or sides")), (NEVER, _("Never on some hosts or sides")))
    MUST, NAMED = (ONLY, NEVER), (PREFER, ONLY, NEVER)  # those refused elsewhere, and those that name hosts or groups
    cluster = ForeignKey(Cluster, on_delete=CASCADE, related_name="apart_rules")
    name = CharField(max_length=80)
    instances = ManyToManyField("instances.Instance", related_name="apart_rules")
    kind = CharField(max_length=8, choices=KINDS, default=HOSTS, editable=False)
    hosts = ManyToManyField("computes.Compute", related_name="+")  # of the kinds NAMED
    groups = JSONField(default=list, editable=False)  # also of these

    def names(self, host):
        return bool(host.host_group) and host.host_group in self.groups or any(host.pk == other.pk for other in self.hosts.all())

    def allows(self, host):
        return self.kind not in self.MUST or self.names(host) == (self.kind == self.ONLY)

    class Meta:
        ordering = ["name", "pk"]

    def __str__(self):
        return self.name


class RestartRule(Model):
    """What the VMs of a cluster with a tag do when they crash or their host is lost, where they have no answer of their own (computes.focus)."""

    cluster = ForeignKey(Cluster, on_delete=CASCADE, related_name="restart_rules")
    tag = ForeignKey("computes.Tag", on_delete=CASCADE, related_name="+")
    restart = BooleanField(null=True)  # as Instance.remote_restart; None: as the cluster's policy
    on_crash = CharField(max_length=5, blank=True, default="")

    class Meta:
        ordering = ["pk"]
        constraints = [UniqueConstraint(fields=["cluster", "tag"], name="one_restart_rule_per_tag")]


class Loss(Model):
    """A host that was lost, and what the panel did (computes.rescue). The jobs that started its VMs are found by their time."""

    compute = ForeignKey("computes.Compute", on_delete=CASCADE, related_name="losses")
    cluster = ForeignKey(Cluster, null=True, on_delete=SET_NULL, related_name="losses")
    began = DateTimeField()
    ended = DateTimeField(null=True)
    steps = JSONField(default=list)  # [[when, message]]

    class Meta:
        ordering = ["-began"]


class PowerSaving(Model):
    """The hosts of a cluster that are switched off when the quiet times of its power saving groups leave nothing on them (computes.powersave), and where it is."""

    cluster = OneToOneField(Cluster, on_delete=CASCADE, related_name="power_saving")
    enabled = BooleanField(default=True)
    owner = ForeignKey("auth.User", null=True, on_delete=SET_NULL, related_name="+")
    keep = PositiveIntegerField(default=1)  # hosts that stay on
    asleep = JSONField(default=list, editable=False)  # the hosts switched off
    step = JSONField(default=dict, editable=False)  # the host in hand, what is done to it, and the job
    status = JSONField(default=list, editable=False)
    rest_until = DateTimeField(null=True, editable=False)  # no host is switched off before
    retry_at = DateTimeField(null=True, editable=False)
    checked_at = DateTimeField(null=True, editable=False)
    watts = PositiveIntegerField(default=0)  # what a host draws, where its sensors do not tell; 0: not known
    kwh_price = DecimalField(max_digits=8, decimal_places=4, default=0)


class PowerGroup(Model):
    """VMs of a cluster with a quiet time of their own (computes.powersave): they move together then, so that hosts can be shut down, or are shut down themselves."""

    MOVE, OFF = "move", "off"
    ACTIONS = [(MOVE, _("Move together")), (OFF, _("Shut down"))]

    cluster = ForeignKey(Cluster, on_delete=CASCADE, related_name="power_groups")
    name = CharField(max_length=40)
    action = CharField(max_length=4, choices=ACTIONS, default=MOVE)
    enabled = BooleanField(default=True)
    owner = ForeignKey("auth.User", null=True, on_delete=SET_NULL, related_name="+")  # who saved it last: its jobs run as that administrator
    starts = CharField(max_length=5, default="22:00")
    ends = CharField(max_length=5, default="06:00")
    weekdays = CharField(max_length=7, default="0123456")  # Monday is 0; the day it begins on
    everyone = BooleanField(default=False)  # all VMs of the cluster that are in no other group; of MOVE alone, and one in a cluster
    removed = BooleanField(default=False, editable=False)  # deleted, once the VMs it shut down are started
    # of OFF: {"until": when the quiet time that was seen last ends, "at": when its VMs were shut down, "vms": {uuid: {"is": asked, off or starting, "tries": n, "op": its job}}}
    resting = JSONField(default=dict, editable=False)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [UniqueConstraint(fields=["cluster", "name"], condition=Q(removed=False), name="one_power_group_name")]


class HostRest(Model):
    """A time in which power saving had a host switched off (computes.powersave)."""

    compute = ForeignKey("Compute", on_delete=CASCADE, related_name="rests")
    began = DateTimeField()
    ended = DateTimeField(null=True)
    watts = PositiveIntegerField(default=0)  # what it drew before, as its own sensors told; 0: they do not


class MaintenanceRound(Model):
    """The hosts of a cluster in maintenance one after another (computes.rounds): those done so far."""

    cluster = OneToOneField(Cluster, on_delete=CASCADE, related_name="maintenance_round")
    started_at = DateTimeField(auto_now_add=True)
    done = JSONField(default=list, editable=False)
    # one that goes by itself (computes.patch_rounds): which patches, for whom, where it is and why it stopped
    automatic = BooleanField(default=False)
    which = CharField(max_length=10, default="security")
    owner = ForeignKey("auth.User", null=True, on_delete=SET_NULL, related_name="+")
    step = JSONField(default=dict, editable=False)
    stopped = JSONField(default=list, editable=False)
    tries = PositiveIntegerField(default=0)  # how often it was started or went on: new keys for its jobs


@receiver(pre_delete, sender=Cluster)
@receiver(pre_delete, sender=Organization)
@receiver(pre_delete, sender=Datacenter)
def protect_default(sender, instance, using, **kwargs):
    default = Cluster.objects.using(using).filter(is_default=True)
    if sender is Cluster:
        default = default.filter(pk=instance.pk)
    elif sender is Organization:
        default = default.filter(customer=instance.name, datacenter=instance.site)
    else:
        default = default.filter(datacenter=instance.name)
    if default.exists():
        raise ProtectedError(_("The default inventory cannot be deleted."), [instance])


class Compute(Model):
    last_connected = DateTimeField(null=True, blank=True, editable=False)
    name = CharField(_("name"), max_length=64, unique=True)
    hostname = CharField(_("hostname"), max_length=64, validators=[validate_hostname])
    login = CharField(_("login"), max_length=32, blank=True, validators=[validate_login])
    details = CharField(_("details"), max_length=64, null=True, blank=True)
    type = IntegerField(default=CONN_SSH, editable=False)
    migration_address = CharField(
        _("migration address"),
        max_length=64,
        blank=True,
        default="",
        validators=[validate_migration_address],
        help_text=_(
            "IP address or host name the other hosts send migrating VMs to; "
            "empty: the address the panel reaches the host at"
        ),
    )
    migration_tls = BooleanField(
        _("encrypt migrations (TLS)"),
        default=False,
        help_text=_(
            "A VM migrating between two hosts that both have this sends its memory and disks over TLS; "
            "each host needs QEMU's certificates in /etc/pki/qemu"
        ),
    )
    # the libvirt host's UUID (its capabilities), read when the panel first
    # reaches it: one host is one compute, and a compute's VMs stay on it
    host_uuid = CharField(max_length=36, blank=True, default="", editable=False)

    # in maintenance: no new VM and no migration comes to the host, none of its
    # VMs starts there, and Balance leaves it out; Bulk Migrate empties it, and
    # it is ready once none of its VMs runs (refuse_new_vms, refuse_start);
    # since when: the host's bulk migrations from then on are its own
    maintenance_since = DateTimeField(null=True, blank=True, editable=False)
    datacenter = CharField(max_length=80, blank=True, null=True, editable=False)
    customer = CharField(max_length=80, blank=True, default="", editable=False)
    iso_pool = CharField(max_length=255, default="iso", editable=False)
    watch_hardware = BooleanField(
        _("read its hardware over SSH"),
        default=False,
        help_text=_("Temperatures, fans, disks and power supplies, its limit for unwritten data, and the live statistics. "
                    "The panel runs fixed commands that read, and changes nothing"),
    )
    # how much written data it may keep in memory, as last read over SSH, and the setting an administrator keeps (computes.writeback)
    writeback = JSONField(null=True, editable=False)
    writeback_accepted = CharField(max_length=40, blank=True, default="", editable=False)
    # its management controller, which can switch its power (computes.bmc)
    bmc_address = CharField(_("BMC address"), max_length=64, blank=True, default="", validators=[validate_migration_address],
                            help_text=_("Of the host's management controller (IPMI). The panel asks it whether the host is on, and can switch its power off before the VMs of a lost host start elsewhere"))
    bmc_login = CharField(_("BMC login"), max_length=32, blank=True, default="", validators=[validate_login])
    bmc_password = SealedField(_("BMC password"), max_length=64, blank=True, default="")
    # since when it is off because the panel was asked to switch it off (computes.hostpower): that is no fault to tell of
    off_since = DateTimeField(null=True, blank=True, editable=False)
    bmc_seen = JSONField(default=dict, editable=False)  # {at, address, error: why it did not answer, a message, or []} (computes.bmc.look)
    # its side of a redundancy group, as computes.redundancy names it
    host_group = CharField(max_length=100, blank=True, default="", editable=False)
    # what the panel does since the host was lost: {since, off: when its power was off, tries: {uuid: [[at, target]]}, message} (computes.rescue)
    rescue = JSONField(default=dict, editable=False)
    # the VMs that fitted on no other host when that was last asked, and those an administrator accepted (computes.lost)
    loss = JSONField(default=dict, editable=False)
    loss_accepted = CharField(max_length=64, blank=True, default="", editable=False)
    # {sensor: °C} where an administrator set another limit than the sensor's own (computes.hardware.limited)
    sensor_limits = JSONField(default=dict, blank=True, editable=False)
    cluster = CharField(max_length=80, blank=True, default="", editable=False)

    @property
    def site_name(self):
        if self.datacenter is not None:
            return self.datacenter or "Default"
        return next((t.name[3:] for t in self.tags.all() if t.name.startswith("dc-") and t.name[3:]), "Default")

    @property
    def placement(self):
        return " / ".join((self.customer or "Default", self.site_name, self.cluster))

    tags = ManyToManyField(Tag, blank=True, related_name="computes", verbose_name=_("tags"))

    class Meta:
        constraints = [
            UniqueConstraint(fields=["host_uuid"], condition=~Q(host_uuid=""), name="one_compute_per_host"),
            CheckConstraint(condition=~Q(cluster=""), name="compute_has_cluster"),
        ]

    @property
    def read_only(self):
        return read_only(self.hostname)

    @property
    def maintenance(self):
        return self.maintenance_since is not None

    def _in_maintenance_now(self):
        """Read now: a page or job may hold the compute from before it went in maintenance."""
        return Compute.objects.filter(pk=self.pk, maintenance_since__isnull=False).exists()

    def shares_cluster(self, other):
        return bool(self.cluster) and self.cluster == other.cluster and self.customer == other.customer and self.site_name == other.site_name

    def require_live_peer(self, other):
        if not self.shares_cluster(other):
            raise util.OperationError(gettext_noop("Live migration requires both hosts to be in the same cluster."))

    def refuse_new_vms(self):
        """Refuses a VM made on or migrated to the host while it is in maintenance."""
        if self.read_only:
            raise util.OperationError("Read-only compute")
        if self._in_maintenance_now():
            raise util.OperationError(gettext_noop("%(compute)s is in maintenance: no new VM or migration comes to it"),
                                      compute=self.name)

    def refuse_start(self, dom=None):
        """Refuses starting or resuming a VM of the host, or its autostart, while it is in maintenance. dom: the libvirt domain about to
        start, refused too when a redundancy group that keeps room would then have none for a host's VMs on the others (computes.spare)."""
        if self.read_only:
            raise util.OperationError("Read-only compute")
        if self._in_maintenance_now():
            raise util.OperationError(gettext_noop("%(compute)s is in maintenance: its VMs cannot be started there; "
                                                   "migrate the VM to start it on another host"), compute=self.name)
        if dom is not None:
            from .spare import refuse_start

            refuse_start(self, dom)

    @property
    def migration_uri(self):
        """The native migration URI for VMs migrated to this host: its
        migration address, or else the address the panel reaches it at, so
        that the other hosts need not resolve its own name. None, libvirt's
        default (that name), for a host the panel reaches on its loopback."""
        address = self.migration_address or self.hostname
        try:
            ip = ip_address(address)
        except ValueError:
            ip = None
        if not self.migration_address and (address.lower().rstrip(".") == "localhost" or ip and ip.is_loopback):
            return None
        return f"tcp://[{address}]" if ip and ip.version == 6 else f"tcp://{address}"

    @cached_property
    def status(self):
        """True if Molnheim can connect to the host (within the connect
        timeout; a host that failed recently is not tried again at once)."""
        return isinstance(self.connection, virConnect)

    @cached_property
    def connection_error(self):
        """Why the host cannot be reached, or None."""
        return None if self.status else str(self.connection)

    @cached_property
    def connection(self):
        try:
            return connection_manager.get_connection(
                self.hostname,
                self.login,
                self.type,
            )
        except Exception as e:
            return e

    @cached_property
    def proxy(self):
        return wvmHostDetails(
            self.hostname,
            self.login,
            self.type,
        )

    # The VM list reads these when it renders, after status: a host that
    # stopped answering meanwhile gives None, not an error page.
    @cached_property
    def cpu_count(self):
        try:
            return self.proxy.host_info[2]
        except libvirtError:
            return None

    @cached_property
    def ram_size(self):
        try:
            return self.proxy.host_info[1] * 1048576  # MiB
        except libvirtError:
            return None

    @cached_property
    def ram_usage(self):
        try:
            return self.proxy.get_memory_usage()["percent"]
        except libvirtError:
            return None

    @cached_property
    def busy_vms(self):
        """The VMs, of every host, that a job works on: what is not asked of them (activity.busy_vms)."""
        from instances.activity import busy_vms

        return busy_vms()

    @cached_property
    def slow(self):
        """Whether the host is there but answers late: a job on it holds its answers up, most often. Not one that is down.
        As the connection was found: one not tried yet is not tried for this."""
        return isinstance(vars(self).get("connection"), util.HostBusy)

    @cached_property
    def held_up_by(self):
        """The job on one of the host's VMs, a backup first, that may hold its answers up; None without one."""
        from instances.activity import reservations
        from operations.claims import instance_key

        keys = [instance_key(uuid) for uuid in self.instance_set.values_list("uuid", flat=True) if uuid in self.busy_vms]
        jobs = [claim.operation for claim in reservations().filter(resource__in=keys).select_related("operation")]
        return min(jobs, key=lambda job: (job.kind != "backup.create", job.pk), default=None)

    @property
    def works_on_disks(self):
        """Whether a job works on one of the host's VMs, which may be writing to its storage."""
        return bool(self.busy_vms) and self.instance_set.filter(uuid__in=self.busy_vms).exists()

    @cached_property
    def capacity(self):
        """What the host has given its VMs (wvmHostDetails.get_capacity) and
        its vCPUs per CPU; or None when the host cannot be read. Not its
        pools: their space is measured by a refresh that scans each pool,
        too slow for pages that read every host (computes.views.host_pools)."""
        if self.status is not True:
            return None
        try:
            given = self.proxy.get_capacity(self.busy_vms)
        except libvirtError:
            return None
        given["ratio"] = given["vcpus"]["all"] / given["cpus"] if given["cpus"] else 0
        return given

    def __str__(self):
        return self.name

    def record_host(self, uuid=None):
        """Reads (unless given) and keeps the UUID of the host the compute
        reaches (host_uuid) while its connection is still the one read with;
        its UUID, or "" when it cannot be read. IntegrityError when another
        compute is that host."""
        try:
            uuid = uuid or self.proxy.host_uuid()
        except libvirtError:
            return ""
        with transaction.atomic():
            if not Compute.objects.filter(pk=self.pk, host_uuid="", **{field: getattr(self, field) for field in ENDPOINT}).update(host_uuid=uuid):
                return ""
        self.host_uuid = uuid
        return uuid

    # why a new or changed connection could not be tried (clean), for the form to tell
    unreachable = None

    def clean(self):
        """A host is one compute, and a compute's VMs stay on their host: a
        new or changed connection is tried and its host UUID read
        (host_uuid). Refused when another compute is that host, or when the
        compute has VMs and the host is not theirs, cannot be reached, or
        theirs is not known. Callers hold hosts_lock (computes.utils)."""
        before = Compute.objects.filter(pk=self.pk).values(*ENDPOINT, "host_uuid").first() if self.pk else None
        if before and all(before[field] == getattr(self, field) for field in ENDPOINT):
            return
        if self.type == CONN_SSH and os.getenv("MOLNHEIM_REQUIRE_HOST_KEY") == "1":
            validate_hostname(self.hostname)
            validate_login(self.login)
            if not trusted_host(self.hostname, self.login):
                raise ValidationError(_("Check the SSH login, authorized key and libvirt permissions.") + " " +
                                      _("Verify the host fingerprint and review known_hosts."))
        # connected anew: a connection this process still has proves no credentials (another
        # process may have seen them change)
        self.retire_connection()
        try:
            uuid = wvmHostDetails(self.hostname, self.login, self.type).host_uuid()
        except libvirtError as error:
            uuid, self.unreachable = "", str(error)
        if uuid and (other := Compute.objects.exclude(pk=self.pk).filter(host_uuid=uuid).first()):
            raise ValidationError(_("This host is already added as %(name)s"), params={"name": other.name})
        if before and self.instance_set.exists():
            if not uuid:
                raise ValidationError(_("The panel cannot reach the host to tell that its VMs are there: %(error)s"),
                                      params={"error": self.unreachable})
            try:
                recorded = before["host_uuid"] or Compute.objects.get(pk=self.pk).record_host()
            except IntegrityError:
                recorded = ""
            if not recorded:
                raise ValidationError(_("The host its VMs are on is not known yet: change the connection when "
                                        "the panel has reached the host at its current one"))
            if uuid != recorded:
                raise ValidationError(_("This is another host than the one its VMs are on: "
                                        "add it as a new host"))
        self.host_uuid = uuid

    @cached_property
    def off_text(self):
        """What a host that does not answer is told to be when the panel switched it off, or None."""
        if not self.off_since or self.status is True:
            return None
        from .powersave import resting

        return resting(self) or _("Switched off")

    def retire_connection(self):
        """Its connection as saved is not used again (connection_manager)."""
        connection_manager.retire_connection(self.hostname, self.login, self.type)

    def validate_constraints(self, exclude=None):
        # A blank cluster is allocated atomically on save, after form validation.
        if not self.cluster:
            exclude = set(exclude or ()) | {"cluster"}
        super().validate_constraints(exclude=exclude)

    def default_cluster(self):
        default = Cluster.default()
        self.datacenter, self.customer, self.cluster = default.datacenter, default.customer, default.name

    @transaction.atomic
    def save(self, *args, **kwargs):
        if not self.cluster.strip():
            self.default_cluster()
            if kwargs.get("update_fields"):
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"datacenter", "customer", "cluster"}
        elif not self.pk or not kwargs.get("update_fields") or "cluster" in kwargs["update_fields"]:
            Cluster.objects.get_or_create(datacenter=self.site_name if self.pk else self.datacenter or "Default",
                                          customer=self.customer, name=self.cluster)
        before = Compute.objects.filter(pk=self.pk).first() if self.pk else None
        changed = before and any(getattr(before, field) != getattr(self, field) for field in ENDPOINT)
        if changed:
            self.last_connected = None
        super().save(*args, **kwargs)
        if changed:
            before.retire_connection()

    def delete(self, *args, **kwargs):
        """Its VMs keep running on the host: their owners wait in tombstones,
        or follow a VM already listed on another compute. The compute is held
        exclusive, so no reconcile, VM operation or job on it runs meanwhile
        (Busy if one does); its row is locked before its VMs', as the
        reconcile does."""
        from computes.utils import forget, libvirt_compute_lock, lock_ownership

        with libvirt_compute_lock(self), transaction.atomic():
            lock_ownership()
            Compute.objects.select_for_update().filter(pk=self.pk).first()
            for inst in self.instance_set.select_for_update():
                forget(inst)
            deleted = super().delete(*args, **kwargs)
        self.retire_connection()
        return deleted
