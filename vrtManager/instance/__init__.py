# Modified for Molnheim.
from django.utils.translation import gettext_noop
import base64
from libvirt import VIR_DOMAIN_SHUTDOWN_ACPI_POWER_BTN as VIR_DOMAIN_SHUTDOWN_ACPI_POWER_BTN
import contextlib

import json
import logging
import math
import os.path
import re

import time

from libvirt import (
    VIR_DOMAIN_AFFECT_CONFIG,
    VIR_DOMAIN_AFFECT_LIVE,
    VIR_DOMAIN_STATS_BLOCK,
    VIR_DOMAIN_STATS_CPU_TOTAL,
    VIR_DOMAIN_STATS_INTERFACE,
    VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_ARP,
    VIR_DOMAIN_RUNNING,
    VIR_DOMAIN_SHUTOFF,
    VIR_DOMAIN_XML_SECURE,
    VIR_DOMAIN_XML_INACTIVE,
    VIR_DOMAIN_XML_MIGRATABLE,
    VIR_DOMAIN_CHECKPOINT_DELETE_METADATA_ONLY,
    VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE,
    VIR_ERR_OPERATION_INVALID,
    VIR_ERR_OPERATION_TIMEOUT,
    VIR_DOMAIN_BACKUP_BEGIN_REUSE_EXTERNAL,
    VIR_DOMAIN_BLOCK_JOB_SPEED_BANDWIDTH_BYTES,
    VIR_DOMAIN_JOB_NONE,
    VIR_DOMAIN_JOB_OPERATION_BACKUP,
    VIR_DOMAIN_JOB_STATS_COMPLETED,
    VIR_DOMAIN_JOB_STATS_KEEP_COMPLETED,
    VIR_ERR_NO_DOMAIN_BACKUP,
    libvirtError,
)
from libvirt_qemu import qemuAgentCommand

from collections import OrderedDict

from xml.etree import ElementTree

from lxml import etree

from vrtManager import util
from vrtManager.connection import definition, wvmConnect
from vrtManager.nodedevs import pci_address, pci_label, usb_selector, usb_selector_label

from vrtManager.storage import wvmStorage, wvmStorages


logger = logging.getLogger(__name__)

# Edits that redefine the domain start from this: the persistent definition,
# with secrets. Live XML would drop pending changes, non-secure XML the VNC
# password.
PERSISTENT_XML = VIR_DOMAIN_XML_INACTIVE | VIR_DOMAIN_XML_SECURE

USB_HOSTDEVS = "devices/hostdev[@mode='subsystem'][@type='usb']"
PCI_HOSTDEVS = "devices/hostdev[@mode='subsystem'][@type='pci']"
# what of the host a VM holds: host devices, and NICs that are host devices
RNG_DEVICE = "<rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>"
GUEST_AGENT_CHANNEL = "/domain/devices/channel[@type='unix']/target[@name='org.qemu.guest_agent.0']"
HOST_DEVICES = "devices/hostdev | devices/interface[@type='hostdev'] | devices/interface/actual[@type='hostdev']"

# External snapshot names become part of overlay and memory file names.
SNAPSHOT_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")
# the longest window wvmInstance.usage() averages over
USAGE_MAX_WINDOW = 30
USAGE_STATS = VIR_DOMAIN_STATS_CPU_TOTAL | VIR_DOMAIN_STATS_BLOCK | VIR_DOMAIN_STATS_INTERFACE
# seconds the guest agent has to set a password or add a key
AGENT_TIMEOUT = 10
FSTRIM_TIMEOUT = 1800  # a guest trims each file system's free space: minutes on a large one
# libvirt's values; bindings built against older libvirt (Ubuntu 24.04's) lack
# the names, and the code comes from the host's libvirtd
VIR_ERR_AGENT_COMMAND_TIMEOUT = 112
VIR_ERR_AGENT_COMMAND_FAILED = 113  # the agent answered with an error: a command it lacks or has disabled
# A running VM is cloned with a push backup that keeps the VM alive when the
# guest shuts down during the copy: libvirt 11.10.
LIVE_CLONE_MIN_LIBVIRT = 11_010_000
# libvirt 11.10's value; bindings built against older libvirt lack the name,
# and the flag is sent to the host, whose version is checked.
VIR_DOMAIN_BACKUP_BEGIN_PRESERVE_SHUTDOWN_DOMAIN = 2


def _rate(before, after, seconds, scale=1):
    """Growth per second of a counter, or None when a reading is unsupported
    (-1) or the counter went back."""
    if before < 0 or after < before:
        return None
    return scale * (after - before) / seconds


def file_disks(xml):
    """The disks of the definition xml that are files: (disk element, path)."""
    for disk in ElementTree.fromstring(xml).iter("disk"):
        source = disk.find("source")
        if disk.get("type") == "file" and source is not None and source.get("file"):
            yield disk, source.get("file")


from .migration import MigrationMixin


class wvmInstances(MigrationMixin, wvmConnect):
    """Host migration and disk planning."""


def check_snapshot_name(name):
    if not SNAPSHOT_NAME.fullmatch(name):
        raise util.OperationError(gettext_noop("Snapshot names are 1-64 letters, digits, '.', '_' or '-' and do not start with '.'"))


# the most the Disks tab's form takes (instances.views.set_disk_limit): IOPS, and bytes/s (MiB/s whole)
IOPS_MAX, BYTES_MAX = 10**7, 10**6 * 2**20


def custom_iotune(disk):
    """Whether a disk element's I/O tuning is more than set_disk_limit sets: a
    throttle group or filter, a burst or size, separate read and write limits,
    or totals the form cannot show (bytes not whole MiB/s, past its range).
    Such tuning is changed in the VM's XML."""
    if disk.xpath("throttlefilters/*"):
        return True
    for element in disk.xpath("iotune/*"):
        value = (element.text or "0").strip()
        if element.tag == "total_iops_sec" and value.isdigit() and int(value) <= IOPS_MAX:
            continue
        if element.tag == "total_bytes_sec" and value.isdigit() and int(value) <= BYTES_MAX and int(value) % 2**20 == 0:
            continue
        if element.tag == "group_name" or value != "0":
            return True
    return False


def disk_source(disk):
    """A disk element's storage, to tell two definitions' disks apart: its type
    and its source's attributes and hosts, not those a running VM adds (index,
    and an NBD disk's tls, which libvirt fills in from the host's settings)."""
    source = disk.find("source")
    if source is None:
        return disk.get("type"), ()
    return (disk.get("type"), tuple(sorted((k, v) for k, v in source.attrib.items() if k not in ("index", "tls"))),
            tuple(tuple(sorted(host.attrib.items())) for host in source.findall("host")))


def agent_command(dom, command, arguments=None, timeout=AGENT_TIMEOUT):
    """The answer of one guest agent command that waits timeout seconds
    at most: libvirt's own calls for it wait for a hung agent indefinitely,
    and the domain's agent timeout is shared by every agent call."""
    request = {"execute": command}
    if arguments is not None:
        request["arguments"] = arguments
    return json.loads(qemuAgentCommand(dom, json.dumps(request), timeout, 0))["return"]


def agent_interfaces(dom):
    """The guest's interfaces from its agent, in interfaceAddresses()'s form,
    which waits for a hung agent indefinitely."""
    interfaces = {}
    for iface in agent_command(dom, "guest-network-get-interfaces"):
        addrs = []
        for address in iface.get("ip-addresses", []):
            kind = 0 if address["ip-address-type"] == "ipv4" else 1
            addrs.append({"type": kind, "addr": address["ip-address"], "prefix": address["prefix"]})
        interfaces[iface["name"]] = {"hwaddr": iface.get("hardware-address"), "addrs": addrs}
    return interfaces


def filesystems_of(dom, timeout=AGENT_TIMEOUT):
    """guest_filesystems of a domain."""
    def size(value):  # a uint64 of the agent's, not a bool
        return value if type(value) is int and 0 <= value < 2**64 else None

    answer = agent_command(dom, "guest-get-fsinfo", timeout=timeout)
    filesystems = []
    for fs in answer if isinstance(answer, list) else []:
        if not isinstance(fs, dict):
            continue
        used, total = size(fs.get("used-bytes")), size(fs.get("total-bytes-privileged")) or size(fs.get("total-bytes"))
        mountpoint = fs.get("mountpoint")
        if used is not None and total and isinstance(mountpoint, str) and mountpoint:
            filesystems.append({"mountpoint": mountpoint, "type": str(fs.get("type") or ""), "used": used,
                                "total": total})
    return sorted(filesystems, key=lambda fs: fs["mountpoint"])


def rewrite_for_new_vm(tree, clone_data, uuid):
    """A VM's persistent definition (tree) made another VM's, in place: its
    name, UUID, title and description, each NIC's MAC (clone-net-mac-<n>)
    and its filter parameters, a new VNC password, no host device, an
    empty TPM and no cloud-init seed of the VM's. The clone and the restore
    of a backup share it."""
    # the cloud-init seed holds the VM's own instance-id and hostname: the clone's drive stays empty
    seed = f"cidata-{tree.findtext('uuid')}.iso"
    for source in tree.xpath("devices/disk[@device='cdrom']/source"):
        if os.path.basename(source.get("file") or "") == seed:
            source.getparent().remove(source)
    tree.find("name").text = clone_data["name"]
    uuid_el = tree.find("uuid")
    if uuid_el is None:
        uuid_el = etree.SubElement(tree, "uuid")
    uuid_el.text = uuid
    # libvirt refuses an SMBIOS UUID other than the domain's
    for entry in tree.xpath("sysinfo/system/entry[@name='uuid']"):
        entry.text = uuid
    wvmInstance._set_options(
        tree,
        {
            "title": clone_data.get("clone-title", ""),
            "description": clone_data.get("clone-description", ""),
        },
    )

    # the clone gets a new, empty TPM (the clone form says so): an emulated
    # one without the VM's state path; a host's or another process's would be shared
    for backend in tree.xpath("devices/tpm/backend"):
        if backend.get("type") != "emulator":
            raise util.OperationError(gettext_noop("A VM with a host's or an external TPM is not cloned; remove it first"))
        for source in backend.findall("source"):
            backend.remove(source)

    # a host device is one VM's: the clone gets none (the clone form says so)
    for hostdev in tree.findall("devices/hostdev"):
        hostdev.getparent().remove(hostdev)
    for num, net in enumerate(tree.findall("devices/interface")):
        if net.get("type") == "hostdev":  # numbered as the form numbers the VM's NICs
            net.getparent().remove(net)
            continue
        if clone_data.get("disconnect"):
            link = net.find("link")
            if link is None:
                link = etree.SubElement(net, "link")
            link.set("state", "down")
        mac = clone_data.get(f"clone-net-mac-{num}")
        if not mac:
            raise ValueError(f"No MAC address for network interface {num}")
        net.find("mac").set("address", wvmInstance.fix_mac(mac))
        # a filter's parameters of the source's own addresses would block the clone's traffic:
        # its MAC is the clone's, its IP the one it learns (clean-traffic's default), unless
        # learning is off; libvirt learns no IPv6 address, so IPV6 stays for the admin to change
        for parameter in net.xpath("filterref/parameter[@name='MAC']"):
            parameter.set("value", wvmInstance.fix_mac(mac))
        if not net.xpath("filterref/parameter[@name='CTRL_IP_LEARNING'][@value='none']"):
            for parameter in net.xpath("filterref/parameter[@name='IP']"):
                parameter.getparent().remove(parameter)

    # the clone's console gets a password of its own: one copied from the source would open both
    for graphics in tree.findall("devices/graphics[@type='vnc']"):
        graphics.set("passwd", util.randomPasswd(8))  # the length VNC allows
        graphics.attrib.pop("passwdValidTo", None)  # an expired source's would leave it unusable


from .power import PowerMixin
from .storage import StorageMixin
from .network import NetworkMixin
from .snapshots import SnapshotsMixin
from .cloning import CloningMixin
from .console import ConsoleMixin
from .fixes import FixesMixin


class wvmInstance(PowerMixin, StorageMixin, NetworkMixin, SnapshotsMixin, CloningMixin, ConsoleMixin, FixesMixin, wvmConnect):
    # set by cached_reads(): libvirt answers reused within the block
    _read_cache = None

    def __init__(self, host, login, passwd, conn, vname, uuid=None):
        wvmConnect.__init__(self, host, login, passwd, conn)
        # A known VM is found by UUID: a name can be renamed or swapped
        # outside Molnheim. No fallback to the name.
        self.instance = self.wvm.lookupByUUIDString(uuid) if uuid else self.get_instance(vname)

    def guest_agent_version(self):
        info = agent_command(self.instance, "guest-info", timeout=2)
        version = info.get("version") if isinstance(info, dict) else None
        return version.strip()[:80] if isinstance(version, str) else ""

    def guest_identity(self):
        return agent_command(self.instance, "guest-get-osinfo")

    def osinfo(self):
        info = self.guest_identity()
        # an agent without one of these commands still gives the rest
        for command in ("guest-get-timezone", "guest-get-host-name"):
            with contextlib.suppress(libvirtError):
                info.update(agent_command(self.instance, command))
        info.pop("filesystems", None)  # only guest_filesystems' own
        with contextlib.suppress(libvirtError):
            info["filesystems"] = self.guest_filesystems()
        return info

    def guest_filesystems(self, timeout=AGENT_TIMEOUT):
        """The guest's mounted file systems the agent gives both sizes of (not
        pseudo ones), by mount point: [{"mountpoint", "type", "used", "total"}], bytes.
        The total is the whole file system's when the agent tells it (total-bytes-privileged),
        root's reserved space included; an entry the agent garbles is left out."""
        return filesystems_of(self.instance, timeout)

    def delete(self, flags=0):
        self.instance.undefineFlags(flags)

    @contextlib.contextmanager
    def cached_reads(self):
        """
        Within the block the domain XML (per flags value), the VM's state and
        each disk's volume are read from libvirt once (the host's info and
        capabilities are read once per object anyway), for pages that only
        read: a VM page reads the XML in some 30 getters and each disk in two
        lists. Code that changes the VM must not run inside: most changes
        (devices, QoS, memory) do not go through _defineXML, the only call
        that drops the cache.
        """
        if self._read_cache is not None:
            raise RuntimeError("cached_reads blocks do not nest")
        self._read_cache = {}
        try:
            yield self
        finally:
            self._read_cache = None

    def _cached(self, key, read):
        cache = self._read_cache
        if cache is None:
            return read()
        if key not in cache:
            cache[key] = read()
        return cache[key]

    def _XMLDesc(self, flag):
        return self._cached(("xml", flag), lambda: definition(self.instance, flag))

    def _defineXML(self, xml):
        if self._read_cache is not None:
            self._read_cache.clear()
        return self.wvm.defineXML(xml)

    def get_state(self):
        """[state, reason] of the domain (virDomainGetState), in one read."""
        return self.instance.state()

    def get_disk_errors(self):
        """{target: virDomainDiskErrorCode} of the disks QEMU stopped on (virDomainGetDiskErrors)."""
        return self.instance.diskErrors()

    def get_status(self):
        """
        VIR_DOMAIN_NOSTATE = 0
        VIR_DOMAIN_RUNNING = 1
        VIR_DOMAIN_PAUSED = 3
        VIR_DOMAIN_SHUTOFF = 5
        """
        return self._cached("status", lambda: self.instance.info()[0])

    def get_autostart(self):
        return self.instance.autostart()

    def set_autostart(self, flag):
        return self.instance.setAutostart(flag)

    def get_uuid(self):
        return self.instance.UUIDString()

    def get_vcpu(self, config=False):
        vcpu = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/vcpu")
        return int(vcpu)

    def get_cur_vcpu(self, config=False):
        cur_vcpu = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/vcpu/@current")
        return int(cur_vcpu) if cur_vcpu else self.get_vcpu(config)

    def get_arch(self):
        return util.get_xml_path(self._XMLDesc(0), "/domain/os/type/@arch")

    def get_machine_type(self):
        return util.get_xml_path(self._XMLDesc(0), "/domain/os/type/@machine")

    def get_pcie_slots(self, config=False):
        """(PCIe root ports, free ones) of the running or the persistent
        definition, None when it has none (not a PCIe machine): each PCIe
        device takes a port, the one whose index is its address's bus."""
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML if config else 0))
        ports = tree.xpath("./devices/controller[@type='pci'][@model='pcie-root-port']/@index")
        if not ports:
            return None
        used = {int(bus, 16) for bus in tree.xpath("./devices/*/address[@type='pci']/@bus")}
        return len(ports), sum(int(index) not in used for index in ports)

    def add_pcie_slots(self, count):
        """Add count PCIe root ports to the persistent definition, which libvirt
        numbers and places; a running VM gets them at its next start."""
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        devices = tree.find("devices")
        for _ in range(count):
            etree.SubElement(devices, "controller", type="pci", model="pcie-root-port")
        self._defineXML(etree.tostring(tree).decode())

    def get_dom_emulator(self):
        return util.get_xml_path(self._XMLDesc(0), "/domain/devices/emulator")

    def get_nvram(self):
        xml = self._XMLDesc(0)  # a path as text, or a <source file=...> since libvirt 8.5
        return util.get_xml_path(xml, "/domain/os/nvram/source/@file") or util.get_xml_path(xml, "/domain/os/nvram")

    def get_loader(self):
        xml = self._XMLDesc(0)
        loader = util.get_xml_path(xml, "/domain/os/loader")
        loader_type = util.get_xml_path(xml, "/domain/os/loader/@type")
        readonly = util.get_xml_path(xml, "/domain/os/loader/@readonly")
        return {"loader": loader, "type": loader_type, "readonly": readonly}

    def get_vcpus(self, config=False):
        vcpus = OrderedDict()
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML if config else 0))
        for vcpu in tree.xpath("/domain/vcpus/vcpu"):
            vcpu_id = vcpu.get("id")
            enabled = vcpu.get("enabled")
            hotplug = vcpu.get("hotpluggable")
            order = vcpu.get("order")
            vcpus[vcpu_id] = {
                "enabled": enabled,
                "hotpluggable": hotplug,
                "order": order,
            }

        return vcpus

    def get_memory(self, config=False):
        mem = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/memory")
        return int(mem) // 1024

    def get_cur_memory(self, config=False):
        mem = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/currentMemory")
        return int(mem) // 1024

    def get_title(self, config=False):
        title = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/title")
        return title or ""

    def get_description(self, config=False):
        description = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/description")
        return description or ""

    def get_max_memory(self):
        return self.host_info[1] * 1048576

    def get_max_cpus(self, at_least=0):
        """The vCPU counts to offer: up to the host's logical CPUs, or up to
        at_least when that is more (a VM's own maximum, kept by a resize)."""
        hostinfo = self.host_info
        pcpus = hostinfo[4] * hostinfo[5] * hostinfo[6] * hostinfo[7]
        return range(1, max(int(pcpus), at_least) + 1)

    def get_addresses(self):
        """The running VM's addresses, {MAC: (IPv4 list, IPv6 list with
        prefix)}, each MAC's from the first source that has some: the guest
        agent, else the host's ARP table. The agent may take its whole
        timeout: the VM page reads them after it loads (views.nic_addresses)."""
        if self.get_status() != 1:
            return {}
        sources = []
        if self.is_agent_ready():
            with contextlib.suppress(libvirtError):
                sources.append(agent_interfaces(self.instance))
        with contextlib.suppress(libvirtError):
            sources.append(self.instance.interfaceAddresses(VIR_DOMAIN_INTERFACE_ADDRESSES_SRC_ARP))
        found = {}
        for interfaces in sources:
            here = {}
            for interface in interfaces.values():
                if not interface["hwaddr"]:
                    continue  # the loopback, a tunnel
                ipv4, ipv6 = here.setdefault(interface["hwaddr"], ([], []))
                for addr in interface["addrs"] or []:
                    if addr["type"] == 0:
                        ipv4.append(addr["addr"])
                    elif addr["type"] == 1 and not str(addr["addr"]).startswith("fe80"):
                        ipv6.append(f"{addr['addr']}/{addr['prefix']}")
            for mac, (ipv4, ipv6) in here.items():
                if (ipv4 or ipv6) and mac not in found:
                    found[mac] = (ipv4, ipv6)
        return found

    def get_net_devices(self, config=False):
        def networks(ctx):
            result = []
            for net in ctx.xpath("/domain/devices/interface"):
                inbound = outbound = []
                interface_type = net.xpath("@type")[0]
                mac_inst = net.xpath("mac/@address")[0]
                source = net.xpath("source/@network|source/@bridge|source/@dev")
                nic_inst = source[0] if source else ""
                target_inst = net.xpath("target/@dev")[0] if net.xpath("target/@dev") else ""
                link_state = net.xpath("link/@state")[0] if net.xpath("link") else "up"
                filterref_inst = net.xpath("filterref/@filter")[0] if net.xpath("filterref/@filter") else ""

                model_type = net.xpath("model/@type")[0] if net.xpath("model/@type") else ""
                if net.xpath("bandwidth/inbound"):
                    in_attr = net.xpath("bandwidth/inbound")[0]
                    in_av = in_attr.get("average")
                    in_peak = in_attr.get("peak")
                    in_burst = in_attr.get("burst")
                    inbound = {"average": in_av, "peak": in_peak, "burst": in_burst}
                if net.xpath("bandwidth/outbound"):
                    out_attr = net.xpath("bandwidth/outbound")[0]
                    out_av = out_attr.get("average")
                    out_peak = out_attr.get("peak")
                    out_burst = out_attr.get("burst")
                    outbound = {"average": out_av, "peak": out_peak, "burst": out_burst}

                result.append(
                    {
                        "type": interface_type,
                        "mac": mac_inst,
                        "nic": nic_inst,
                        "target": target_inst,
                        "state": link_state,
                        "model": model_type,
                        "filterref": filterref_inst,
                        "inbound": inbound,
                        "outbound": outbound,
                        # the NIC as a form shows it: a form shown before another change is refused
                        "seen": util.digest(etree.tostring(net, encoding="unicode", with_tail=False)),
                    }
                )
            return result

        return util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), func=networks)

    def get_disk_devices(self, config=False):
        def disks(doc):
            result = []

            for disk in doc.xpath("/domain/devices/disk"):
                dev = volume = storage = src_file = bus = None
                disk_format = used_size = disk_size = None
                disk_cache = disk_io = disk_discard = disk_zeroes = "default"
                readonly = shareable = serial = None
                backing_file = None
                iops = mibps = 0
                iotune_custom = False

                device = disk.xpath("@device")[0]
                if device == "disk":
                    try:
                        dev = disk.xpath("target/@dev")[0]
                        bus = disk.xpath("target/@bus")[0]
                        try:
                            src_file = disk.xpath(
                                "source/@file|source/@dev|source/@name"
                            )[0]
                        except Exception:
                            v = disk.xpath("source/@volume")[0]
                            s_name = disk.xpath("source/@pool")[0]
                            s = self.wvm.storagePoolLookupByName(s_name)
                            src_file = s.storageVolLookupByName(v).path()

                        with contextlib.suppress(Exception):
                            disk_format = disk.xpath("driver/@type")[0]

                        with contextlib.suppress(Exception):
                            disk_cache = disk.xpath("driver/@cache")[0]

                        with contextlib.suppress(Exception):
                            disk_io = disk.xpath("driver/@io")[0]

                        with contextlib.suppress(Exception):
                            disk_discard = disk.xpath("driver/@discard")[0]

                        with contextlib.suppress(Exception):
                            disk_zeroes = disk.xpath("driver/@detect_zeroes")[0]

                        with contextlib.suppress(Exception):
                            backing_file = disk.xpath("backingStore/source/@file")[0]

                        with contextlib.suppress(ValueError):  # set_disk_limit's; 0: none
                            iops = int(disk.findtext("iotune/total_iops_sec") or 0)
                            mibps = int(disk.findtext("iotune/total_bytes_sec") or 0) // 2**20
                            iotune_custom = custom_iotune(disk)

                        readonly = bool(disk.xpath("readonly"))
                        shareable = bool(disk.xpath("shareable"))
                        serial = (
                            disk.xpath("serial")[0].text
                            if disk.xpath("serial")
                            else None
                        )

                        details = self._volume_details(src_file)
                        if details:
                            volume, disk_size, used_size, storage = details
                        else:
                            volume = src_file
                            # a disk no pool holds: libvirt reads its size from the file or device,
                            # named by its path: a target names the running VM's disk, which may
                            # be another file than the one saved for its next start (that one: unknown)
                            with contextlib.suppress(libvirtError):
                                disk_size, used_size = self.instance.blockInfo(src_file)[:2]
                    except Exception as e:
                        logger.warning("Disk %s of %s not fully read: %s", dev, self.instance.name(), e)
                    finally:
                        result.append(
                            {
                                "dev": dev,
                                "bus": bus,
                                "image": volume,
                                "storage": storage,
                                "path": src_file,
                                "format": disk_format,
                                "backing_file": backing_file,
                                "size": disk_size,
                                "used": used_size,
                                "cache": disk_cache,
                                "io": disk_io,
                                "discard": disk_discard,
                                "detect_zeroes": disk_zeroes,
                                "readonly": readonly,
                                "shareable": shareable,
                                "serial": serial,
                                "iops": iops,
                                "mibps": mibps,
                                "iotune_custom": iotune_custom,
                            }
                        )
            return result

        flags = VIR_DOMAIN_XML_INACTIVE | VIR_DOMAIN_XML_SECURE if config else 0
        return util.get_xml_path(self._XMLDesc(flags), func=disks)

    def set_disk_limit(self, dev, iops, bytes_sec):
        """Limits disk dev to iops and bytes_sec, reads and writes together (0: no limit), in each
        definition that has it: the running VM's, at once, and the one for its next start. Refused
        for tuning set in the XML (custom_iotune), and for a disk the next start changes."""
        if not self.instance.isActive() and self.instance.hasManagedSaveImage(0):
            # it would resume with the saved definition, and its limit then
            raise util.OperationError(gettext_noop("The VM has a saved state: start it, then set the limit"))
        flags, sources = 0, set()
        for affect, has, xml_flags in ((VIR_DOMAIN_AFFECT_LIVE, self.instance.isActive(), 0),
                                       (VIR_DOMAIN_AFFECT_CONFIG, self.instance.isPersistent(), VIR_DOMAIN_XML_INACTIVE)):
            disk = etree.fromstring(self.instance.XMLDesc(xml_flags)).xpath(
                "devices/disk[@device='disk'][target/@dev=$dev]", dev=dev) if has else []
            if not disk:
                continue
            if custom_iotune(disk[0]):
                raise util.OperationError(gettext_noop("The I/O tuning of %(dev)s is set in the VM's XML: change it there"),
                                          dev=dev)
            sources.add(disk_source(disk[0]))
            flags |= affect
        if not flags:
            raise util.OperationError(gettext_noop("The VM has no disk %(dev)s"), dev=dev)
        if len(sources) > 1:
            raise util.OperationError(gettext_noop("%(dev)s is another disk from the next start: set its limit then"),
                                      dev=dev)
        self.instance.setBlockIoTune(dev, {"total_iops_sec": iops, "total_bytes_sec": bytes_sec}, flags)

    def _volume_details(self, path):
        """(name, capacity, allocation, pool name) of the volume at path, or
        None when no pool holds it."""

        def read():
            try:
                vol = self.get_volume_by_path(path)
                info = vol.info()
                return vol.name(), info[1], info[2], vol.storagePoolLookupByVolume().name()
            except libvirtError:
                return None

        return self._cached(("volume", path), read)

    def get_media_devices(self, config=False):
        def disks(doc):
            result = []
            for media in doc.xpath("/domain/devices/disk[@device='cdrom']"):
                dev = media.xpath("target/@dev")
                bus = media.xpath("target/@bus")
                src_file = media.xpath("source/@file")
                src_file = src_file[0] if src_file else None
                details = self._volume_details(src_file) if src_file else None
                volume, _, _, storage = details or (None, None, None, None)
                result.append(
                    {
                        "dev": dev[0] if dev else None,
                        "image": volume,
                        "storage": storage,
                        "path": src_file,
                        "bus": bus[0] if bus else None,
                    }
                )
            return result

        return util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), func=disks)

    def get_bootmenu(self, config=False):
        menu = util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/os/bootmenu/@enable")
        return menu == "yes"

    def set_bootmenu(self, flag):
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        os = tree.find("os")
        menu = os.find("bootmenu")

        if menu is None:
            bootmenu = etree.fromstring("<bootmenu enable='yes'/>")
            os.append(bootmenu)
            menu = os.find("bootmenu")

        if flag == 0:  # Disable
            menu.attrib["enable"] = "no"
        elif flag == 1:  # Enable
            menu.attrib["enable"] = "yes"
        elif flag == -1:  # Remove
            os.remove(menu)
        else:
            raise Exception(
                "Unknown boot menu option, please choose one of 0:disable, 1:enable, -1:remove"
            )

        xmldom = etree.tostring(tree).decode()
        self._defineXML(xmldom)

    def get_bootorder(self, config=False):
        boot_order = {}
        dev_type = target = None
        tree = ElementTree.fromstring(self._XMLDesc(PERSISTENT_XML if config else 0))
        os = tree.find("os")
        boot = os.findall("boot")

        for idx, b in enumerate(boot):
            dev = b.get("dev")
            if dev == "cdrom":
                target = "cdrom"
                dev_type = "file"
            elif dev == "fd":
                target = "floppy"
                dev_type = "file"
            elif dev == "hd":
                target = "disk"
                dev_type = "file"
            elif dev == "network":
                target = "network"
                dev_type = "network"
            boot_order[idx] = {"type": dev_type, "dev": dev, "target": target}

        devices = tree.find("devices")
        for dev in devices:
            dev_target = None
            boot_dev = dev.find("boot")
            if boot_dev is not None:
                idx = boot_dev.get("order")
                dev_type = dev.get("type")
                dev_device = dev.get("device")

                if dev.tag == "disk":  # file, block, volume or network
                    dev_target = dev.find("target").get("dev")

                elif dev.tag == "interface":  # network, bridge or direct
                    dev_device = "network"
                    dev_target = dev.find("mac").get("address")
                # pass dev_type usb
                boot_order[int(idx) - 1] = {
                    "type": dev_type,
                    "dev": dev_device,
                    "target": dev_target,
                }

        return boot_order

    def set_bootorder(self, devorder):
        if not devorder:
            return

        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        # the order lists disks, CD-ROM drives and NICs: it does not drop another device's place
        if tree.xpath("./devices/*[not(self::disk[@device='disk' or @device='cdrom'] or self::interface)]/boot"):
            raise util.OperationError(gettext_noop("A device other than a disk or NIC is in the boot order: change it in the XML editor"))
        # it replaces the order by device type and every device's place
        for boot in tree.xpath("./os/boot | ./devices/*/boot"):
            boot.getparent().remove(boot)

        for idx, dev in devorder.items():
            order = etree.fromstring("<boot order='{}'/>".format(idx + 1))
            if dev["type"] in ("disk", "cdrom"):
                devices = tree.xpath("./devices/disk[@device=$device][target/@dev=$dev]", device=dev["type"], dev=dev["dev"])
            elif dev["type"] == "network":  # any NIC type: network, bridge, direct
                devices = tree.xpath("./devices/interface[mac/@address=$mac]", mac=dev["dev"])
            else:
                raise util.OperationError(gettext_noop("Invalid Device Type for boot order"))
            # nothing is defined until every choice is found: the order above is cleared
            if not devices:
                raise util.OperationError(gettext_noop("Boot device %(dev)s is not in the definition"), dev=dev['dev'])
            for d in devices:
                d.append(order)
        self._defineXML(etree.tostring(tree).decode())


    def set_vcpu(self, cpu_id, enabled):
        """Turns a hotpluggable vCPU of the active VM on or off, now and for its next start."""
        self.instance.setVcpu(str(cpu_id), enabled, VIR_DOMAIN_AFFECT_LIVE | VIR_DOMAIN_AFFECT_CONFIG)

    @staticmethod
    def _hotplug_vcpus(enabled):
        """<vcpus> with the first enabled vCPUs on at boot; libvirt adds the
        rest up to the maximum as disabled hotpluggable vCPUs."""
        vcpus = etree.Element("vcpus")
        etree.SubElement(vcpus, "vcpu", id="0", enabled="yes", hotpluggable="no", order="1")
        for i in range(1, enabled):
            etree.SubElement(vcpus, "vcpu", id=str(i), enabled="yes", hotpluggable="yes", order=str(i + 1))
        return vcpus

    def set_vcpu_hotplug(self, status, vcpus_hotplug=0):
        """vcpus_hotplug: the vCPUs enabled at boot, 0 keeps the current ones;
        libvirt adds the rest up to the maximum as disabled hotpluggable vCPUs"""
        vcpus_hotplug = self.get_cur_vcpu() if vcpus_hotplug == 0 else vcpus_hotplug
        if self.get_status() == 5:  # shutoff
            if status:
                tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
                vcpus = tree.xpath("/domain/vcpus")
                if not vcpus:
                    tree.append(self._hotplug_vcpus(vcpus_hotplug))
                    self._defineXML(etree.tostring(tree).decode())
            else:
                tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
                vcpus = tree.xpath("/domain/vcpus")
                for vcpu in vcpus:
                    parent = vcpu.getparent()
                    parent.remove(vcpu)
                    self._defineXML(etree.tostring(tree).decode())
        else:
            raise util.OperationError(
                gettext_noop("Shut the VM down, then turn vCPU hot plug on")
            )

    def mem_usage(self):
        mem_usage = {}
        if self.get_status() == 1:
            mem_stats = self.instance.memoryStats()
            rss = mem_stats["rss"] if "rss" in mem_stats else 0
            total = mem_stats["actual"] if "actual" in mem_stats else 0
            # Balloon statistics may be absent even when RSS is known.
            guest, usable = mem_stats.get("available"), mem_stats.get("usable")
            if guest and usable is not None and 0 <= usable <= guest:
                mem_usage.update(guest_total=guest, guest_used=guest - usable)

            mem_usage["used"] = rss
            mem_usage["total"] = total
        else:
            mem_usage["used"] = 0
            mem_usage["total"] = 0
        return mem_usage

    def usage(self, previous=None):
        """
        CPU (percent of the host), disk read/write bytes and network rx/tx
        bits per second, for the stats view. With previous, the "sample" of an
        earlier answer, they are averages since then and nothing waits; without
        a usable one, over one second. A sample is usable for the same run of
        the VM (domain ID) on a host with the same CPUs and devices, at most
        USAGE_MAX_WINDOW seconds old. A value the host does not report (-1) or
        whose counter went back is None.
        """
        tree = ElementTree.fromstring(self._XMLDesc(0))
        disks = []
        for disk in tree.findall("devices/disk"):
            source, target = disk.find("source"), disk.find("target")
            if (
                disk.get("device") == "disk"
                and source is not None
                and any(source.get(name) for name in ("protocol", "file", "dev", "volume"))
                and target is not None
                and target.get("dev")
            ):
                disks.append(target.get("dev"))  # blockStats takes the target name
        # all NICs, known by their MAC; one without a target is not measured
        nics = []
        for nic in tree.findall("devices/interface"):
            mac, target = nic.find("mac"), nic.find("target")
            nics.append([
                "" if mac is None else mac.get("address", ""),
                "" if target is None else target.get("dev", ""),
            ])

        if self.get_status() != 1:
            return {
                "cpu": 0,
                "disks": [{"dev": dev, "rd": 0, "wr": 0} for dev in disks],
                "nics": [{"mac": mac, "rx": 0, "tx": 0} for mac, target in nics],
            }

        key = [self.instance.ID(), self.host_info[2], disks, nics]
        unread = [-1, -1]

        def read():
            # one call for the CPU time and every disk's and NIC's counters
            [(_dom, stats)] = self.wvm.domainListGetStats([self.instance], USAGE_STATS)

            def counters(kind, names):
                """{device name: [its counters]} of stats' kind (block, net); -1 for one not reported."""
                return {stats.get(f"{kind}.{i}.name"): [stats.get(f"{kind}.{i}.{name}", -1) for name in names]
                        for i in range(stats.get(f"{kind}.count", 0))}

            blocks = counters("block", ("rd.bytes", "wr.bytes"))
            links = counters("net", ("rx.bytes", "tx.bytes"))
            return [
                # a driver without these stats (libvirt's test driver) still has info()
                stats["cpu.time"] if "cpu.time" in stats else self.instance.info()[4],
                [blocks.get(dev, unread) for dev in disks],
                [links.get(target, unread) if target else unread for _, target in nics],
                time.monotonic(),
            ]

        def rates(before, after):
            seconds = after[3] - before[3]
            if before[0] > after[0] or not 0 < seconds <= USAGE_MAX_WINDOW:
                return None
            return {
                "cpu": 100 * (after[0] - before[0]) / (seconds * key[1] * 10**9),
                "disks": [
                    {"dev": dev, "rd": _rate(old[0], new[0], seconds), "wr": _rate(old[1], new[1], seconds)}
                    for dev, old, new in zip(disks, before[1], after[1])
                ],
                "nics": [
                    {"mac": mac, "rx": _rate(old[0], new[0], seconds, 8), "tx": _rate(old[1], new[1], seconds, 8)}
                    for (mac, target), old, new in zip(nics, before[2], after[2])
                ],
                "window": seconds,
            }

        counters = read()
        usage = None
        if previous is not None and previous.get("key") == key:
            usage = rates(previous["counters"], counters)
        if usage is None:
            before = counters
            time.sleep(1)
            counters = read()
            # None everywhere if the VM restarted meanwhile
            usage = rates(before, counters) or {
                "cpu": None,
                "disks": [{"dev": dev, "rd": None, "wr": None} for dev in disks],
                "nics": [{"mac": mac, "rx": None, "tx": None} for mac, target in nics],
                "window": None,
            }
        usage["sample"] = {"key": key, "counters": counters}
        return usage


    def get_video_model(self, config=False):
        """:return only primary video card"""
        xml = self._XMLDesc(PERSISTENT_XML if config else VIR_DOMAIN_XML_SECURE)
        tree = etree.fromstring(xml)
        video_models = tree.xpath("/domain/devices/video/model")
        for model in video_models:
            if model.get("primary") == "yes" or len(video_models) == 1:
                return model.get("type")

    def set_video_model(self, model):
        """Changes only the primary video card, which stays the primary one;
        the old model's memory and head settings go with it."""
        xml = self._XMLDesc(PERSISTENT_XML)
        tree = etree.fromstring(xml)
        video_models = tree.xpath("/domain/devices/video/model")
        for video_model in video_models:
            if video_model.get("primary") == "yes" or len(video_models) == 1:
                parent = video_model.getparent()
                parent.remove(video_model)
                new_model = etree.SubElement(parent, "model", type=model)
                if video_model.get("primary"):
                    new_model.set("primary", video_model.get("primary"))
                self._defineXML(etree.tostring(tree).decode())
                return
        raise util.OperationError(gettext_noop("The VM has no video card"))

    def cpu_options(self, tree):
        from vrtManager.create import cpu_choices

        cpu = tree.find("cpu")
        current = ""
        if cpu is not None:
            current = cpu.get("mode", "custom")
            if current == "custom":
                current = cpu.findtext("model", "")
        guest = tree.find("os/type")
        if guest is None or not guest.get("arch") or not guest.get("machine"):
            return {"current": current, "choices": []}
        args = guest.get("arch"), guest.get("machine")
        modes = self.get_cpu_modes(*args)
        models = self.get_cpu_custom_types(*args) if "custom" in modes else []
        choices = cpu_choices({"cpu_modes": modes, "cpu_custom_models": models})
        return {"current": current, "choices": list(choices)}

    def set_cpu_type(self, choice):
        """False when the VM's next start has this type already."""
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        options = self.cpu_options(tree)
        if choice and choice == options["current"]:
            return False
        if not choice or choice not in options["choices"]:
            raise util.OperationError(gettext_noop("Choose a different CPU type supported by this host."))
        self._put_cpu(tree, choice)
        self._defineXML(etree.tostring(tree).decode())
        return True

    @staticmethod
    def _put_cpu(tree, choice):
        """Gives the VM of tree a CPU mode of libvirt's or a CPU model."""
        from vrtManager.create import CPU_MODES

        cpu = tree.find("cpu")
        if cpu is None:
            cpu = etree.SubElement(tree, "cpu")
        for key in ("match", "check", "migratable"):
            cpu.attrib.pop(key, None)
        for child in list(cpu):
            if child.tag in ("model", "vendor") or (child.get("mode") == "passthrough" and choice not in ("host-passthrough", "maximum")):
                cpu.remove(child)  # the host's caches and address width go with its own CPU only
        if choice in CPU_MODES:
            cpu.set("mode", choice)
        else:
            cpu.set("mode", "custom")
            cpu.set("match", "exact")
            model = etree.Element("model", fallback="forbid")
            model.text = choice
            cpu.insert(0, model)

    def resize_cpu(self, cur_vcpu, vcpu):
        """The current and maximum vCPUs of the VM's next start. A CPU topology
        fixes the maximum: libvirt refuses another one."""
        topology = etree.fromstring(self._XMLDesc(PERSISTENT_XML)).find("cpu/topology")
        if topology is not None:
            count = math.prod(int(value) for key, value in topology.attrib.items()
                              if key in ("sockets", "dies", "clusters", "cores", "threads"))
            if count != int(vcpu):
                raise util.OperationError(gettext_noop("The VM's CPU topology has %(count)s vCPUs: change it in the "
                                                       "XML editor to set another maximum"), count=count)
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        vcpu_elem = tree.find("vcpu")
        vcpu_elem.text = vcpu
        vcpu_elem.set("current", cur_vcpu)
        # hotplug settings are of the old count: made again for the new one,
        # in the same definition, so a refused one leaves them as they were
        hotplug = tree.find("vcpus")
        if hotplug is not None:
            tree.replace(hotplug, self._hotplug_vcpus(int(cur_vcpu)))
        self._defineXML(etree.tostring(tree).decode())

    def resize_mem(self, cur_memory, memory):
        """The current and maximum memory (MiB) of the VM. An active one (running, paused, ...) gets
        another maximum at its next start, and its current memory now if its own maximum allows it;
        a paused guest's balloon driver applies that once it is resumed."""
        memory = int(memory) * 1024
        cur_memory = int(cur_memory) * 1024
        if self.instance.isActive():
            now = int(etree.fromstring(self._XMLDesc(0)).findtext("memory"))
            later = int(etree.fromstring(self._XMLDesc(PERSISTENT_XML)).findtext("memory"))
            if cur_memory <= now:
                self.set_memory(cur_memory, VIR_DOMAIN_AFFECT_LIVE)
            if memory == later:
                self.set_memory(cur_memory, VIR_DOMAIN_AFFECT_CONFIG)
                return

        xml = self._XMLDesc(PERSISTENT_XML)
        tree = etree.fromstring(xml)

        mem_elem = tree.find("memory")
        mem_elem.text = str(memory)
        cur_mem_elem = tree.find("currentMemory")
        cur_mem_elem.text = str(cur_memory)

        new_xml = etree.tostring(tree).decode()
        self._defineXML(new_xml)


    def paths_used_by_other_domains(self, own=()):
        """Paths another domain uses (see paths_in_use). The volumes in own
        are this VM's: their backing files do not count."""
        return self.paths_in_use(self.instance.UUIDString(), own)

    def split_disk_paths_by_use(self, elsewhere=None, *, retain=None):
        """This VM's disk paths, split into (only this VM, also used by another
        domain). Its disks are those it runs with and those of its next start.
        With external snapshots, the files below a disk that the snapshots
        were taken on, and their memory files, are the VM's too, and so is its
        cloud-init seed, in a CD-ROM drive or ejected. elsewhere(own): the
        paths of these that other hosts use."""
        self.refresh_instance_pools()
        own = []
        disks = self.get_disk_devices() + self.get_disk_devices(config=True)
        for disk in disks:
            if disk["path"] and disk["path"] not in own:
                own.append(disk["path"])
        own += self._snapshot_chain_files(own)
        seed = self._seed_path()
        if seed:
            own.append(seed)
        used_elsewhere = self.paths_used_by_other_domains(own)
        if elsewhere:
            used_elsewhere |= elsewhere(own)
        retained = retain(disks, own) if retain else set()
        used_elsewhere |= retained
        # a kept file keeps the files below it
        for path in [path for path in own if path in used_elsewhere]:
            while (path := self.backing_path(path)) and path not in used_elsewhere:
                used_elsewhere.add(path)
        def below(path):
            """How many files the path grows from: an overlay is deleted before
            the files it needs, so one that cannot be deleted keeps them."""
            seen = set()
            while (path := self.backing_path(path)) and path not in seen:
                seen.add(path)
            return len(seen)

        return (
            sorted((path for path in own if path not in used_elsewhere), key=below, reverse=True),
            [path for path in own if path in used_elsewhere and path not in retained],
        )

    def _seed_path(self):
        """The path of this VM's cloud-init seed (cidata-<uuid>.iso) in an active pool, or None."""
        name = f"cidata-{self.get_uuid()}.iso"
        for pool in self.wvm.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
            vol = self._find_volume(pool, name)
            if vol is not None:
                return vol.path()
        return None


    def get_managed_save_image(self):
        return self.instance.hasManagedSaveImage(0)

    def get_wvmStorage(self, pool):
        return wvmStorage(self.host, self.login, self.passwd, self.conn, pool)

    def get_wvmStorages(self):
        return wvmStorages(self.host, self.login, self.passwd, self.conn)

    def refresh_instance_pools(self):
        """Refresh the pools whose target directory holds one of the VM's
        disks; a disk outside every pool has none to refresh."""
        target_paths = {os.path.dirname(disk["path"]) for disk in self.get_disk_devices() if disk.get("path")}
        storages = self.get_wvmStorages()
        for target_path in target_paths:
            pool = storages.get_pool_by_target(target_path)
            if pool is not None:
                pool.refresh(0)


    def drop_checkpoint_metadata(self):
        """The backups' checkpoints (molnheim-) of a shut-off VM forgotten, as
        libvirt deletes bitmaps only of a running one: the next scheduled
        backup is full, and removes the bitmaps left (prune_checkpoints)."""
        for checkpoint in self.instance.listAllCheckpoints(0):
            if checkpoint.getName().startswith("molnheim-"):
                checkpoint.delete(VIR_DOMAIN_CHECKPOINT_DELETE_METADATA_ONLY)

    def begin_clone_backup(self, targets, incremental=None, checkpoint=None):
        """Starts libvirt's push backup of the targets' disks into their
        volumes: of the blocks changed since the checkpoint incremental only,
        when given, and making the checkpoint checkpoint of the disks, when
        given. The VM keeps running when the guest shuts down meanwhile."""
        disks = "".join(
            f"<disk name='{util.xml_escape(t['dev'])}' backup='yes' type='file'>"
            f"<target file='{util.xml_escape(t['path'])}'/><driver type='{util.xml_escape(t['format'])}'/></disk>"
            for t in targets
        )
        since = f"<incremental>{util.xml_escape(incremental)}</incremental>" if incremental else ""
        checkpoint_xml = None
        if checkpoint:
            checkpoint_xml = (f"<domaincheckpoint><name>{util.xml_escape(checkpoint)}</name><disks>"
                              + "".join(f"<disk name='{util.xml_escape(t['dev'])}'/>" for t in targets)
                              + "</disks></domaincheckpoint>")
        self.instance.backupBegin(
            f"<domainbackup mode='push'>{since}<disks>{disks}</disks></domainbackup>",
            checkpoint_xml,
            VIR_DOMAIN_BACKUP_BEGIN_REUSE_EXTERNAL | VIR_DOMAIN_BACKUP_BEGIN_PRESERVE_SHUTDOWN_DOMAIN,
        )

    def backup_targets(self):
        """The target paths of the running backup; None when none runs, also
        when the domain stopped (a guest that shut down during its backup
        stops when the backup ends: PRESERVE_SHUTDOWN_DOMAIN)."""
        if not self.instance.isActive():
            return None
        try:
            xml = self.instance.backupGetXMLDesc(0)
        except libvirtError as err:
            if err.get_error_code() in (VIR_ERR_NO_DOMAIN_BACKUP, VIR_ERR_OPERATION_INVALID):
                return None
            raise
        return set(etree.fromstring(xml).xpath("disks/disk/target/@file"))

    def backup_progress(self):
        """(bytes copied, bytes to copy) of the running backup; None when
        none runs."""
        if not self.instance.isActive():
            return None
        try:
            stats = self.instance.jobStats(0)
        except libvirtError as err:
            if err.get_error_code() == VIR_ERR_OPERATION_INVALID:  # stopped since: its backup ended
                return None
            if err.get_error_code() == VIR_ERR_OPERATION_TIMEOUT:  # its QEMU is slow to answer: the backup goes on
                return getattr(self, "_backup_progress", (0, 0))
            raise
        if (
            stats.get("type", VIR_DOMAIN_JOB_NONE) == VIR_DOMAIN_JOB_NONE
            or stats.get("operation") != VIR_DOMAIN_JOB_OPERATION_BACKUP
        ):
            return None
        self._backup_progress = stats.get("disk_processed", 0), stats.get("disk_total", 0)
        return self._backup_progress

    def copying_disks(self, devs):
        """Those of devs the running backup still copies."""
        return [dev for dev in devs if self.instance.blockJobInfo(dev, 0)]

    def set_copy_speed(self, dev, bytes_a_second):
        """At most this for the disk's part of the running backup; 0: no limit."""
        self.instance.blockJobSetSpeed(dev, bytes_a_second, VIR_DOMAIN_BLOCK_JOB_SPEED_BANDWIDTH_BYTES)

    def backup_result(self):
        """(success, libvirt's error) of the completed backup, kept for later
        reads; None when libvirt has no completed backup."""
        stats = self.instance.jobStats(VIR_DOMAIN_JOB_STATS_COMPLETED | VIR_DOMAIN_JOB_STATS_KEEP_COMPLETED)
        if stats.get("operation") != VIR_DOMAIN_JOB_OPERATION_BACKUP or "success" not in stats:
            return None
        return bool(stats["success"]), stats.get("errmsg") or ""

    def discard_backup_result(self):
        """Drops the result libvirt keeps of the VM's last completed job, so
        a later backup_result() can only be of a backup started after this."""
        self.instance.jobStats(VIR_DOMAIN_JOB_STATS_COMPLETED)

    def abort_backup(self):
        self.instance.abortJob()

    def screenshot(self):
        """The running or paused VM's screen as libvirt gives it: (MIME type, bytes); PNG from
        libvirt 9.x with QEMU 7.1 on, PPM before."""
        stream = self.wvm.newStream(0)
        try:
            mime = self.instance.screenshot(stream, 0, 0)
            data = bytearray()
            stream.recvAll(lambda _stream, chunk, buffer: buffer.extend(chunk), data)
            stream.finish()
        except libvirtError:
            with contextlib.suppress(libvirtError):
                stream.abort()
            raise
        return mime, bytes(data)

    def fstrim(self):
        """Has the guest agent trim the free space of each mounted file system, waiting
        FSTRIM_TIMEOUT seconds at most: [{"path", "trimmed": bytes or None, "error": text or None}].
        The image files shrink only for disks whose discard mode is unmap."""
        self.ping_agent()
        answer = agent_command(self.instance, "guest-fstrim", timeout=FSTRIM_TIMEOUT)
        paths = answer.get("paths") if isinstance(answer, dict) else None
        return [{"path": str(p["path"]), "trimmed": p.get("trimmed") if type(p.get("trimmed")) is int else None,
                 "error": str(p["error"]) if p.get("error") else None}
                for p in paths or [] if isinstance(p, dict) and p.get("path")]

    def ping_agent(self):
        """A frozen or dead agent fails here in AGENT_TIMEOUT seconds. The
        freeze that follows is libvirt's, without a timeout: a timed freeze
        could still end in the guest after its thaw failed, leaving the guest
        frozen."""
        agent_command(self.instance, "guest-ping")

    def fs_freeze(self):
        self.ping_agent()
        self.instance.fsFreeze(None, 0)

    def fs_thaw(self):
        self.instance.fsThaw(None, 0)


    def _usb_hostdevs(self, xml_flags):
        """(element, selector) of each USB host device of a definition. The
        selector (usb_selector) is read from the migratable XML, the only one
        that marks the addresses libvirt resolved for a running VM."""
        elements = etree.fromstring(self._XMLDesc(xml_flags)).xpath(USB_HOSTDEVS)
        marked = etree.fromstring(self._XMLDesc(xml_flags | VIR_DOMAIN_XML_MIGRATABLE)).xpath(USB_HOSTDEVS)
        return [(element, usb_selector(mark.find("source"))) for element, mark in zip(elements, marked)]

    def get_hostdevs(self):
        """The VM's host devices, each once, with whether the running VM has
        it ("now") and whether its next start has it ("next"): USB devices
        by selector (vendor, product, address) and the device the running
        VM holds; PCI devices by address, and whether libvirt manages them
        (takes them from their host drivers); the others (SCSI, mediated, NICs
        that are host devices) by type and address, which the panel does
        not change."""
        usb, pci, others = {}, {}, {}
        for xml_flags, affect in self._definitions():
            where = "now" if affect == VIR_DOMAIN_AFFECT_LIVE else "next"
            for element, selector in self._usb_hostdevs(xml_flags):
                row = usb.setdefault(selector, {"vendor": selector[0], "product": selector[1], "address": selector[2],
                                                "now": None, "next": False})
                if where == "now":
                    held = element.find("source/address")
                    row["now"] = (int(held.get("bus")), int(held.get("device"))) if held is not None else selector[2]
                else:
                    row["next"] = True
            tree = etree.fromstring(self._XMLDesc(xml_flags))
            for address in tree.xpath(PCI_HOSTDEVS + "/source/address"):
                key = pci_address(address.get("domain", "0"), address.get("bus"), address.get("slot"), address.get("function"))
                row = pci.setdefault(key, {"address": key, "now": False, "next": False, "managed": False})
                row[where] = True
                row["managed"] = row["managed"] or address.getparent().getparent().get("managed") == "yes"
            for device in tree.xpath("devices/hostdev[not(@type='usb' or @type='pci')]"
                                     " | devices/interface[@type='hostdev' or actual/@type='hostdev']"):
                if device.tag == "interface" and device.get("type") != "hostdev":
                    source = device.find("actual/source")  # a NIC of a network that gives host devices
                else:
                    source = device.find("source")
                address = source.find("address") if source is not None else None
                if address is not None and address.get("slot") is not None:
                    label = pci_address(address.get("domain", "0"), address.get("bus"), address.get("slot"),
                                        address.get("function"))
                else:  # a mediated device's UUID; a SCSI device as its source
                    label = address.get("uuid", "") if address is not None else ""
                kind = "nic" if device.tag == "interface" else device.get("type", device.get("mode"))
                source_text = " ".join(etree.tostring(source, encoding="unicode").split()) if source is not None else ""
                row = others.setdefault((kind, label or source_text),
                                        {"type": kind, "address": label, "now": False, "next": False})
                row[where] = True
        return list(usb.values()), list(pci.values()), list(others.values())

    def _pci_hostdev(self, address, xml_flags=PERSISTENT_XML):
        """A definition's <hostdev> of the PCI device at address, or None."""
        tree = etree.fromstring(self._XMLDesc(xml_flags))
        for found in tree.xpath(PCI_HOSTDEVS + "/source/address"):
            if pci_address(found.get("domain", "0"), found.get("bus"), found.get("slot"), found.get("function")) == address:
                return found.getparent().getparent()
        return None

    def _pci_running(self):
        """Whether a PCI change goes to the running VM too: True while it
        runs, False while it is shut off. A paused VM, or one with a saved
        state (managed save, which would start without the change), is
        refused."""
        status = self.instance.info()[0]
        if self.instance.hasManagedSaveImage(0) or status not in (VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTOFF):
            raise util.OperationError(gettext_noop("A VM changes its PCI devices while it runs, or is shut off without a saved state"))
        return status == VIR_DOMAIN_RUNNING

    def _pci_outcome(self, address, err):
        """_hostdev_outcome of the PCI device at address."""
        return self._hostdev_outcome(pci_label(address), lambda flags: self._pci_hostdev(address, flags) is not None, err)

    def _usb_outcome(self, selector, err):
        """_hostdev_outcome of the USB device of selector (usb_selector)."""
        return self._hostdev_outcome(usb_selector_label(selector),
                                     lambda flags: any(own == selector for _e, own in self._usb_hostdevs(flags)), err)

    def _hostdev_outcome(self, device, has, err):
        """An OperationError with err and where the host device (its label)
        is now, as has(XMLDesc flags) tells: in the running VM, in its next
        start; the outcome is unknown when the VM cannot be read."""
        try:
            running = self.instance.isActive()
            now = running and has(VIR_DOMAIN_XML_SECURE)
            later = has(PERSISTENT_XML)
        except libvirtError:
            return util.OperationError(gettext_noop("%(err)s; whether the VM has %(device)s now is not known"), err=err, device=device)
        outcome = {
            (False, True): gettext_noop("%(err)s; %(device)s: the VM is not running, its next start has it"),
            (False, False): gettext_noop("%(err)s; %(device)s: the VM is not running, its next start does not have it"),
            (True, True): gettext_noop("%(err)s; %(device)s: the running VM has it, its next start has it"),
            (True, False): gettext_noop("%(err)s; %(device)s: the running VM has it, its next start does not have it"),
            (None, True): gettext_noop("%(err)s; %(device)s: the running VM does not have it, its next start has it"),
            (None, False): gettext_noop(
                "%(err)s; %(device)s: the running VM does not have it, its next start does not have it"),
        }[(now or None) if running else False, later]
        return util.OperationError(outcome, err=err, device=device)

    def add_pci_hostdev(self, address):
        """Gives the VM the host's PCI device at address (0000:05:00.0), for
        its next start and, while it runs, at once: libvirt binds it to
        vfio-pci, and gives it back when the VM stops or lets it go. A hot
        plug that fails says where the device is (the two are not changed
        together)."""
        running = self._pci_running()
        domain, bus, slot_function = address.split(":")
        slot, function = slot_function.split(".")
        hostdev = etree.Element("hostdev", mode="subsystem", type="pci", managed="yes")
        etree.SubElement(etree.SubElement(hostdev, "source"), "address", domain=f"0x{domain}", bus=f"0x{bus}",
                         slot=f"0x{slot}", function=f"0x{function}")
        flags = VIR_DOMAIN_AFFECT_CONFIG | (VIR_DOMAIN_AFFECT_LIVE if running else 0)
        try:
            self.instance.attachDeviceFlags(etree.tostring(hostdev, encoding="unicode"), flags)
        except libvirtError as err:
            if not running:
                raise
            raise self._pci_outcome(address, err) from None

    def delete_pci_hostdev(self, address):
        """Takes the PCI device at address from the VM: from the running VM
        (the guest has to let it go; libvirt waits a few seconds for it) and
        from its next start, each as it has it. Returns True when the guest
        has not let it go yet: it stays in the running VM until it does or
        the VM stops. A failure on a running VM says where the device is."""
        running = self._pci_running()
        live = self._pci_hostdev(address, VIR_DOMAIN_XML_SECURE) if running else None
        saved = self._pci_hostdev(address)
        if live is None and saved is None:
            raise util.OperationError(gettext_noop("The VM has no PCI device %(address)s"), address=address)
        try:
            if live is not None:  # a refusal stops here; a request the guest has not answered goes on
                self.instance.detachDeviceFlags(etree.tostring(live, encoding="unicode"), VIR_DOMAIN_AFFECT_LIVE)
            if saved is not None:
                self.instance.detachDeviceFlags(etree.tostring(saved, encoding="unicode"), VIR_DOMAIN_AFFECT_CONFIG)
            return live is not None and self._pci_hostdev(address, VIR_DOMAIN_XML_SECURE) is not None
        except libvirtError as err:
            if not running:
                raise
            raise self._pci_outcome(address, err) from None

    def add_usb_hostdev(self, vendor, product, address=None):
        """Gives the VM the host's USB device of vendor and product, at
        address (bus, device) when given: the host has more than one of the
        model. Refused without a USB controller, and with a saved state (it
        would start without the change). A hot plug that fails says where
        the device is."""
        self._refuse_saved_usb()
        for xml_flags, _ in self._definitions():
            if not etree.fromstring(self._XMLDesc(xml_flags)).xpath("devices/controller[@type='usb'][not(@model='none')]"):
                raise util.OperationError(gettext_noop("The VM has no USB controller"))
        hostdev = etree.Element("hostdev", mode="subsystem", type="usb", managed="yes")
        source = etree.SubElement(hostdev, "source")
        etree.SubElement(source, "vendor", id=vendor)
        etree.SubElement(source, "product", id=product)
        if address:
            etree.SubElement(source, "address", bus=str(address[0]), device=str(address[1]))
        try:
            self._attach_device(etree.tostring(hostdev, encoding="unicode"))
        except libvirtError as err:
            if not self.instance.isActive():
                raise  # one definition: unchanged
            raise self._usb_outcome(usb_selector(source), err) from None

    def _refuse_saved_usb(self):
        if self.instance.hasManagedSaveImage(0):
            raise util.OperationError(gettext_noop(
                "A VM with a saved state does not change its USB devices: start it, or start it without its saved state"))

    def delete_usb_hostdev(self, selector):
        """Takes the USB host device of selector (usb_selector) from each
        definition that has it, as that definition describes it; one that
        fails says where the device is."""
        self._refuse_saved_usb()
        found = False
        for xml_flags, affect in self._definitions():
            for element, own in self._usb_hostdevs(xml_flags):
                if own == selector:
                    found = True
                    try:
                        self.instance.detachDeviceFlags(etree.tostring(element, encoding="unicode"), affect)
                    except libvirtError as err:
                        raise self._usb_outcome(selector, err) from None
        if not found:
            raise util.OperationError(gettext_noop("The VM has no such USB device"))


    @staticmethod
    def _set_options(tree, options):
        for o in ["title", "description"]:
            option = tree.find(o)
            option_value = options.get(o, "").strip()
            if not option_value:
                if option is not None:
                    tree.remove(option)
            else:
                if option is None:
                    option = etree.SubElement(tree, o)
                option.text = option_value

    def get_rng(self):
        """The persistent definition's RNG device: "virtio" for the panel's
        own (virtio, from the host's /dev/urandom), "custom" for another one,
        None without one."""
        rngs = etree.fromstring(self._XMLDesc(PERSISTENT_XML)).xpath("devices/rng")
        if not rngs:
            return None
        # libvirt adds only its address and alias to the panel's device; a rate or driver makes it another one
        own = "@model='virtio' and backend[@model='random']='/dev/urandom' and not(*[not(self::backend or self::address or self::alias)])"
        if len(rngs) == 1 and rngs[0].xpath(own):
            return "virtio"
        return "custom"

    def set_rng(self, enabled):
        """Adds the panel's virtio RNG device to the persistent definition, or
        removes it; another RNG device is left to the XML editor."""
        if self.get_rng() == "custom":
            raise util.OperationError(gettext_noop("The VM has its own RNG device: change it in the XML editor"))
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        for rng in tree.xpath("devices/rng"):
            rng.getparent().remove(rng)
        if enabled:
            tree.find("devices").append(etree.fromstring(RNG_DEVICE))
        self._defineXML(etree.tostring(tree).decode())

    def get_tpm(self):
        """The persistent definition's TPM: "emulator" for a plain emulated
        TPM 2.0, the panel's own, "custom" for another one, None without one."""
        tpms = etree.fromstring(self._XMLDesc(PERSISTENT_XML)).xpath("devices/tpm")
        if not tpms:
            return None
        # libvirt adds only an alias; encryption, a state path or another
        # backend setting is kept by the XML editor, not dropped by the switch
        own = ("backend[@type='emulator' and (not(@version) or @version='2.0') and not(*)"
               " and not(@*[name()!='type' and name()!='version'])] and not(*[not(self::backend or self::alias)])")
        if len(tpms) == 1 and tpms[0].xpath(own):
            return "emulator"
        return "custom"

    def set_tpm(self, enabled):
        """Adds an emulated TPM 2.0 to the persistent definition, or removes it;
        another TPM is left to the XML editor. Its state stays on the host until
        the VM is undefined, so a TPM added again has it back."""
        if self.get_tpm() == "custom":
            raise util.OperationError(gettext_noop("The VM has its own TPM: change it in the XML editor"))
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        for tpm in tree.xpath("devices/tpm"):
            tpm.getparent().remove(tpm)
        if enabled:
            model = self.get_tpm_model(self.get_arch(), self.get_machine_type())
            if not model:
                raise util.OperationError(gettext_noop("This host offers no TPM 2.0: install swtpm on it"))
            tree.find("devices").append(
                etree.fromstring(f"<tpm model='{model}'><backend type='emulator' version='2.0'/></tpm>"))
        self._defineXML(etree.tostring(tree).decode())

    def get_on_crash(self):
        """What the next start does when the guest crashes; libvirt's default is destroy."""
        return etree.fromstring(self._XMLDesc(PERSISTENT_XML)).findtext("on_crash") or "destroy"

    def has_crash_devices(self):
        """The next start has the device the guest reports a crash through
        (without it on_crash never acts) and a watchdog where its machine
        takes one: what set_on_crash adds."""
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        arch, machine = tree.find("os/type").get("arch"), tree.find("os/type").get("machine")
        return tree.find("devices/panic") is not None and (
            tree.find("devices/watchdog") is not None or not util.takes_watchdog(arch, machine))

    def set_on_crash(self, action):
        """restart or destroy (stop) the VM when the guest crashes or, once it
        arms its watchdog, hangs; from the next start. The VM gets the panic
        device a crash is reported through, and an i6300esb when it has no
        watchdog and its machine takes one (libvirt before 9.1 does not show
        q35's iTCO), when it lacks them."""
        if action not in util.WATCHDOG_ACTIONS:
            raise util.OperationError(gettext_noop("Unknown crash action %(action)s"), action=action)
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        self._crash_action(tree, action)
        self._defineXML(etree.tostring(tree).decode())

    def _crash_action(self, tree, action):
        on_crash = tree.find("on_crash")
        if on_crash is None:
            on_crash = etree.SubElement(tree, "on_crash")
        on_crash.text = action
        arch, machine = tree.find("os/type").get("arch"), tree.find("os/type").get("machine")
        devices = tree.find("devices")
        if devices.find("panic") is None and (model := self.get_panic_model(arch, machine)):
            etree.SubElement(devices, "panic", model=model)
        watchdogs = devices.findall("watchdog")
        if not watchdogs and util.takes_watchdog(arch, machine):
            watchdogs = [etree.SubElement(devices, "watchdog", model="i6300esb")]
        for watchdog in watchdogs:
            watchdog.set("action", util.WATCHDOG_ACTIONS[action])

    def set_options(self, options):
        """
        Function change description, title
        """
        xml = self._XMLDesc(PERSISTENT_XML)
        tree = etree.fromstring(xml)

        self._set_options(tree, options)
        new_xml = etree.tostring(tree).decode()
        self._defineXML(new_xml)

    def set_memory(self, size, flags=0):
        self.instance.setMemoryFlags(size, flags)


    def add_guest_agent(self):
        """Adds the agent channel to the definitions that do not have it."""
        flags = 0
        for xml_flags, affect in self._definitions():
            if not etree.fromstring(self._XMLDesc(xml_flags)).xpath(GUEST_AGENT_CHANNEL):
                flags |= affect
        if flags:
            channel_xml = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"
            self.instance.attachDeviceFlags(channel_xml, flags)

    def remove_guest_agent(self):
        for xml_flags, affect in self._definitions():
            tree = etree.fromstring(self._XMLDesc(xml_flags))
            for target in tree.xpath(GUEST_AGENT_CHANNEL):
                channel_xml = etree.tostring(target.getparent()).decode()
                self.instance.detachDeviceFlags(channel_xml, affect)

    def get_guest_agent(self, config=False):
        def _get_agent(doc):
            """
            Return agent channel object if it is defined.
            """
            for channel in doc.xpath("/domain/devices/channel"):
                ch_type = channel.get("type")
                target = channel.find("target")
                target_name = target.get("name")
                if ch_type == "unix" and target_name == "org.qemu.guest_agent.0":
                    return channel
            return None

        return util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), func=_get_agent)

    def check_not_windows(self):
        """Windows has no root account, and its agent takes no crypt(3) hash
        and no SSH keys: refused in words, not with the agent's error."""
        try:
            osinfo = agent_command(self.instance, "guest-get-osinfo")
        except libvirtError as err:
            if err.get_error_code() == VIR_ERR_AGENT_COMMAND_FAILED:
                return  # an agent without the command, or with it disabled: not known to be Windows
            if err.get_error_code() == VIR_ERR_AGENT_COMMAND_TIMEOUT:  # not the change's timeout, which may still run
                raise util.OperationError(gettext_noop("The guest agent did not answer in time; nothing was changed")) from err
            raise
        if osinfo.get("id") == "mswindows":
            raise util.OperationError(gettext_noop("The VM runs Windows: its guest agent sets no root password or SSH key"))

    def set_user_password(self, user, crypted):
        """Set a user's password in the running guest through its agent;
        crypted is a crypt(3) hash."""
        self.check_not_windows()
        password = base64.b64encode(crypted.encode()).decode()
        agent_command(self.instance, "guest-set-user-password", {"username": user, "password": password, "crypted": True})

    def add_authorized_key(self, user, key):
        """Add an SSH public key to the user's authorized keys in the running
        guest through its agent."""
        self.check_not_windows()
        agent_command(self.instance, "guest-ssh-add-authorized-keys", {"username": user, "keys": [key], "reset": False})

    def is_agent_ready(self):
        """
        Return connected state of an agent.
        """
        # we need to get a fresh agent channel object on each call so it
        # reflects the current state
        dev = self.get_guest_agent()
        if dev is not None:
            states = dev.xpath("target/@state")
            state = states[0] if len(states) > 0 else ""
            if state == "connected":
                return True
            return False
