import hashlib
from contextlib import suppress
from datetime import datetime
from datetime import timezone as dt_timezone

from computes.models import Compute
from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from libvirt import (
    VIR_DOMAIN_DISK_ERROR_NO_SPACE,
    VIR_DOMAIN_PAUSED,
    VIR_DOMAIN_PAUSED_IOERROR,
    VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL,
    VIR_DOMAIN_SNAPSHOT_LIST_INTERNAL,
    libvirtError,
)
from lxml import etree
from molnheim.sealed import SealedField, SealedJSONField
from operations import claims
from operations.models import Claim, Operation
from vrtManager.instance import PERSISTENT_XML, wvmInstance

from .states import DISK_ERRORS, REASONS


def default_flavor_cluster():
    from computes.models import Cluster
    # the id alone: migration 0027 calls this, maybe before the table has every column of the model
    pk = Cluster.objects.filter(is_default=True).order_by().values_list("pk", flat=True).first()
    return Cluster.default().pk if pk is None else pk


class Flavor(models.Model):
    cluster = models.ForeignKey("computes.Cluster", on_delete=models.CASCADE, default=default_flavor_cluster)
    label = models.CharField(_("label"), max_length=12)

    class Meta:
        unique_together = (("cluster", "label"),)
    memory = models.IntegerField(_("memory"))
    vcpu = models.IntegerField(_("vcpu"))
    disk = models.IntegerField(_("disk"))

    def __str__(self):
        return self.label


def sizes(cluster):
    """The flavors of a cluster, or while it has none of its own three common ones, which are not saved."""
    own = list(Flavor.objects.filter(cluster=cluster).order_by("id")) if cluster else []
    return own or [Flavor(label=label, vcpu=vcpu, memory=memory << 10, disk=disk) for label, vcpu, memory, disk in (
        (gettext("Small"), 1, 2, 20), (gettext("Medium"), 2, 4, 40), (gettext("Large"), 4, 8, 80))]


class InstanceManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().select_related("compute")


class Instance(models.Model):
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE)
    # libvirt takes any name its <name>.xml file can have: up to 251 bytes
    name = models.CharField(_("name"), max_length=255, db_index=True)
    uuid = models.CharField(_("uuid"), max_length=36, db_index=True)
    is_template = models.BooleanField(_("is template"), default=False)
    # not deleted nor restored over until a superuser turns it off (instances.jobs.unprotected)
    vm_group = models.CharField(max_length=80, blank=True, default="", editable=False)
    tuning_samples = models.JSONField(default=list, editable=False)
    tuning_ack = models.JSONField(default=dict, editable=False)
    protected = models.BooleanField(_("protected"), default=False)
    # whether it is redundant, started on another host when it crashes or its host is lost: True: it was added to a redundancy group, False: left out of
    # the one of its host, None: as that group says (computes.focus)
    remote_restart = models.BooleanField(null=True, editable=False)
    redundancy_group = models.CharField(max_length=12, blank=True, default="", editable=False)  # the id of the group it was added to; empty: that of its host
    pinned = models.BooleanField(default=False, editable=False)  # the panel does not move it, for balancing or maintenance
    failover_host = models.ForeignKey("computes.Compute", null=True, on_delete=models.SET_NULL, related_name="+", editable=False)  # the only one it starts again on
    on_crash = models.CharField(max_length=5, blank=True, default="", editable=False)  # Cluster.CRASHES; empty: as its cluster
    # {at, hosts: {key of a host: [why it could not start there], [] when it could}}, asked continually (computes.elsewhere)
    elsewhere = models.JSONField(default=dict, editable=False)
    created = models.DateTimeField(_("created"), auto_now_add=True)
    drbd = models.CharField(_("drbd"), max_length=24, default="None")
    tags = models.ManyToManyField("computes.Tag", blank=True, related_name="instances", verbose_name=_("tags"))
    agent_issue = models.CharField(max_length=16, default="", editable=False)
    # how full the guest's file systems are, {"asked", "read", "rows"} (note_file_systems)
    file_systems = models.JSONField(default=dict, editable=False)
    # since when it runs, and which run that is: "host:libvirt's number"; "" while it is off, "?" before it was read (note_running)
    running_since = models.DateTimeField(null=True, editable=False)
    running_id = models.CharField(max_length=40, default="?", editable=False)
    # what an administrator acknowledged of the two (tuning.review), and the [key, value] of the findings
    # nobody did: kept for the lists, which do not read each VM (note_findings)
    agent_acknowledged = models.BooleanField(default=False, editable=False)
    disk_acknowledged = models.BooleanField(default=False, editable=False)
    open_findings = models.JSONField(default=list, editable=False)
    # the day it is no longer needed, who set it, and the days left when its owners were last told (instances.expiry)
    expires = models.DateField(null=True, blank=True, editable=False)
    expires_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+", editable=False)
    expiry_told = models.IntegerField(null=True, blank=True, editable=False)
    # when its oldest snapshot was taken, as the monitor last read it, and that time once acknowledged
    oldest_snapshot = models.DateTimeField(null=True, editable=False)
    snapshots_acknowledged = models.DateTimeField(null=True, editable=False)
    disk_warning = models.TextField(blank=True, default="")
    # "state:reason" of the fault (instances.states.REASONS) last alerted; empty without one (instances.jobs.watch_faults)
    fault = models.CharField(max_length=16, blank=True, default="")
    # it runs with other settings than its saved ones, as last read (note_drift; instances.monitoring for all of them)
    config_differs = models.BooleanField(default=False, editable=False)
    # it was on or off when last read, to tell of what is not the panel's doing (instances.jobs.watch_faults); None: nobody asks
    seen_on = models.BooleanField(null=True, editable=False)

    objects = InstanceManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["compute", "uuid"], name="unique_compute_uuid")
        ]

    def __str__(self):
        return f"{self.compute}/{self.name}"

    @cached_property
    def proxy(self):
        return wvmInstance(
            self.compute.hostname,
            self.compute.login,
            self.compute.type,
            self.name,
            uuid=self.uuid,
        )

    @cached_property
    def media(self) -> list[dict]:
        """The CD-ROM drives it has now; leaving: one the next start has no more (detach_cdrom)."""
        kept = {cd["dev"] for cd in self.proxy.get_media_devices(config=True)} if self.status != 5 else None
        return [{**cd, "leaving": kept is not None and cd["dev"] not in kept} for cd in self.proxy.get_media_devices()]

    @cached_property
    def media_iso(self) -> list[str]:
        return sorted(self.proxy.get_iso_media())

    @cached_property
    def disks(self) -> list[dict]:
        return self.proxy.get_disk_devices()

    @property
    def discard_unmap(self) -> bool:
        """Whether a disk of the running definition passes the guest's trim to its image (discard unmap)."""
        return any(disk.get("discard") == "unmap" for disk in self.disks)

    @cached_property
    def info(self) -> list | None:
        """virDomainGetInfo, read once: state, max memory KiB, memory KiB, vCPUs, CPU time.
        None if the VM cannot be read (host down, VM gone): lists show it as unknown."""
        try:
            return self.proxy.instance.info()
        except libvirtError:
            return None

    @cached_property
    def state_and_reason(self) -> tuple:
        """virDomainGetState: (state, reason) of one read, as a reason means
        something only with its own state; () if the VM cannot be read."""
        try:
            return tuple(self.proxy.get_state())
        except libvirtError:
            return ()

    @cached_property
    def state_reason(self):
        """Why the VM stopped or paused, when a fault did it (states.REASONS);
        else None. The lists set it from their one read of the host."""
        return REASONS.get(self.state_and_reason)

    @cached_property
    def disk_errors(self) -> dict:
        """{target: virDomainDiskErrorCode} of a VM a disk error paused; read
        only then, as libvirt keeps the last error after a resume."""
        if self.state_and_reason != (VIR_DOMAIN_PAUSED, VIR_DOMAIN_PAUSED_IOERROR):
            return {}
        try:
            return self.proxy.get_disk_errors()
        except libvirtError:
            return {}

    @property
    def disk_error_texts(self) -> list:
        return [DISK_ERRORS[code] % {"dev": dev} for dev, code in sorted(self.disk_errors.items()) if code in DISK_ERRORS]

    @property
    def disk_full(self) -> bool:
        """A disk error came from a storage with no free space: freeing some is the way out."""
        return VIR_DOMAIN_DISK_ERROR_NO_SPACE in self.disk_errors.values()

    @cached_property
    def status(self) -> int:
        return self.proxy.get_status()

    @cached_property
    def autostart(self) -> int:
        return self.proxy.get_autostart()

    @cached_property
    def persistent(self) -> bool:
        return self.proxy.instance.isPersistent()

    @cached_property
    def bootmenu(self) -> bool:
        return self.proxy.get_bootmenu()

    @cached_property
    def boot_order(self) -> dict:
        return self.proxy.get_bootorder()

    @cached_property
    def arch(self) -> str:
        return self.proxy.get_arch()

    @cached_property
    def machine(self) -> str:
        return self.proxy.get_machine_type()

    @cached_property
    def firmware(self) -> dict:
        return self.proxy.get_loader()

    @cached_property
    def nvram(self) -> str | None:
        return self.proxy.get_nvram()

    @cached_property
    def vcpu(self) -> int:
        return self.proxy.get_vcpu()

    @cached_property
    def vcpu_range(self):
        """The vCPU counts the Resize tab offers, the VM's own maximum among them."""
        return self.proxy.get_max_cpus(at_least=self.config_vcpu)

    @cached_property
    def cur_vcpu(self):
        return self.proxy.get_cur_vcpu()

    @cached_property
    def vcpus(self):
        return self.proxy.get_vcpus()

    @cached_property
    def vcpu_cells(self) -> list[dict]:
        """One cell per vCPU up to the maximum, as the Resize tab draws them:
        its id, whether it is on, and whether it can be turned off and on
        (a VM with hot-pluggable vCPUs lists them; vCPU 0 never is)."""
        if self.vcpus:
            return [{"id": id, "on": v["enabled"] == "yes", "fixed": v["hotpluggable"] != "yes"}
                    for id, v in self.vcpus.items()]
        return [{"id": str(i), "on": i < self.cur_vcpu, "fixed": True} for i in range(self.vcpu)]

    @cached_property
    def get_uuid(self):
        return self.proxy.get_uuid()

    @cached_property
    def memory(self) -> int:
        return self.proxy.get_memory()

    @cached_property
    def cur_memory(self):
        return self.proxy.get_cur_memory()

    @cached_property
    def title(self) -> str:
        return self.proxy.get_title()

    @cached_property
    def description(self) -> str:
        return self.proxy.get_description()

    @cached_property
    def networks(self) -> list[dict]:
        return self.proxy.get_net_devices()

    @cached_property
    def config_networks(self) -> list[dict]:
        """NICs of the persistent definition, which the edit and clone forms
        change; target is the running VM's device name, if any."""
        live_targets = {net["mac"]: net.get("target", "") for net in self.networks}
        networks = self.proxy.get_net_devices(config=True)
        for net in networks:
            net["target"] = live_targets.get(net["mac"], "")
        return networks

    @cached_property
    def config_disks(self) -> list[dict]:
        """Disks of the persistent definition, which the disk list, its edit
        form and a clone use: on a running VM a pending change shows, and an
        edit does not post the live value back over it."""
        return self.proxy.get_disk_devices(config=True)

    @cached_property
    def live_iotune(self) -> dict:
        """{dev: (IOPS, MiB/s, set in the XML)} of the running definition's disks (custom_iotune): the Disks
        tab shows the next start's, the running one's too when it differs, and set_disk_limit refuses either
        when it is set in the XML."""
        return {disk["dev"]: (disk.get("iops", 0), disk.get("mibps", 0), disk.get("iotune_custom", False))
                for disk in self.disks}

    @cached_property
    def config_vcpu(self) -> int:
        """vCPUs of the persistent definition, which the CPU form changes."""
        return self.proxy.get_vcpu(config=True)

    @cached_property
    def config_cur_vcpu(self) -> int:
        return self.proxy.get_cur_vcpu(config=True)

    @cached_property
    def config_memory(self) -> int:
        """Memory (MiB) of the persistent definition, which a clone starts from."""
        return self.proxy.get_memory(config=True)

    @cached_property
    def config_cur_memory(self) -> int:
        return self.proxy.get_cur_memory(config=True)

    @cached_property
    def config_title(self) -> str:
        """Title and description of the persistent definition, which the
        options form changes."""
        return self.proxy.get_title(config=True)

    @cached_property
    def config_description(self) -> str:
        return self.proxy.get_description(config=True)

    @cached_property
    def config_media(self) -> list[dict]:
        """CD-ROMs, boot menu and boot order of the persistent definition,
        which the boot order editor changes."""
        return self.proxy.get_media_devices(config=True)

    @cached_property
    def config_bootmenu(self) -> bool:
        return self.proxy.get_bootmenu(config=True)

    @cached_property
    def config_boot_order(self) -> dict:
        return self.proxy.get_bootorder(config=True)

    @cached_property
    def config_boot_devices(self) -> list[dict]:
        """The disks, CD-ROM drives and NICs the boot order editor lists, those
        in the boot order first in their position; value is as posted, as in
        "disk:vda"."""
        order = [f"{d['dev']}:{d['target']}" for position, d in sorted(self.config_boot_order.items())]
        devices = (
            [{"value": f"disk:{d['dev']}", "name": d["dev"], "kind": _("Disk"), "source": d["image"], "icon": "device-hdd"}
             for d in self.config_disks]
            + [{"value": f"cdrom:{d['dev']}", "name": d["dev"], "kind": _("CD-ROM"), "source": d["image"], "icon": "disc"}
               for d in self.config_media]
            + [{"value": f"network:{n['mac']}", "name": n["mac"], "kind": _("NIC"), "source": n["nic"], "icon": "ethernet"}
               for n in self.config_networks]
        )
        for device in devices:
            device["checked"] = device["value"] in order
        return sorted(devices, key=lambda d: order.index(d["value"]) if d["checked"] else len(order))

    @cached_property
    def config_boot_types(self) -> str:
        """The device types the VM boots by, in turn ("disk, cdrom"), when its
        order names types rather than devices; "" otherwise."""
        if any(d["checked"] for d in self.config_boot_devices):
            return ""
        return ", ".join(b["target"] for position, b in sorted(self.config_boot_order.items()))

    @cached_property
    def config_video_model(self) -> str | None:
        """Video model and console settings of the persistent definition,
        which their forms change."""
        return self.proxy.get_video_model(config=True)

    @cached_property
    def config_console_type(self) -> str | None:
        return self.proxy.get_console_type(config=True)

    @cached_property
    def config_console_listener_address(self) -> str:
        return self.proxy.get_console_listener_addr(config=True)

    @cached_property
    def config_console_passwd(self):
        return self.proxy.get_console_passwd(config=True)

    @cached_property
    def config_console_keymap(self) -> str:
        return self.proxy.get_console_keymap(config=True)

    @cached_property
    def telnet_port(self):
        return self.proxy.get_telnet_port()

    @cached_property
    def console_type(self) -> str | None:
        return self.proxy.get_console_type()

    @cached_property
    def console_port(self) -> str | None:
        return self.proxy.get_console_port()

    @cached_property
    def console_keymap(self) -> str:
        return self.proxy.get_console_keymap()

    @cached_property
    def console_listener_address(self) -> str:
        return self.proxy.get_console_listener_addr()

    @cached_property
    def guest_agent(self):
        return False if self.proxy.get_guest_agent() is None else True

    @cached_property
    def config_guest_agent(self) -> bool:
        """Whether the next start has the agent channel; the agent form shows it."""
        return self.proxy.get_guest_agent(config=True) is not None

    @cached_property
    def config_vcpu_hotplug(self) -> bool:
        """Whether the next start has hotpluggable vCPUs; the hot plug form shows it."""
        return any(vcpu["hotpluggable"] == "yes" for vcpu in self.proxy.get_vcpus(config=True).values())

    @cached_property
    def config_rng(self) -> str | None:
        return self.proxy.get_rng()

    @cached_property
    def config_tpm(self) -> str | None:
        return self.proxy.get_tpm()

    @cached_property
    def config_on_crash(self) -> str:
        return self.proxy.get_on_crash()

    @cached_property
    def config_crash_devices(self) -> bool:
        return self.proxy.has_crash_devices()

    @cached_property
    def guest_agent_ready(self) -> bool:
        return self.proxy.is_agent_ready()

    @cached_property
    def video_model(self) -> str | None:
        return self.proxy.get_video_model()

    @cached_property
    def video_models(self):
        return self.proxy.get_video_models(self.arch, self.machine)

    @cached_property
    def snapshot_count(self):
        return self.proxy.instance.snapshotNum(0)

    def _snapshots(self, flag):
        external = flag == VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL
        return sorted(({**snap, "external": external} for snap in self.proxy.get_snapshot(flag)),
                      reverse=True, key=lambda k: k["date"])

    @cached_property
    def snapshots(self) -> list[dict]:
        """Both kinds, the newest first; "external" tells them apart."""
        return sorted(self.internal_snapshots + self.external_snapshots, reverse=True, key=lambda k: k["date"])

    @cached_property
    def newer_than_current_snapshot(self) -> bool:
        """Snapshots newer than the one reverted to: an external snapshot waits until they are deleted."""
        return any(snap["current"] and snap["children"] for snap in self.external_snapshots)

    @cached_property
    def internal_snapshots(self) -> list[dict]:
        return self._snapshots(VIR_DOMAIN_SNAPSHOT_LIST_INTERNAL)

    @cached_property
    def external_snapshots(self) -> list[dict]:
        return self._snapshots(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL)

    @cached_property
    def snapshot_jobs(self) -> list[dict]:
        # only for the page; create, revert and delete query the jobs again and refuse if that fails
        try:
            return self.proxy.get_snapshot_jobs()
        except libvirtError:
            return []

    @cached_property
    def held_by_job(self) -> bool:
        # a queued job has no libvirt block job yet; a job's claim still holds the VM
        return Claim.objects.filter(resource=claims.instance_key(self.uuid), operation__isnull=False).exists()

    @cached_property
    def snapshot_warning(self):
        from vrtManager.instance.snapshots import snapshot_warning
        try:
            return snapshot_warning(self.proxy._XMLDesc(0))
        except libvirtError:
            return _("Could not verify the VM disks for external snapshots.")

    @cached_property
    def snapshot_fixed_next_start(self):
        """Whether what snapshot_warning tells of the running VM is gone from its next start."""
        from vrtManager.instance.snapshots import snapshot_warning
        return bool(self.snapshot_warning) and not snapshot_warning(self.inst_xml)

    @cached_property
    def config_drift(self):
        """What its next start changes of the running VM (vrtManager.instance.drift), as [{key, label, now, next}];
        None when its host does not tell."""
        from .drift import told
        return None if self.drift_rows is None else told(self.drift_rows)

    @cached_property
    def drift_seen(self):
        """What the page shows of config_drift: saving the running settings needs it to be the same still."""
        from .drift import seen
        return seen(self.drift_rows)

    @cached_property
    def drift_rows(self):
        from vrtManager.instance.drift import is_running
        from .drift import live_drift
        try:
            running = self.proxy._XMLDesc(0)
            return live_drift(running, self.inst_xml) if is_running(running) else []
        except libvirtError:
            return None

    def runs_as_saved(self):
        """It was just started: with its saved settings."""
        Instance.objects.filter(pk=self.pk, uuid=self.uuid).update(config_differs=False)

    @staticmethod
    def agent_problem(xml):
        root = etree.fromstring(xml)
        if root.get("id") is None:
            return ""
        target = root.find("./devices/channel/target[@name='org.qemu.guest_agent.0']")
        if target is None:
            return "missing"
        return "disconnected" if target.get("state") != "connected" else ""

    def note_warnings(self, xml):
        from vrtManager.instance.snapshots import snapshot_warning

        warning, agent = snapshot_warning(xml), self.agent_problem(xml)
        if (warning, agent) != (self.disk_warning, self.agent_issue):
            Instance.objects.filter(pk=self.pk, uuid=self.uuid, compute_id=self.compute_id).update(
                disk_warning=warning, agent_issue=agent)
            self.disk_warning, self.agent_issue = warning, agent

    # the finding that tells of each agent_issue (rules.BUILTIN)
    AGENT_FINDINGS = {"missing": ("guest-agent", "—"), "disconnected": ("agent-offline", "disconnected")}

    @property
    def agent_signature(self):
        from .tuning import signature

        return signature(self, *self.AGENT_FINDINGS[self.agent_issue]) if self.agent_issue else ""

    def note_findings(self, saved):
        """Keeps which findings of the saved settings are open; after note_warnings."""
        from . import rules
        from .tuning import signature

        rows = rules.check(rules.Facts(self, saved), [rule for rule in rules.active() if rule.on_vm])
        found = [rules.kept(row) for row in rows if self.tuning_ack.get(row.key) != signature(self, row.key, row.value)]
        snapshot = [row.key for row in rows if row.key.startswith("snapshot-")]
        agent = self.AGENT_FINDINGS.get(self.agent_issue)
        now = {"open_findings": found,
               "disk_acknowledged": bool(snapshot) and not any(row[0] in snapshot for row in found),
               "agent_acknowledged": bool(agent) and self.tuning_ack.get(agent[0]) == self.agent_signature}
        if any(getattr(self, name) != value for name, value in now.items()):
            known = {row[0] for row in self.open_findings}
            changed = Instance.objects.filter(pk=self.pk, uuid=self.uuid, compute_id=self.compute_id).exclude(open_findings=found).update(**now)
            if changed:  # by this reading, not by another at the same time
                self._tell_findings([row for row in rows if row.key not in known and [row.key, row.value] in [kept[:2] for kept in found]],
                                    known - {row.key for row in rows})
            Instance.objects.filter(pk=self.pk, uuid=self.uuid, compute_id=self.compute_id).update(**now)
            for name, value in now.items():
                setattr(self, name, value)

    def _tell_findings(self, new, gone):
        """Tells the notification targets of what the Health page's rules found since the last reading, and of a shortage
        that is over."""
        from operations.alerts import alert, wanted
        from operations.events import EVENTS
        from operations.utils import say

        from . import rules

        if not (new or gone) or not wanted("vm.usage", "vm.finding"):
            return
        vm = Instance.objects.select_related("compute").get(pk=self.pk)
        about = {"vm": vm, "path": f"/instances/{vm.pk}/"}
        for row in new:
            event = "vm.usage" if row.rule.page == rules.RESOURCES else "vm.finding"
            alert(say("%(vm)s: %(title)s", vm=vm.name, title=row.title), say("%(message)s", message=row.text), event=event,
                  level="warning" if row.rule.level == "warning" else EVENTS["vm.finding"].level, **about)
        for rule in rules.active():
            if rule.page == rules.RESOURCES and (rule.kind in gone or rule.each != "vm" and any(key.startswith(f"{rule.kind}-") for key in gone)):
                alert(say("%(vm)s: %(title)s", vm=vm.name, title=str(rule.name)), say("%(vm)s", vm=vm.name), event="vm.usage", resolved=True, **about)

    # file systems that are full as they are, or hold nothing of their own
    READ_ONLY = {"iso9660", "squashfs", "udf", "erofs", "cdfs", "overlay", "tmpfs", "devtmpfs"}

    def note_file_systems(self, domain, now):
        """Keeps how full the guest's file systems are, as its agent tells; once an hour. Returns whether the agent was asked."""
        from vrtManager.instance import filesystems_of

        before = self.file_systems
        if self.agent_issue or now - before.get("asked", 0) < 3300:
            return False
        found = {**before, "asked": now}
        try:
            rows = {}
            for row in filesystems_of(domain, timeout=3):
                name, same = row["mountpoint"], (row["type"], row["used"], row["total"])
                # the subvolumes of one file system are one; Windows' hidden partitions have no place in the guest
                if row["type"].lower() in self.READ_ONLY or "/" not in name and ":" not in name:
                    continue
                if same not in rows or len(name) < len(rows[same]["mountpoint"]):
                    rows[same] = row
            found.update(read=now, rows=sorted(rows.values(), key=lambda row: row["mountpoint"])[:64])
        except (libvirtError, KeyError, TypeError, ValueError):
            if now - before.get("read", 0) > 86400:
                found["rows"] = []
        self.file_systems = found
        Instance.objects.filter(pk=self.pk, uuid=self.uuid).update(file_systems=found)
        return True

    @property
    def guest_file_systems(self):
        """Those of a Linux guest, as its agent last told, each with percent: what can be enlarged from here (instances.grow)."""
        return [{**row, "percent": round(100 * row["used"] / row["total"])} for row in self.file_systems.get("rows", [])
                if row["mountpoint"].startswith("/") and row["type"].lower() in ("ext2", "ext3", "ext4", "xfs", "btrfs")]

    def note_running(self, host, number, started, now):
        """Keeps since when the VM runs. number: libvirt's of it there, another at each start and below 1 while it is off; started: when its
        QEMU started, where the host tells. A migration goes on with the time; one first seen running, with none told, has none."""
        place = f"{host.pk}:{number}" if number > 0 else ""
        if place == self.running_id and (not place or self.running_since or not started):
            return
        since = None
        if place:
            told = started and datetime.fromtimestamp(started, tz=dt_timezone.utc)
            moved = self.running_id not in ("", "?") and not self.running_id.startswith(f"{host.pk}:")
            since = self.running_since if moved and self.running_since else told or (None if self.running_id == "?" else now)
        self.running_id, self.running_since = place, since
        Instance.objects.filter(pk=self.pk, uuid=self.uuid).update(running_id=place, running_since=since)

    @cached_property
    def runs_since(self):
        """Since when it runs, unless it was started or moved after the monitor's last reading."""
        try:
            return self.running_since if self.running_since and self.running_id == f"{self.compute_id}:{self.proxy.instance.ID()}" else None
        except libvirtError:
            return None

    def note_drift(self):
        """Keeps what config_drift says for the inventory, which does not read each VM, and the saved settings if new."""
        with suppress(libvirtError):
            SavedConfig.note(self, self.inst_xml)
        if self.config_drift is not None and self.config_differs != bool(self.config_drift):
            self.config_differs = bool(self.config_drift)
            Instance.objects.filter(pk=self.pk, uuid=self.uuid).update(config_differs=self.config_differs)

    @cached_property
    def inst_xml(self):
        # the definition for the next start, which is the current one while the VM is off
        return self.proxy._XMLDesc(PERSISTENT_XML)

    @cached_property
    def has_managed_save_image(self):
        return self.proxy.get_managed_save_image()

    @cached_property
    def console_passwd(self):
        return self.proxy.get_console_passwd()

    @cached_property
    def cache_modes(self):
        return sorted(self.proxy.get_cache_modes().items())

    @cached_property
    def io_modes(self):
        return sorted(self.proxy.get_io_modes().items())

    @cached_property
    def discard_modes(self):
        return sorted(self.proxy.get_discard_modes().items())

    @cached_property
    def detect_zeroes_modes(self):
        return sorted(self.proxy.get_detect_zeroes_modes().items())

    @cached_property
    def formats(self):
        return self.proxy.get_image_formats()


class InstanceTombstone(models.Model):
    """Ownership, tags, protection, schedules and backups of a VM that disappeared from its compute.

    Kept for INSTANCE_OWNERSHIP_RETENTION_DAYS so that they come back
    when the same UUID shows up again, on this or another compute.
    """

    uuid = models.CharField(max_length=36, db_index=True)
    name = models.CharField(max_length=255)
    host = models.CharField(max_length=64, blank=True)  # the compute's name: the compute may be deleted
    is_template = models.BooleanField(default=False)
    protected = models.BooleanField(default=False)
    remote_restart = models.BooleanField(null=True, editable=False)
    redundancy_group = models.CharField(max_length=12, blank=True, default="", editable=False)
    pinned = models.BooleanField(default=False, editable=False)
    failover_host = models.ForeignKey("computes.Compute", null=True, on_delete=models.SET_NULL, related_name="+", editable=False)
    on_crash = models.CharField(max_length=5, blank=True, default="", editable=False)
    owners = models.JSONField(default=list)  # [{"user": id, "is_change": .., "is_delete": .., "is_vnc": ..}]
    groups = models.JSONField(default=list)  # the ids of the groups it was chosen for (accounts.GroupInventory)
    tags = models.JSONField(default=list)  # the names: a tag deleted meanwhile is not given back
    policies = models.JSONField(default=list)  # the ids of the schedules that chose it: one deleted is not
    backups = models.JSONField(default=list)  # the ids of its backups: not a copy's under the same UUID
    removed = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return "%s (%s)" % (self.name, self.uuid)

    def keeps_anything(self):
        return bool(self.owners or self.groups or self.is_template or self.protected or self.remote_restart is not None or self.pinned or self.failover_host_id or self.on_crash or self.tags or self.policies or self.backups)


class PermissionSet(models.Model):
    """
    Dummy model for holding set of permissions we need to be automatically added by Django
    """

    class Meta:
        default_permissions = ()
        permissions = [
            ("clone_instances", "Can clone instances"),
            ("passwordless_console", _("Can access console without password")),
            ("view_instances", "Can view instances"),
            ("snapshot_instances", "Can snapshot instances"),
            ("backup_instances", "Can back up instances"),
            ("details_instances", "Can see instance details and statistics"),
            ("power_instances", "Can start and stop instances"),
            ("console_instances", "Can open instance consoles"),
            ("media_instances", "Can mount ISO images"),
            ("change_instances", "Can edit instance settings and resources"),
            ("console_settings", "Can change console settings"),
            ("delete_instances", "Can delete instances"),
            ("edit_templates", "Can edit templates"),
            ("hardware_instances", "Can add and remove disks and network cards"),
            ("create_instances", "Can create instances"),
        ]

        managed = False


class HostSample(models.Model):
    archived = models.BooleanField(default=False)
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE)
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    online = models.BooleanField()
    cpu = models.PositiveSmallIntegerField(null=True)
    memory = models.PositiveSmallIntegerField(null=True)
    storage = models.PositiveSmallIntegerField(null=True)  # space used in the fullest active pool, %
    disk_io = models.FloatField(null=True)  # what its VMs read and write together, MB/s
    disk_iops = models.FloatField(null=True)  # and in how many requests a second
    disk_ms = models.FloatField(null=True)  # how long the storage took for one
    # how large the host is: what the levels of the dashboard weigh cpu and memory by
    cores = models.PositiveIntegerField(null=True)
    ram = models.BigIntegerField(null=True)  # bytes
    warnings = models.JSONField(default=list)
    hardware = models.JSONField(default=dict)
    temperature = models.FloatField(null=True)
    answer_ms = models.FloatField(null=True)  # how long a small question to its libvirt takes (computes.speed)
    lookup_ms = models.FloatField(null=True)  # and how long it takes itself to look up its own name

    class Meta:
        indexes = [
            models.Index(fields=["compute", "-at"], name="host_sample_recent"),
            models.Index(fields=["archived", "at"], name="host_sample_retention"),
        ]


class VMSample(models.Model):
    """What a VM used, averaged since the reading before: one per five minutes for a week, per hour for
    60 days and per day for a year (usage.retain)."""
    RAW, HOURLY, DAILY = 0, 1, 2

    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="usage_samples")
    at = models.DateTimeField()
    level = models.PositiveSmallIntegerField(default=RAW)
    cpu = models.FloatField(null=True)  # % of its vCPUs
    memory = models.FloatField(null=True)  # % of its RAM used, as the guest reports it
    held = models.FloatField(null=True)  # % of its RAM the host holds for it: what is shown of a guest that reports none
    disk_io = models.FloatField(null=True)  # MB/s, read and written
    network = models.FloatField(null=True)  # Mbit/s, in and out
    disk_ms = models.FloatField(null=True)  # how long its storage took for a request
    disk_bytes = models.BigIntegerField(null=True)  # what its disks take on their storage

    class Meta:
        indexes = [models.Index(fields=["instance", "at"], name="vm_sample_series"),
                   models.Index(fields=["level", "at"], name="vm_sample_retention")]


class SentSummary(models.Model):
    """The mornings a weekly summary was sent (instances.summary): once each."""
    day = models.DateField(unique=True)


class HealthRule(models.Model):
    """A rule of the Health page (instances.rules): what an administrator changed of a built-in one, or their own."""
    builtin = models.CharField(max_length=40, blank=True, default="", editable=False)  # its slug; empty: their own
    enabled = models.BooleanField(default=True)
    removed = models.BooleanField(default=False)  # a built-in one, which can be put back
    changes = models.JSONField(default=dict)  # rules.KEPT, of an own rule also each and page
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["builtin"], condition=~models.Q(builtin=""), name="one_row_a_built_in_rule")]


class PoolSample(models.Model):
    """A storage pool's space on a day, as last read that day."""
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE)
    name = models.CharField(max_length=255)
    day = models.DateField()
    capacity = models.BigIntegerField()
    used = models.BigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["compute", "name", "day"], name="one_pool_sample_a_day")]


class LostStart(models.Model):
    """A VM started on another host after its own was lost (computes.lost): its old copy there is to go."""
    uuid = models.CharField(max_length=36)
    name = models.CharField(max_length=255)
    source = models.ForeignKey(Compute, on_delete=models.CASCADE, related_name="+")
    target = models.ForeignKey(Compute, on_delete=models.SET_NULL, null=True, related_name="+")
    at = models.DateTimeField(auto_now_add=True)
    username = models.CharField(max_length=150, blank=True, default="")
    twice = models.BooleanField(default=False)  # it was seen running on both
    cleared_at = models.DateTimeField(null=True)


class HostAlarm(models.Model):
    """One incident per condition until a successful reading clears it."""
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE)
    condition = models.CharField(max_length=80)
    detail = models.CharField(max_length=255)
    opened_at = models.DateTimeField(auto_now_add=True)
    observed_at = models.DateTimeField()
    acknowledged_by = models.ForeignKey("auth.User", null=True, on_delete=models.SET_NULL)
    acknowledged_at = models.DateTimeField(null=True)
    resolved_at = models.DateTimeField(null=True, db_index=True)

    @property
    def category(self):
        return self.condition.partition(":")[0]

    class Meta:
        constraints = [models.UniqueConstraint(fields=["compute", "condition"],
                                               condition=models.Q(resolved_at__isnull=True),
                                               name="open_alarm_per_condition")]


class MonitorEvent(models.Model):
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    subject = models.CharField(max_length=255)
    detail = models.CharField(max_length=255)
    warning = models.BooleanField(default=False)


class VMProfile(models.Model):
    instance = models.OneToOneField(Instance, on_delete=models.CASCADE)
    notes = models.TextField(blank=True)
    cloud = models.TextField(blank=True)
    keep = models.PositiveSmallIntegerField(default=0)
    baseline = models.JSONField(default=dict)
    defaults = models.JSONField(default=dict)  # of a template: what a VM made from it gets (instances.setup)


class CloudTemplate(models.Model):
    """Cloud-init user-data to set new VMs up with, kept under Administration (instances.cloudinit)."""

    name = models.CharField(_("name"), max_length=64, unique=True)
    description = models.CharField(_("description"), max_length=200, blank=True)
    data = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=150, blank=True, default="", editable=False)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class SavedConfig(models.Model):
    """The saved settings of a VM as they were, to compare and roll back (instances.views.history). Noted when a
    page or a job has read them and by the monitor, so also what changed outside the panel. Without passwords."""
    KEPT = 50

    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="saved_configs")
    at = models.DateTimeField(default=timezone.now, editable=False)
    xml = models.TextField(editable=False)
    digest = models.CharField(max_length=64, editable=False)
    # what the panel did last on the VM before: its words and user, empty when it did nothing
    cause = models.CharField(max_length=255, blank=True, default="", editable=False)
    username = models.CharField(max_length=150, blank=True, default="", editable=False)

    class Meta:
        ordering = ["-pk"]

    @staticmethod
    def clean_xml(xml):
        tree = etree.fromstring(xml)
        for node in tree.xpath("devices/graphics"):
            for name in ("passwd", "passwdValidTo"):
                node.attrib.pop(name, None)
        return etree.tostring(tree).decode()

    @classmethod
    def note(cls, vm, xml, last=None):
        """Keeps the definition if it is another than the last kept; last: that one's digest, read already."""
        from operations.jobs import action_of

        xml = cls.clean_xml(xml)
        digest = hashlib.sha256(xml.encode()).hexdigest()
        if last == digest:
            return
        newest = cls.objects.filter(instance=vm).only("digest", "at").first()
        if newest and newest.digest == digest:
            return
        cause, username = "", ""
        if newest:
            op = Operation.objects.filter(resource=claims.instance_key(vm.uuid), state=Operation.SUCCEEDED,
                                          finished_at__gte=newest.at).order_by("-finished_at").first()
            if op:
                cause, username = action_of(op), op.username
        if not Instance.objects.filter(pk=vm.pk).exists():  # deleted meanwhile
            return
        cls.objects.create(instance_id=vm.pk, xml=xml, digest=digest, cause=str(cause)[:255], username=username)
        kept = cls.objects.filter(instance=vm).values_list("pk", flat=True)[:cls.KEPT]
        cls.objects.filter(instance=vm).exclude(pk__in=list(kept)).delete()


class PowerSchedule(models.Model):
    instance = models.ForeignKey(Instance, on_delete=models.CASCADE)
    owner = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True)  # who made it: its jobs are the panel's own
    action = models.CharField(max_length=12)
    due = models.DateTimeField(db_index=True)
    daily = models.BooleanField(default=False)
    at = models.TimeField(null=True)  # of a daily one, in the panel's time zone: it stays when the clocks change
    uuid = models.CharField(max_length=36)


class SnapshotPolicy(models.Model):
    """External snapshots of the chosen VMs, or of those with a tag, on the chosen days; the newest of each VM's
    are kept (instances.snapshot_schedule). Its jobs are the panel's own; owner is who saved it last."""

    name = models.CharField(max_length=64, unique=True)
    instances = models.ManyToManyField(Instance, blank=True, related_name="snapshot_policies")
    tag = models.ForeignKey("computes.Tag", on_delete=models.PROTECT, null=True, blank=True, related_name="snapshot_policies")
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE, null=True, blank=True, related_name="snapshot_policies")
    vm_groups = models.JSONField(default=list, blank=True)  # [[cluster's key, path]]: VM groups of the inventory, with those inside them
    time = models.TimeField()  # in the panel's time zone
    weekdays = models.CharField(max_length=7, default="0123456")  # Monday is 0
    keep = models.PositiveSmallIntegerField(default=3)
    enabled = models.BooleanField(default=True)
    owner = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    def vms(self):
        from .chosen import scope_of, vms_of

        found = self.instances.filter(is_template=False) if scope_of(self) == "instances" else vms_of(self)
        return found.select_related("compute").order_by("name")


class SnapshotRun(models.Model):
    """A schedule's snapshot of one VM on one day."""

    SUBMITTED, TAKEN, FAILED, SKIPPED, DELETED = "submitted", "taken", "failed", "skipped", "deleted"
    LABELS = {SUBMITTED: _("Running"), TAKEN: _("Kept"), FAILED: _("Failed"), SKIPPED: _("Skipped"), DELETED: _("Deleted")}

    policy = models.ForeignKey(SnapshotPolicy, on_delete=models.CASCADE, related_name="runs")
    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="snapshot_runs")
    day = models.DateField()
    name = models.CharField(max_length=128)
    state = models.CharField(max_length=12)
    note = models.JSONField(default=list)
    operation = models.ForeignKey("operations.Operation", on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["policy", "instance", "day"], name="one_snapshot_run_per_day")]

    @property
    def label(self):
        return self.LABELS[self.state]


class BinnedVM(models.Model):
    """A deleted VM whose disks stay for some days, to put it back (instances.wastebasket)."""
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE, related_name="binned")
    uuid = models.CharField(max_length=36)
    name = models.CharField(max_length=255)
    xml = SealedField(max_length=1 << 24)  # with its console's password
    snapshots = models.JSONField(default=list)  # [[name, XML, whether it is the current one]], a parent before its children
    files = models.JSONField(default=list)  # what goes with it, those that build on others first
    size = models.BigIntegerField(default=0)  # bytes those take
    vcpus = models.PositiveIntegerField(default=1)
    memory = models.BigIntegerField(default=0)  # MiB
    disk = models.PositiveIntegerField(default=0)  # GiB, as a quota counts
    autostart = models.BooleanField(default=False)
    note = models.JSONField(default=dict)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    username = models.CharField(max_length=150, blank=True, default="")
    at = models.DateTimeField()
    until = models.DateTimeField(db_index=True)
    ready = models.BooleanField(default=False)  # its host has it no more

    class Meta:
        constraints = [models.UniqueConstraint(fields=["compute", "uuid"], name="one_binned_vm")]


class Snooze(models.Model):
    """A finding of the Health page hidden until a time, and why (instances.snooze)."""
    kind = models.CharField(max_length=16)  # of attention.KINDS, or "finding" of a VM's rules
    key = models.CharField(max_length=255)
    title = models.CharField(max_length=255, blank=True, default="")
    until = models.DateTimeField(db_index=True)
    note = models.CharField(max_length=300, blank=True, default="")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "key"], name="one_snooze_a_finding")]


class HostTraffic(models.Model):
    """What a host's network ports moved on a day (instances.traffic): the mean, the busiest reading and what they can carry, in Mbit/s."""
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE, related_name="traffic")
    port = models.CharField(max_length=64)
    day = models.DateField()
    mean = models.FloatField(default=0)
    peak = models.FloatField(default=0)
    readings = models.PositiveIntegerField(default=0)
    speed = models.PositiveIntegerField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["compute", "port", "day"], name="one_port_traffic_a_day")]


class UsageDay(models.Model):
    """What a VM was given on a day (instances.usage_report), kept after the VM is deleted."""
    day = models.DateField(db_index=True)
    uuid = models.CharField(max_length=36)
    name = models.CharField(max_length=255)
    customer = models.CharField(max_length=80, blank=True, default="")
    site = models.CharField(max_length=80, blank=True, default="")
    cluster = models.CharField(max_length=80, blank=True, default="")
    vcpus = models.PositiveIntegerField(default=0)
    memory = models.BigIntegerField(default=0)  # MiB
    disk = models.BigIntegerField(default=0)  # bytes its disks take on their storage
    backup = models.BigIntegerField(default=0)  # and its backups in their targets
    hours = models.PositiveSmallIntegerField(default=0)  # of the day in which it ran

    class Meta:
        constraints = [models.UniqueConstraint(fields=["day", "uuid"], name="one_usage_a_vm_and_day")]


class UsagePrice(models.Model):
    """What a month of each costs; one row (pk 1)."""
    currency = models.CharField(max_length=8, blank=True, default="")
    vcpus = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    memory = models.DecimalField(max_digits=12, decimal_places=4, default=0)  # a GiB
    disk = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    backup = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    running_only = models.BooleanField(default=False)  # processors and memory count only in the hours the VM ran
    mail_to = models.CharField(max_length=1000, blank=True, default="")  # who gets last month's report, separated by commas
    mailed = models.DateField(null=True, editable=False)  # the first day of the month sent last
    mail_error = models.CharField(max_length=300, blank=True, default="", editable=False)


class ServiceCheck(models.Model):
    """A service in a VM that the panel tries itself (instances.services): a web page, a port, or a TLS certificate."""
    KINDS = [("http", _("Web page")), ("tcp", _("Port")), ("tls", _("Certificate"))]
    WAITING, OK, SOON, DOWN, OFF = "", "ok", "soon", "down", "off"

    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="service_checks")
    name = models.CharField(max_length=80)
    kind = models.CharField(max_length=4, choices=KINDS, default="http")
    url = models.CharField(max_length=500, blank=True, default="")
    host = models.CharField(max_length=253, blank=True, default="")
    port = models.PositiveIntegerField(null=True, blank=True)
    contains = models.CharField(max_length=200, blank=True, default="")  # text the page must have
    verify = models.BooleanField(default=True)  # the certificate must be a trusted one of the name
    warn_days = models.PositiveSmallIntegerField(default=14)  # before the certificate ends
    every = models.PositiveSmallIntegerField(default=5)  # minutes
    tries = models.PositiveSmallIntegerField(default=2)  # failures in a row before it is told
    enabled = models.BooleanField(default=True)
    # as last tried
    state = models.CharField(max_length=4, blank=True, default="", editable=False)
    since = models.DateTimeField(null=True, editable=False)
    tried_at = models.DateTimeField(null=True, editable=False)
    failures = models.PositiveIntegerField(default=0, editable=False)
    said = models.JSONField(default=list, editable=False)  # why it failed (operations.utils.say)
    took = models.PositiveIntegerField(null=True, editable=False)  # ms
    ends = models.DateTimeField(null=True, editable=False)  # the certificate

    class Meta:
        ordering = ["name", "pk"]


class ServiceDay(models.Model):
    """How often a service answered on a day."""
    check_of = models.ForeignKey(ServiceCheck, on_delete=models.CASCADE, related_name="days")
    day = models.DateField()
    tried = models.PositiveIntegerField(default=0)
    answered = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["check_of", "day"], name="one_service_day")]


class RestartCopy(models.Model):
    """The files of a VM's host that it needs to start on another one (instances.restart_copy)."""
    instance = models.OneToOneField(Instance, on_delete=models.CASCADE, related_name="restart_copy")
    files = SealedJSONField(default=dict, editable=False)  # nvram, nvram_sum, tpm {name: contents}: compressed, base64
    at = models.DateTimeField(null=True, editable=False)  # all of it was the same on the host
    tried_at = models.DateTimeField(default=timezone.now, editable=False)
    error = models.JSONField(default=list, editable=False)  # operations.utils.say
