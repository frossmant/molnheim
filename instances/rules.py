"""The Health page's rules: what is wrong with a VM, told of its saved settings, its use and what the panel knows
of it, and the change that mends it. A rule is a list of conditions on FIELDS and one of ACTIONS. Those of the
panel are BUILTIN; a HealthRule row keeps what an administrator changed of one, or a rule of their own."""
import dataclasses
import re
import time
from datetime import timedelta
from functools import cached_property

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext_lazy
from lxml import etree

from vrtManager.util import is_loopback

CONFIGURATION, RESOURCES = "configuration", "resources"
LEVELS = {"warning": gettext_lazy("Warning"), "recommendation": gettext_lazy("Recommendation")}
PAGES = {CONFIGURATION: gettext_lazy("VM configuration"), RESOURCES: gettext_lazy("VM resources")}
EACH = {"vm": gettext_lazy("The virtual machine"), "disk": gettext_lazy("Each disk"), "drive": gettext_lazy("Each CD-ROM and floppy drive"),
        "filesystem": gettext_lazy("Each file system in the guest"), "nic": gettext_lazy("Each network card"), "video": gettext_lazy("Each display adapter")}
SHARED_PORT = "Shared Open vSwitch interface ID "
EMULATED_CARDS = ["e1000", "e1000e", "rtl8139", "ne2k_pci"]
LINUX = re.compile(r"//(?!.*(bsd|microsoft|apple|haiku|solaris|omnios|illumos|novell))", re.I)
SAMPLES = 4  # the readings pressure is told of


def parse(xml):
    return etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))


class Facts:
    """What the conditions ask of a VM, each read once and only when a rule asks. vm: None for a definition alone."""

    def __init__(self, vm, xml=None):
        self.vm = vm
        self.xml = xml

    @cached_property
    def root(self):
        return parse(self.vm.inst_xml if self.xml is None else self.xml)

    def items(self, each):
        """[(name, element)] of what a rule looks at: a disk by its device, a card by its MAC address."""
        if each == "vm":
            return [("", None)]
        if each == "filesystem":
            return [(row["mountpoint"], row) for row in self.vm.file_systems.get("rows", [])] if self.vm else []
        if each == "nic":
            return [(nic.find("mac").get("address") if nic.find("mac") is not None else "", nic) for nic in self.root.findall("devices/interface")]
        if each == "video":
            return [("", video) for video in self.root.findall("devices/video")]
        kinds = ("cdrom", "floppy") if each == "drive" else ("disk", "lun")
        return [(disk.find("target").get("dev", ""), disk) for disk in self.root.findall("devices/disk")
                if disk.get("device", "disk") in kinds and disk.find("target") is not None]

    @cached_property
    def os(self):
        ids = " ".join(self.root.xpath("//*[local-name()='os']/@id"))
        if "windows" in (self.root.findtext("description") or "").lower() or "microsoft.com/win" in ids:
            return "windows"
        return "linux" if LINUX.search(ids) else None

    @cached_property
    def machine(self):
        node = self.root.find("os/type")
        return node.get("machine", "") if node is not None else ""

    @cached_property
    def loads(self):
        """(the least CPU use of the last three intervals, the most free memory of the last four samples), in percent."""
        samples = self.vm.tuning_samples if self.vm else []
        if len(samples) != SAMPLES or not 0 <= time.time() - samples[-1][0] <= 900:
            return None, None
        loads = []
        for (start, before, cores, _free), (end, after, count, _left) in zip(samples, samples[1:]):
            if not 240 <= end - start <= 720 or cores != count or after < before:
                return None, None
            loads.append((after - before) / (end - start) / count / 1e7)
        return min(loads), None if any(row[3] is None for row in samples) else max(row[3] for row in samples)

    @cached_property
    def peaks(self):
        from .usage import peaks

        return peaks(self.vm) if self.vm else (None, None)

    @cached_property
    def other_ports(self):
        """Whether another VM's settings, as last kept, have this Open vSwitch interface ID; nothing is read from the hosts."""
        from django.db.models import Max

        from .models import SavedConfig

        latest = SavedConfig.objects.exclude(instance__uuid=self.vm.uuid).filter(
            instance__is_template=False).order_by().values("instance").annotate(last=Max("pk")).values("last") if self.vm else []
        peers = SavedConfig.objects.filter(pk__in=latest)
        return lambda port: peers.filter(xml__icontains=port).exists()

    @cached_property
    def patches(self):
        """What the patch management knows of the VM (patches.models), None when it is not registered or read there."""
        state = getattr(self.vm, "patch_state", None) if self.vm else None
        return state if state and state.read_at else None

    def number(self, path):
        try:
            return int(self.root.findtext(path))
        except (TypeError, ValueError):
            return None

    def xpath(self, path, item):
        try:
            found = (self.root if item is None else item).xpath(path)
        except etree.XPathError:
            return None
        if isinstance(found, list):
            return [str(node) if isinstance(node, str) else (node.text or "").strip() for node in found]
        return [str(found)]


def _port(item):
    found = item.xpath("virtualport[@type='openvswitch']/parameters/@interfaceid")
    return found[0] if found else ""


def _shared(facts, item):
    port = _port(item)
    return bool(port) and (len(facts.root.xpath("devices/interface/virtualport/parameters[@interfaceid=$port]", port=port)) > 1
                           or facts.other_ports(port))


def _chipset(facts, _item):
    name = facts.machine
    return "i440fx" if name == "pc" or name.startswith("pc-i440fx-") else "q35" if "q35" in name else name.partition("-")[0] or None


def _firmware(facts, _item):
    node = facts.root.find("os")
    return "bios" if node is None or node.find("loader") is None and node.get("firmware") != "efi" else "uefi"


def _agent(facts, _item):
    return {"disconnected": "disconnected", "missing": "missing"}.get(facts.vm.agent_issue, "connected") if facts.vm else None


def _attribute(path, name, default=""):
    def read(_facts, item):
        node = item.find(path)
        return node.get(name, default) if node is not None else default
    return read


def _of(name):
    return lambda facts, _item: getattr(facts.vm.compute, name) if facts.vm else None


def _has(path):
    return lambda facts, _item: facts.root.find(path) is not None


def _waits(facts, _item):
    """The shortest mean of the last three readings of a VM that did anything: all of them were as slow at least."""
    from .models import VMSample

    if not facts.vm:
        return None
    since = timezone.now() - timedelta(minutes=18)
    found = [ms for ms in VMSample.objects.filter(instance=facts.vm, at__gte=since, level=VMSample.RAW).order_by("-at").values_list("disk_ms", flat=True)[:3]
             if ms is not None]
    return min(found) if len(found) == 3 else None


def _snapshot_age(facts, _item):
    from django.utils import timezone

    oldest = facts.vm.oldest_snapshot if facts.vm else None
    return (timezone.now() - oldest).days if oldest else None


def _patched(name):
    return lambda facts, _item: getattr(facts.patches, name) if facts.patches else None


@dataclasses.dataclass(frozen=True)
class Field:
    """What a condition asks. kind: number, bool, choice (one of choices) or text. tab: where the Settings have it."""
    each: str
    label: str
    kind: str
    read: object
    choices: tuple = ()
    tab: str = "xmledit"
    unit: str = ""


MODELS = ("virtio", *EMULATED_CARDS)
FIELDS = {
    "os": Field("vm", gettext_lazy("Operating system"), "choice", lambda f, i: f.os, ("windows", "linux"), "options"),
    "name": Field("vm", gettext_lazy("Name"), "text", lambda f, i: f.vm.name if f.vm else None, tab="options"),
    "tag": Field("vm", gettext_lazy("Tag"), "text", lambda f, i: [tag.name for tag in f.vm.tags.all()] if f.vm else None, tab="options"),
    "host": Field("vm", gettext_lazy("Host"), "text", _of("name"), tab="options"),
    "cluster": Field("vm", gettext_lazy("Cluster"), "text", _of("cluster"), tab="options"),
    "organization": Field("vm", gettext_lazy("Organization"), "text", _of("customer"), tab="options"),
    "chipset": Field("vm", gettext_lazy("Chipset"), "choice", _chipset, ("i440fx", "q35")),
    "machine": Field("vm", gettext_lazy("Machine type"), "text", lambda f, i: f.machine),
    "firmware": Field("vm", gettext_lazy("Firmware"), "choice", _firmware, ("bios", "uefi"), "boot_opt"),
    "hypervisor": Field("vm", gettext_lazy("Hypervisor"), "choice", lambda f, i: f.root.get("type", "kvm"), ("kvm", "qemu")),
    "vcpus": Field("vm", gettext_lazy("vCPUs"), "number", lambda f, i: f.number("vcpu"), tab="processor"),
    "memory": Field("vm", gettext_lazy("Memory"), "number", lambda f, i: (f.number("memory") or 0) // 1024 or None, tab="processor", unit="MiB"),
    "cpu_mode": Field("vm", gettext_lazy("CPU type"), "text", lambda f, i: _cpu(f), tab="processor"),
    "required_features": Field("vm", gettext_lazy("Required CPU features"), "text",
                               lambda f, i: sorted(f.root.xpath("cpu/feature[@policy='require']/@name")), tab="processor"),
    "hyperv": Field("vm", gettext_lazy("Hyper-V features"), "bool", _has("features/hyperv")),
    "tpm": Field("vm", "TPM", "bool", _has("devices/tpm"), tab="boot_opt"),
    "rng": Field("vm", gettext_lazy("Random numbers (VirtIO RNG)"), "bool", _has("devices/rng"), tab="boot_opt"),
    "agent_channel": Field("vm", gettext_lazy("Guest agent channel"), "bool",
                           _has("devices/channel/target[@name='org.qemu.guest_agent.0']"), tab="advanced"),
    "agent": Field("vm", gettext_lazy("Guest agent"), "choice", _agent, ("connected", "disconnected", "missing"), "advanced"),
    "on_crash": Field("vm", gettext_lazy("After a crash"), "text", lambda f, i: f.root.findtext("on_crash") or "destroy", tab="advanced"),
    "console_open": Field("vm", gettext_lazy("Console open to the network"), "bool", lambda f, i: any(map(open_listener, f.root.findall("devices/graphics"))), tab="vncsettings"),
    "balloon": Field("vm", gettext_lazy("Memory balloon"), "text", lambda f, i: (f.root.xpath("devices/memballoon/@model") or ["none"])[0]),
    "hugepages": Field("vm", gettext_lazy("Huge pages"), "bool", _has("memoryBacking/hugepages")),
    "cpu_load": Field("vm", gettext_lazy("CPU use, the last 15 minutes"), "number", lambda f, i: f.loads[0], tab="graphics", unit="%"),
    "memory_free": Field("vm", gettext_lazy("Free memory, the last 15 minutes"), "number", lambda f, i: f.loads[1], tab="graphics", unit="%"),
    "disk_wait": Field("vm", gettext_lazy("Disk response time, the last 15 minutes"), "number", _waits, tab="graphics", unit="ms"),
    "cpu_peak": Field("vm", gettext_lazy("Highest CPU use of the last month"), "number", lambda f, i: f.peaks[0], tab="processor", unit="%"),
    "memory_peak": Field("vm", gettext_lazy("Highest memory use of the last month"), "number", lambda f, i: f.peaks[1], tab="processor", unit="%"),
    "snapshot_age": Field("vm", gettext_lazy("Age of the oldest snapshot"), "number", _snapshot_age, tab="snapshots", unit=gettext_lazy("days")),
    "security_patches": Field("vm", gettext_lazy("Missing security patches"), "number", _patched("security"), tab="patches"),
    "patches": Field("vm", gettext_lazy("Missing patches"), "number", _patched("total"), tab="patches"),
    "restart_due": Field("vm", gettext_lazy("Restart needed after patches"), "bool", _patched("reboot"), tab="patches"),
    "fs_used": Field("filesystem", gettext_lazy("File system in use"), "number", lambda f, i: 100 * i["used"] / i["total"], tab="resizevm_disk", unit="%"),
    "fs_free": Field("filesystem", gettext_lazy("Free space of the file system"), "number", lambda f, i: (i["total"] - i["used"]) / 2**30, tab="resizevm_disk", unit="GiB"),
    "fs_name": Field("filesystem", gettext_lazy("Mounted at"), "text", lambda f, i: i["mountpoint"], tab="resizevm_disk"),
    "disk_bus": Field("disk", gettext_lazy("Disk bus"), "choice", _attribute("target", "bus"), ("virtio", "scsi", "sata", "ide", "usb"), "disks"),
    "disk_source": Field("disk", gettext_lazy("Disk stored as"), "choice", lambda f, i: i.get("type", "file"),
                         ("file", "volume", "block", "network", "dir", "nvme", "vhostuser", "vhostvdpa"), "disks"),
    "disk_format": Field("disk", gettext_lazy("Disk format"), "choice", _attribute("driver", "type", "raw"), ("qcow2", "raw"), "disks"),
    "disk_cache": Field("disk", gettext_lazy("Disk cache"), "choice", _attribute("driver", "cache", "default"),
                        ("default", "none", "writeback", "writethrough", "directsync", "unsafe"), "disks"),
    "disk_discard": Field("disk", gettext_lazy("Disk discard"), "choice", _attribute("driver", "discard", "default"),
                          ("default", "unmap", "ignore"), "disks"),
    "disk_io": Field("disk", gettext_lazy("Disk I/O mode"), "choice", _attribute("driver", "io", "default"),
                     ("default", "native", "threads", "io_uring"), "disks"),
    "media": Field("drive", gettext_lazy("Media in the drive"), "bool",
                   lambda f, i: bool(i.xpath("source/@file|source/@dev|source/@name|source/@volume")), tab="disks"),
    "nic_model": Field("nic", gettext_lazy("Network card model"), "choice", _attribute("model", "type"), MODELS, "network"),
    "nic_network": Field("nic", gettext_lazy("Network or bridge"), "text",
                         lambda f, i: (i.xpath("source/@network|source/@bridge|source/@dev") or [""])[0], tab="network"),
    "nic_queues": Field("nic", gettext_lazy("Network card queues"), "number", lambda f, i: int(_attribute("driver", "queues", "1")(f, i)), tab="network"),
    "nic_shared_port": Field("nic", gettext_lazy("Open vSwitch interface ID used twice"), "bool", _shared),
    "video_model": Field("video", gettext_lazy("Display adapter"), "choice", _attribute("model", "type"),
                         ("virtio", "vga", "qxl", "bochs", "cirrus"), "video"),
    # its path is in the condition
    "xml": Field("any", gettext_lazy("XML of the settings"), "text", None),
}


def open_listener(graphics):
    """Whether a console listens beyond the host itself."""
    listen = graphics.find("listen")
    if listen is not None and listen.get("type") in ("socket", "none"):
        return False
    address = graphics.get("listen") or (listen.get("address") if listen is not None else None) or "127.0.0.1"
    return listen is not None and listen.get("type") == "network" or address != "localhost" and not is_loopback(address)


def _cpu(facts):
    cpu = facts.root.find("cpu")
    if cpu is None:
        return ""
    return cpu.get("mode") if cpu.get("mode") in ("host-passthrough", "host-model", "maximum") else cpu.findtext("model") or ""


OPS = {
    "number": {"ge": "≥", "le": "≤", "gt": ">", "lt": "<", "eq": "="},
    "bool": {"is": pgettext_lazy("condition", "is")},
    "choice": {"is": pgettext_lazy("condition", "is"), "is-not": pgettext_lazy("condition", "is not")},
    "text": {"is": pgettext_lazy("condition", "is"), "is-not": pgettext_lazy("condition", "is not"),
             "contains": pgettext_lazy("condition", "contains"), "starts": pgettext_lazy("condition", "starts with"),
             "set": pgettext_lazy("condition", "is set"), "unset": pgettext_lazy("condition", "is not set")},
}
COMPARE = {"ge": lambda a, b: a >= b, "le": lambda a, b: a <= b, "gt": lambda a, b: a > b, "lt": lambda a, b: a < b, "eq": lambda a, b: a == b}


def read(condition, facts, item):
    field = FIELDS[condition["field"]]
    return facts.xpath(condition["path"], item) if condition["field"] == "xml" else field.read(facts, item if field.each != "vm" else None)


def holds(condition, facts, item):
    """Whether it is so; what is not known is not so, whatever is asked."""
    found, op, wanted = read(condition, facts, item), condition["op"], condition.get("value")
    if op in ("set", "unset"):
        return (found in (None, "", [])) == (op == "unset")
    if found is None:
        return False
    kind = FIELDS[condition["field"]].kind
    if kind == "number":
        return COMPARE[op](found, float(wanted))
    if kind == "bool":
        return found == wanted
    found = [str(value).lower() for value in (found if isinstance(found, list) else [found])]
    wanted = [value.lower() for value in wanted]
    if op == "contains":
        return any(part in value for part in wanted for value in found)
    if op == "starts":
        return any(value.startswith(part) for part in wanted for value in found)
    return any(value in wanted for value in found) == (op == "is")


@dataclasses.dataclass(frozen=True)
class Action:
    """A change that mends a finding (fixes.CHANGES makes it). each: what it changes; wanted: the values to choose from, "number" or
    "xml" (path=value), None without one."""
    each: str
    label: str
    wanted: object = None


ACTIONS = {
    "": Action("vm", gettext_lazy("None: only tell what to do")),
    "hyperv": Action("vm", gettext_lazy("Turn on Windows' Hyper-V features")),
    "agent": Action("vm", gettext_lazy("Add the guest agent channel")),
    "agent-service": Action("vm", gettext_lazy("Tell how to start the guest agent")),
    "rng": Action("vm", gettext_lazy("Add a VirtIO random number generator")),
    "crash": Action("vm", gettext_lazy("After a crash"), ("destroy", "restart")),
    "cpu": Action("vm", gettext_lazy("CPU type"), ("host-model", "host-passthrough", "maximum")),
    "features": Action("vm", gettext_lazy("Use the required CPU features only where the host has them")),
    "q35": Action("vm", gettext_lazy("Change the machine type to Q35")),
    "vcpus": Action("vm", gettext_lazy("vCPUs"), "number"),
    "memory": Action("vm", gettext_lazy("Memory (MiB)"), "number"),
    "more-vcpus": Action("vm", gettext_lazy("Half as many vCPUs again")),
    "more-memory": Action("vm", gettext_lazy("Half as much memory again")),
    "fewer-vcpus": Action("vm", gettext_lazy("As many vCPUs as the last month needed")),
    "less-memory": Action("vm", gettext_lazy("As much memory as the last month needed")),
    "balloon": Action("vm", gettext_lazy("Memory balloon"), ("virtio", "none")),
    "file": Action("disk", gettext_lazy("Store the disk as a file")),
    "bus": Action("disk", gettext_lazy("Disk bus"), ("virtio", "scsi", "sata")),
    "cache": Action("disk", gettext_lazy("Disk cache"), ("default", "none", "writeback", "writethrough", "directsync")),
    "discard": Action("disk", gettext_lazy("Disk discard"), ("unmap", "ignore", "default")),
    "io": Action("disk", gettext_lazy("Disk I/O mode"), ("default", "threads", "io_uring")),
    "eject": Action("drive", gettext_lazy("Eject the media")),
    "nic": Action("nic", gettext_lazy("Network card model"), ("virtio", "e1000e")),
    "queues": Action("nic", gettext_lazy("Network card queues"), "number"),
    "port": Action("nic", gettext_lazy("A new Open vSwitch interface ID")),
    "video": Action("video", gettext_lazy("Display adapter"), ("", "virtio", "vga", "bochs", "qxl")),
    "listen": Action("vm", gettext_lazy("Console on localhost only")),
    "xml": Action("any", gettext_lazy("Set a value in the XML"), "xml"),
}
ONE_BY_ONE = ("", "q35", "agent-service")  # not with Remediate chosen: a guest may need a hand after it, or nothing is changed here


@dataclasses.dataclass(frozen=True)
class Rule:
    slug: str
    name: str
    text: str
    conditions: tuple
    action: str = ""
    wanted: str = ""
    each: str = "vm"
    page: str = CONFIGURATION
    level: str = "recommendation"
    match_any: bool = False
    on_vm: bool = True  # also in the VM's own notifications and the lists, not on the Health page alone
    enabled: bool = True
    kind: str = ""  # what its findings are known by (acknowledged ones too): a built-in rule's is older than the rules
    tab: str = ""
    told: object = None  # (facts, name, element, rule) -> (the finding's key, its value), a built-in's
    shown: bool = False  # its value is in the title
    builtin: bool = False
    changed: bool = False
    removed: bool = False
    pk: int = 0


def when(field, op, value=None, **more):
    return {"field": field, "op": op, "value": value, **more}


def _limit(rule, field):
    return next((condition["value"] for condition in rule.conditions if condition["field"] == field), None)


def _built_in(slug, kind, name, text, conditions, action, **more):
    return Rule(slug, name, text, tuple(conditions), action, kind=kind, builtin=True, **more)


def _snapshot(facts, name, item, rule):
    return "snapshot-" + name, "media" if rule.each == "drive" else item.get("type", "file")


BUILTIN = {rule.slug: rule for rule in (
    _built_in("windows-hyperv", "Windows", gettext_lazy("Windows without Hyper-V features"), gettext_lazy(
        "This VM has no Hyper-V features configured. Windows can use them to read the clock with less CPU overhead. Before enabling them in the VM XML, check that every migration host supports the same features."),
        [when("os", "is", ["windows"]), when("hyperv", "is", False), when("hypervisor", "is-not", ["qemu"])], "hyperv",  # KVM's, not an emulated CPU's
        told=lambda *_: ("Windows", "Hyper-V")),
    _built_in("windows-cirrus", "Video", gettext_lazy("Cirrus display"), gettext_lazy(
        "Cirrus can limit screen resolution. If the console is hard to use, install the guest driver for a newer display adapter before switching."),
        [when("os", "is", ["windows"]), when("video_model", "is", ["cirrus"])], "video", each="video", told=lambda *_: ("Video", "Cirrus")),
    _built_in("crash-restart", "on_crash", gettext_lazy("Automatic restart after a crash"), gettext_lazy(
        "Automatic restart can repeat a crash. Choose destroy to leave the VM off for investigation. Its disks are kept. Keep restart if automatic recovery is required."),
        [when("on_crash", "is", ["restart"])], "crash", wanted="destroy", told=lambda facts, *_: ("on_crash", facts.root.findtext("on_crash") or "")),
    _built_in("disk-volume", "volume", gettext_lazy("Disk named by a volume"), gettext_lazy(
        "External snapshots need a disk named by its file. This one names a volume of a storage pool: naming its file instead changes no data."),
        [when("disk_source", "is", ["volume"])], "file", each="disk", level="warning", told=_snapshot),
    _built_in("disk-block", "block", gettext_lazy("Disk on a block device"), gettext_lazy("External snapshots need a disk that is a file. This one is not."),
              [when("disk_source", "is", ["block"])], "file", each="disk", level="warning", told=_snapshot),
    _built_in("disk-network", "network", gettext_lazy("Disk on network storage"), gettext_lazy("External snapshots need a disk that is a file. This one is not."),
              [when("disk_source", "is", ["network"])], "file", each="disk", level="warning", told=_snapshot),
    _built_in("disk-other", "other", gettext_lazy("Disk on other storage"), gettext_lazy("External snapshots need a disk that is a file. This one is not."),
              [when("disk_source", "is-not", ["file", "volume", "block", "network"])], "file", each="disk", told=_snapshot),
    _built_in("drive-media", "media", gettext_lazy("Media in a drive"), gettext_lazy("External snapshots need this drive empty."),
              [when("media", "is", True)], "eject", each="drive", level="warning", told=_snapshot),
    _built_in("disk-emulated", "disk", gettext_lazy("Disk on an emulated controller"), gettext_lazy(
        "This disk uses an emulated controller. VirtIO can reduce CPU use during disk access. Install the VirtIO driver first or the VM may fail to boot."),
        [when("disk_bus", "is", ["ide", "sata"])], "bus", wanted="virtio", each="disk",
        told=lambda _f, name, item, _r: ("disk-" + name, item.find("target").get("bus", ""))),
    _built_in("nic-emulated", "nic", gettext_lazy("Emulated network card"), gettext_lazy(
        "VirtIO can reduce CPU use during network transfers. Install the driver first and verify the IP settings after switching adapters."),
        [when("nic_model", "is", EMULATED_CARDS)], "nic", wanted="virtio", each="nic",
        told=lambda facts, name, item, _r: ("nic-" + name, FIELDS["nic_model"].read(facts, item)) if name else None),
    _built_in("agent-channel", "guest-agent", gettext_lazy("No guest agent channel"), gettext_lazy(
        "The guest agent channel is missing. Enable it and run the QEMU guest agent inside the VM so the host can read guest IP addresses."),
        [when("agent_channel", "is", False)], "agent", told=lambda *_: ("guest-agent", "—")),
    _built_in("i440fx", "i440FX", "i440FX", gettext_lazy(
        "Consider Q35 for new PCIe guests. Keep a working i440FX guest on its tested machine type until you have tested boot, IDE devices, PCI addresses and migration on a copy."),
        [when("chipset", "is", ["i440fx"])], "q35", on_vm=False, shown=True, tab="xmledit", told=lambda facts, *_: ("i440FX", facts.machine)),
    _built_in("required-cpu-features", "Required CPU features", gettext_lazy("Required CPU features"), gettext_lazy(
        "Check that every migration destination supports these required CPU features before moving the VM. Keep features the guest needs."),
        [when("required_features", "set")], "features", on_vm=False, shown=True,
        told=lambda facts, *_: ("Required CPU features", ", ".join(FIELDS["required_features"].read(facts, None)))),
    _built_in("host-cpu", "Host-specific CPU", gettext_lazy("Host-specific CPU"), gettext_lazy(
        "For migration between different processors, test a named CPU model supported by all hosts."),
        [when("cpu_mode", "is", ["host-passthrough", "maximum"])], "cpu", wanted="host-model", on_vm=False, shown=True,
        told=lambda facts, *_: ("Host-specific CPU", _cpu(facts))),
    _built_in("agent-offline", "agent-offline", gettext_lazy("Guest agent not connected"), gettext_lazy(
        "The channel exists, but the host cannot read guest IP addresses or OS details. If the VM has finished booting, check the service inside the guest."),
        [when("agent", "is", ["disconnected"])], "agent-service", on_vm=False, told=lambda *_: ("agent-offline", "disconnected")),
    _built_in("console-open", "console-open", gettext_lazy("Console open to the network"), gettext_lazy(
        "The console listens on all of the host's addresses. The panel opens it through SSH, so it can listen on the host alone. "
        "Leave it if you open the console with a viewer on your computer."),
        [when("console_open", "is", True)], "listen", on_vm=False, told=lambda *_: ("console-open", "open")),
    _built_in("shared-port", "port", gettext_lazy("Shared Open vSwitch interface ID"), gettext_lazy(
        "This ID appears more than once in saved configurations. Verify the live ports and controller bindings before assigning a unique ID to each interface."),
        [when("nic_shared_port", "is", True)], "port", each="nic", on_vm=False, shown=True,
        told=lambda _f, _n, item, _r: (SHARED_PORT + _port(item), _port(item))),
    _built_in("cpu-pressure", "CPU", gettext_lazy("Short of CPU"), gettext_lazy(
        # xgettext:no-python-format
        "The VM used at least 90% of its vCPU capacity for three intervals. Check busy processes before adding vCPUs."),
        [when("cpu_load", "ge", 90)], "more-vcpus", page=RESOURCES, level="warning", told=lambda _f, _n, _i, rule: ("CPU", f"≥{_limit(rule, 'cpu_load') or 0:g}%")),
    _built_in("memory-pressure", "RAM", gettext_lazy("Short of memory"), gettext_lazy(
        # xgettext:no-python-format
        "The guest reported less than 10% usable memory in four samples. Check for swapping before adding RAM."),
        [when("memory_free", "lt", 10)], "more-memory", page=RESOURCES, level="warning", told=lambda _f, _n, _i, rule: ("RAM", f"<{_limit(rule, 'memory_free') or 0:g}%")),
    _built_in("slow-storage", "slow-storage", gettext_lazy("Slow storage"), gettext_lazy(
        "Its disks took this long for a request in three readings in a row. Look at what else uses the storage at that time, such as a backup, "
        "and at the network to it."),
        [when("disk_wait", "ge", 50)], "", page=RESOURCES, level="warning", told=lambda _f, _n, _i, rule: ("disk", f"≥{_limit(rule, 'disk_wait') or 0:g} ms")),
    _built_in("filesystem-full", "fs", gettext_lazy("File system in the guest almost full"), gettext_lazy(
        "Programs in the guest fail when it is full. Clean up in the guest, or enlarge the disk and then the file system. The guest agent tells the numbers, about once an hour."),
        [when("fs_used", "ge", 90), when("fs_free", "lt", 50)], "", each="filesystem", page=RESOURCES, level="warning",
        told=lambda _f, name, _i, rule: ("fs-" + name, f"≥{_limit(rule, 'fs_used') or 0:g}%")),
    _built_in("cpu-oversized", "oversized-cpu", gettext_lazy("More vCPUs than it uses"), gettext_lazy(
        "The VM never used most of its vCPUs in the last month. Fewer vCPUs are easier for the host to schedule."),
        [when("cpu_peak", "lt", 25), when("vcpus", "gt", 2)], "fewer-vcpus", page=RESOURCES, on_vm=False,
        told=lambda facts, *_: ("oversized-cpu", str(facts.number("vcpu")))),
    _built_in("memory-oversized", "oversized-memory", gettext_lazy("More memory than it uses"), gettext_lazy(
        "The guest never used most of its memory in the last month. Leave it if the guest keeps files in memory, as a database does."),
        [when("memory_peak", "lt", 40), when("memory", "ge", 2048)], "less-memory", page=RESOURCES, on_vm=False,
        told=lambda facts, *_: ("oversized-memory", str(facts.number("memory") // 1024))),
)}
# what a HealthRule keeps of a rule; empty in the row of a built-in rule: as the panel has it
KEPT = ("name", "text", "conditions", "action", "wanted", "level", "match_any", "on_vm")


def of_row(row):
    """The rule a HealthRule row makes: its own, or the built-in one with what was changed of it."""
    if row.builtin:
        base = BUILTIN[row.builtin]
        changes = {name: value for name, value in row.changes.items() if name in KEPT}
        if "conditions" in changes:
            changes["conditions"] = tuple(changes["conditions"])
        return dataclasses.replace(base, **changes, enabled=row.enabled, removed=row.removed, pk=row.pk, changed=bool(changes))
    values = {**{"text": "", "action": "", "wanted": ""}, **row.changes}
    slug = f"rule-{row.pk}"
    return Rule(slug, kind=slug, pk=row.pk, enabled=row.enabled, **{**values, "conditions": tuple(values["conditions"])})


def all_rules():
    """Every rule by its slug, those off and removed too: the panel's, then the administrators' own."""
    from .models import HealthRule

    rules = dict(BUILTIN)
    for row in HealthRule.objects.order_by("pk"):
        if not row.builtin or row.builtin in BUILTIN:  # one a later version of the panel no longer has
            rule = of_row(row)
            rules[rule.slug] = rule
    return rules


def active(rules=None):
    return [rule for rule in (all_rules() if rules is None else rules).values() if rule.enabled and not rule.removed]


@dataclasses.dataclass(frozen=True)
class Finding:
    rule: Rule
    key: str  # what it is acknowledged by, with value: another value is another finding
    value: str
    item: str = ""  # the device or the MAC address it is of
    text: str = ""

    @property
    def kind(self):
        return self.rule.kind

    @property
    def tab(self):
        return self.rule.tab or FIELDS[self.rule.conditions[-1 if self.rule.builtin else 0]["field"]].tab

    @property
    def title(self):
        extra = self.item if self.rule.each != "vm" and not self.rule.shown else self.value if self.rule.shown else ""
        return f"{self.rule.name} · {extra}" if extra else str(self.rule.name)


def _text(rule, facts, item=None):
    """The rule's advice; the panel's own of the VM's use says the numbers it is of."""
    if not rule.builtin or rule.text is not BUILTIN[rule.slug].text:
        return str(rule.text)
    if rule.slug == "filesystem-full" and item is not None:
        return _("%(used)s%% used, %(free)s GiB free, as the guest agent told within the last hours. Programs in the guest fail when it is full. "
                 "Clean up in the guest, or enlarge the disk and then the file system.") % {
            "used": round(100 * item["used"] / item["total"]), "free": f"{(item['total'] - item['used']) / 2**30:.1f}"}
    if rule.slug == "cpu-pressure" and rule.conditions != BUILTIN[rule.slug].conditions:
        return _("The VM used at least %(limit)s%% of its vCPU capacity for three intervals. Check busy processes before adding vCPUs.") % {
            "limit": f"{_limit(rule, 'cpu_load') or 0:g}"}
    if rule.slug == "memory-pressure" and rule.conditions != BUILTIN[rule.slug].conditions:
        return _("The guest reported less than %(limit)s%% usable memory in four samples. Check for swapping before adding RAM.") % {
            "limit": f"{_limit(rule, 'memory_free') or 0:g}"}
    if rule.slug in ("cpu-oversized", "memory-oversized"):
        from .usage import oversized_text

        return oversized_text(facts.vm, rule.kind) or str(rule.text)
    return str(rule.text)


def title_of(key, value, title=""):
    """The title of a finding Instance.open_findings keeps: its own when it is not a built-in rule's as the panel has it."""
    if title:
        return title
    kind = "port" if key.startswith(SHARED_PORT) else value if key.startswith("snapshot-") else key.partition("-")[0] if key.startswith(
        ("disk-", "nic-", "fs-")) else key
    rule = next((rule for rule in BUILTIN.values() if rule.kind == kind), None) or BUILTIN["disk-other"]
    return Finding(rule, key, value, key.partition("-")[2]).title


def kept(finding):
    """The finding as Instance.open_findings keeps it, for the lists, which do not read the rules."""
    own = not finding.rule.builtin or finding.rule.name is not BUILTIN[finding.rule.slug].name
    return [finding.key, finding.value, *([finding.title] if own else [])]


def _shown_value(condition, facts, item):
    found = read(condition, facts, item)
    if isinstance(found, list):
        found = ", ".join(found)
    return str(round(found, 1) if isinstance(found, float) else found)[:200]


def check(facts, rules):
    """The findings of rules on the VM."""
    found, seen = [], set()
    for rule in rules:
        for name, item in facts.items(rule.each):
            test = any if rule.match_any else all
            if not test(holds(condition, facts, item) for condition in rule.conditions):
                continue
            if rule.told:
                told = rule.told(facts, name, item, rule)
                if told is None:
                    continue
            else:
                # the reading of a number moves all the time: acknowledged, it is for the rule, not for the reading
                first = rule.conditions[0]
                told = (f"{rule.slug}-{name}" if name else rule.slug,
                        "" if FIELDS[first["field"]].kind == "number" else _shown_value(first, facts, item))
            if told[0] not in seen:
                seen.add(told[0])
                found.append(Finding(rule, *told, item=name, text=_text(rule, facts, item)))
    return found


def described(rule):
    """The conditions in words, for the list of rules."""
    words = []
    for condition in rule.conditions:
        field, op, value = FIELDS[condition["field"]], condition["op"], condition.get("value")
        label = condition["path"] if condition["field"] == "xml" else field.label
        shown = ("" if op in ("set", "unset") else (_("yes") if value else _("no")) if field.kind == "bool"
                 else f"{value:g} {field.unit}".strip() if field.kind == "number" else ", ".join(value))
        words.append(f"{label} {OPS[field.kind][op]} {shown}".strip())
    return (" " + _("or") + " " if rule.match_any else " " + _("and") + " ").join(words)
