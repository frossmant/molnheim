"""A VM made from an export of VMware: an OVA, an OVF or a VMDK in a storage pool of the host. The host reads and converts it (vmware_disk);
nothing is installed there but qemu-img, which every KVM host has. The VM is then made as any other (jobs.CreateInstance)."""
import json
import posixpath
import re
import select
import subprocess
import tempfile
import time
from pathlib import Path
from shlex import quote

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop
from django.views.decorators.http import require_http_methods
from libvirt import VIR_ERR_NO_DOMAIN, libvirtError
from lxml import etree

from admin.decorators import superuser_only
from appsettings.settings import app_settings
from computes import inventory as fleet_tree
from computes.models import Cluster, Compute
from computes.remote import ssh
from molnheim.middleware import error_text, leave_panel, panel_form
from operations import claims, jobs
from operations.jobs import Cancelled, register
from operations.models import Claim
from operations.utils import busy_message
from storages.models import managed_pool
from vmbackups.models import BackupTargetPool
from vrtManager import util
from vrtManager.connection import CONN_SSH
from vrtManager.create import wvmCreate

from .setup import tag_names
from .forms import GUEST_PROFILES
from .jobs import CreateInstance, _import_names
from .own_vm import default_machine, own_params
from .utils import in_mib

ENDINGS = (".ova", ".ovf", ".vmdk")
LOOK = 90  # seconds
MOST = 16  # disks and network cards
SAFE, VIRTIO = "safe", "virtio"


# -- the host ----------------------------------------------------------------

def _command(compute):
    script = quote(Path(__file__).with_name("vmware_disk.py").read_text(encoding="utf-8"))
    run = f"python3 -c 'import sys; sys.exit(exec(sys.argv[1]))' {script}"
    shell = f'export LC_ALL=C PATH="$PATH:/usr/sbin:/sbin"; if [ "$(id -u)" = 0 ]; then exec {run}; else exec sudo -n {run}; fi'
    if compute.type != CONN_SSH:
        return ["sh", "-c", shell]
    try:
        return [*ssh(compute)[:-2], f"exec sh -c {quote(shell)}"]
    except ValidationError as err:
        raise util.OperationError(gettext_noop("The host's address or login is not valid")) from err


def ask(compute, data, seconds, at_progress=None):
    """The host's answer to a request. at_progress(percent or None) is called at least each two seconds and may raise: the host then stops."""
    until = time.monotonic() + seconds
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(_command(compute), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, bufsize=0)
        try:
            try:
                process.stdin.write(json.dumps(data).encode() + b"\n")
            except BrokenPipeError:
                pass  # its error says why
            text = b""
            while True:
                if time.monotonic() > until:
                    raise util.OperationError(gettext_noop("The host did not finish in time"))
                percent = None
                if select.select([process.stdout], [], [], 2)[0]:
                    chunk = process.stdout.read(65536)
                    if not chunk:
                        break
                    text += chunk
                    *lines, text = text.split(b"\n")
                    for line in lines:
                        if line.startswith(b"@reply "):
                            reply = json.loads(line[7:])
                            if reply["return"] != "success":
                                raise util.OperationError(gettext_noop("%(host)s: %(error)s"), host=compute.name, error=reply["message"])
                            return reply
                        if line.startswith(b"@progress "):
                            percent = int(line[10:])
                if at_progress:
                    at_progress(percent)
            process.wait(10)
        finally:
            process.stdin.close()  # the host stops what it still does
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdout.close()
        errors.seek(0)
        said = errors.read(4096).decode("utf-8", "replace").strip().splitlines()
    if any("sudo" in line for line in said):
        raise util.OperationError(gettext_noop("The panel's SSH user on the host must be root, or allowed to run python3 by sudo without a password"))
    raise util.OperationError(gettext_noop("The host could not be asked over SSH: %(err)s"), err=said[-1] if said else process.returncode)


# -- what an OVF says --------------------------------------------------------

def _under(node, name):
    return node.xpath(".//*[local-name()=$name]", name=name)


def _attribute(node, name):
    return next((value for key, value in node.attrib.items() if etree.QName(key).localname == name), "")


def _unit(text):
    """Bytes of an OVF's unit: "byte * 2^20", "MegaBytes" or nothing, which is MiB for memory."""
    text = (text or "").replace(" ", "").lower()
    if found := re.fullmatch(r"bytes?\*2\^(\d{1,2})", text):
        return 2 ** int(found[1])
    return {"bytes": 1, "byte": 1, "kilobytes": 2**10, "kb": 2**10, "gigabytes": 2**30, "gb": 2**30}.get(text, 2**20)


def _number(text, default):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return default


def profile_of(kind):
    """The operating system (GUEST_PROFILES) an OVF's words mean."""
    kind = kind.lower().replace(" ", "")
    if "win" in kind and "darwin" not in kind:
        return "windows2025" if "2025" in kind else "windows2022" if "2022" in kind or "2019srvnext" in kind else "windows"
    known = dict(GUEST_PROFILES)
    for word, start in ((r"sles|suselinuxenterprise(?:server)?", "sles"), (r"rhel|redhatenterpriselinux", "rhel")):
        if found := re.search(rf"(?:{word})_?(\d+)", kind):
            if start + found[1] in known:
                return start + found[1]
    return "linux"


def described(text):
    """{name, vcpu, memory (MiB), cards: [their networks], disks: [the files, in order], profile, uefi, secure} of an OVF; {} without one."""
    if not text:
        return {}
    try:
        root = etree.fromstring(text.encode(), etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as err:
        raise util.OperationError(gettext_noop("The OVF cannot be read: %(error)s"), error=str(err)) from err
    systems = _under(root, "VirtualSystem")
    if len(systems) != 1:
        raise util.OperationError(gettext_noop("The export has %(count)s VMs: export one at a time"), count=len(systems))
    system = systems[0]
    names = [node.text for node in system if etree.QName(node).localname == "Name" and node.text] if len(system) else []
    files = {_attribute(node, "id"): _attribute(node, "href") for node in _under(root, "File")}
    disks = {_attribute(node, "diskId"): files.get(_attribute(node, "fileRef"), "") for node in _under(root, "Disk")}
    found = {"name": names[0] if names else _attribute(system, "id"), "vcpu": 1, "memory": 1024, "cards": [], "disks": [], "profile": "linux", "uefi": False,
             "secure": False}
    for item in _under(system, "Item") + _under(system, "StorageItem") + _under(system, "EthernetPortItem"):
        told = {etree.QName(part).localname: (part.text or "").strip() for part in item if isinstance(part.tag, str)}
        kind, amount = told.get("ResourceType"), told.get("VirtualQuantity")
        if kind == "3":
            found["vcpu"] = max(1, _number(amount, 1))
        elif kind == "4":
            found["memory"] = max(64, _number(amount, 1024) * _unit(told.get("AllocationUnits")) // 2**20)
        elif kind == "10":
            found["cards"].append(told.get("Connection", ""))
        elif kind == "17":
            name = disks.get(told.get("HostResource", "").rpartition("/")[2])
            if name:
                found["disks"].append(name)
    for section in _under(system, "OperatingSystemSection"):
        told = [_attribute(section, "osType"), *(node.text or "" for node in _under(section, "Description"))]
        found["profile"] = next((profile for profile in map(profile_of, filter(None, told)) if profile != "linux"), "linux")
    for node in _under(system, "Config") + _under(system, "ExtraConfig"):
        key, value = _attribute(node, "key").lower(), _attribute(node, "value").lower()
        if key == "firmware":
            found["uefi"] = value == "efi"
        elif key.endswith("secureboot.enabled") or key.endswith("efisecurebootenabled"):
            found["secure"] = value == "true"
    found["cards"] = found["cards"][:MOST]
    return found


def look(compute, path):
    """What the export at the path has: described(), with disks [{name, size}] in the VM's order; refuses one with a disk that cannot be converted."""
    told = ask(compute, {"do": "look", "source": path}, LOOK)
    found = {"name": posixpath.basename(path).rpartition(".")[0], "vcpu": 2, "memory": 2048, "cards": [""], "profile": "linux", "uefi": False, "secure": False,
             **described(told["ovf"])}
    disks = {disk["name"]: disk for disk in told["disks"]}
    order = [name for name in dict.fromkeys(found.get("disks") or disks) if name]
    if not order or len(order) > MOST:
        raise util.OperationError(gettext_noop("The export has no disks, or more than %(count)s"), count=MOST)
    for name in order:
        if name not in disks:
            raise util.OperationError(gettext_noop("The disk %(name)s is missing from the export"), name=name)
        if "error" in disks[name]:
            raise util.OperationError(gettext_noop("%(name)s: %(error)s"), name=name, error=disks[name]["error"])
    found["disks"] = [disks[name] for name in order]
    found["name"] = re.sub(r"[^a-zA-Z0-9._-]+", "-", found["name"]).strip("-.")[:64] or "imported"
    return found


# -- the job -----------------------------------------------------------------

@register
class ImportVMware(CreateInstance):
    """Converts the disks of an export into a pool, then makes the VM of them. A cancel while they are converted, and any failure, deletes them."""

    name = "instance.import"
    label = gettext_noop("Import VM from VMware")
    cancellable = True

    def normalize(self, raw):
        params = super().normalize({key: value for key, value in raw.items() if key not in ("source", "source_disks", "source_sizes")})
        count = len(raw["source_disks"])
        params.update(source=str(raw["source"]), source_disks=[str(name) for name in raw["source_disks"]], source_sizes=[int(size) for size in raw.get("source_sizes", [])][:count], devices=params["devices"][:1] * count,
                      hdd_size=0, storage="", template="", iso="")
        # the volumes the disks become: the VM is made from them
        params["images"] = ",".join(f"{params['import_pool']}/{base}.qcow2" for base in _import_names(params))
        return params

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        source_path(Compute.objects.get(pk=params["compute"]), params["source"])
        super().validate(user, params)

    def plan(self, user, params):
        plan = super().plan(user, params)
        pool, _sep, name = params["source"].partition("/")
        plan.claims[claims.volume_key(params["compute"], pool, name)] = Claim.SHARED
        plan.intent["done"], plan.intent["total"] = 0, 100 * len(params["source_disks"])
        return plan

    def precheck(self, op, ctx):
        super().precheck(op, ctx)
        source_path(Compute.objects.get(pk=op.params["compute"]), op.params["source"])

    def run(self, op, ctx):
        data = op.params
        compute = Compute.objects.get(pk=data["compute"])
        source = source_path(compute, data["source"])
        conn = wvmCreate(compute.hostname, compute.login, compute.type)
        pool, folder = conn.file_pools()[data["import_pool"]]
        made = []

        def stop_if_cancelled():
            op.refresh_from_db(fields=["cancel_requested"])
            if op.cancel_requested:
                raise Cancelled

        ctx.record_intent(done=0)
        ctx.set_phase(gettext_noop("Converting the disks"))
        try:
            for index, (name, base) in enumerate(zip(data["source_disks"], _import_names(data))):
                def at_progress(percent, index=index):
                    stop_if_cancelled()
                    if percent is not None:
                        ctx.record_intent(done=100 * index + percent)

                stop_if_cancelled()
                made.append(f"{base}.qcow2")
                ask(compute, {"do": "convert", "source": source, "name": name, "target": f"{folder}/{base}.qcow2"}, self.time_limit, at_progress)
            ctx.record_intent(done=100 * len(made))
            pool.refresh(0)
            stop_if_cancelled()
            # the disks are volumes of the pool now, and none is copied again
            op.params = {**data, "import_pool": ""}
            return super().run(op, ctx)
        except BaseException:
            if not self._defined(conn, op):
                pool.refresh(0)
                for name in set(made) & set(pool.listVolumes()):
                    pool.storageVolLookupByName(name).delete()
            raise
        finally:
            op.params = data

    @staticmethod
    def _defined(conn, op):
        """Whether the VM is there, or its host cannot tell: then its disks stay."""
        try:
            conn.wvm.lookupByUUIDString(op.intent["uuid"])
            return True
        except libvirtError as err:
            return err.get_error_code() != VIR_ERR_NO_DOMAIN

    def progress(self, op):
        return (op.intent.get("done", 0), op.intent["total"]) if op.intent.get("total") else None

    def cancel(self, op):
        """run sees the cancel within two seconds, while it converts."""

    def log_entry(self, op, state):
        host, uuid, vm, message = super().log_entry(op, state)
        return host, uuid, vm, message.replace("create", f"import from {op.params['source']}", 1)


# -- the page ----------------------------------------------------------------

def exports(compute, conn):
    """["pool/file"] of the OVA, OVF and VMDK files in the host's pools; the parts of a VMDK are left out."""
    kept = set(BackupTargetPool.objects.filter(compute=compute).values_list("pool", flat=True))
    found = []
    for name, (pool, _folder) in sorted(conn.file_pools().items()):
        if name in kept:
            continue
        pool.refresh(0)
        files = pool.listVolumes()
        ovfs = [file for file in files if file.lower().endswith(".ovf")]
        found += [f"{name}/{file}" for file in sorted(files) if file.lower().endswith(ENDINGS) and not re.search(r"-(flat|ctk|delta|s\d{3}|f\d{3})\.vmdk$", file, re.I)
                  and not (ovfs and file.lower().endswith(".vmdk") and any(file.startswith(ovf[:-4]) for ovf in ovfs))]
    return found


def source_path(compute, source):
    """The path on the host of "pool/file"; refuses what is no export in a pool of files."""
    pool, _sep, name = source.partition("/")
    pools = wvmCreate(compute.hostname, compute.login, compute.type).file_pools()
    if pool not in pools or "/" in name or not name.lower().endswith(ENDINGS):
        raise util.OperationError(gettext_noop("Choose an OVA, OVF or VMDK file in a storage pool of the host"))
    if name not in pools[pool][0].listVolumes():
        raise util.OperationError(gettext_noop("The pool has no volume named %(name)s"), name=name)
    return f"{pools[pool][1]}/{name}"


class ImportForm(forms.Form):
    name = forms.RegexField(r"^[a-zA-Z0-9._-]+$", label=gettext_lazy("Name"), max_length=64, error_messages={
        "invalid": gettext_lazy("The name of the virtual machine must not contain any special characters")})
    guest_profile = forms.ChoiceField(label=gettext_lazy("Operating system"), choices=GUEST_PROFILES)
    vcpu = forms.IntegerField(label=gettext_lazy("vCPUs"), min_value=1, max_value=1024)
    memory = forms.IntegerField(label=gettext_lazy("Memory (MiB)"), min_value=64, max_value=64 * 2**20)
    firmware = forms.ChoiceField(label=gettext_lazy("Firmware"), help_text=gettext_lazy("As the VM had it in VMware, or it does not start."))
    storage = forms.ChoiceField(label=gettext_lazy("Storage pool for the disks"))
    drivers = forms.ChoiceField(label=gettext_lazy("Disks and network cards"), initial=SAFE, choices=(
        (SAFE, gettext_lazy("SATA and e1000e: the guest starts as it is")), (VIRTIO, gettext_lazy("VirtIO: faster, the guest needs its drivers"))),
        help_text=gettext_lazy("Start with SATA when in doubt. Health tells later how to change to VirtIO."))

    def __init__(self, *args, pools, networks, firmwares, cards, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["storage"].choices = [(name, name) for name in pools]
        self.fields["firmware"].choices = [(name, name) for name in firmwares]
        self.cards = []
        for index, told in enumerate(cards):
            field = f"network{index}"
            self.fields[field] = forms.ChoiceField(label=_("Network of card %(number)s") % {"number": index + 1}, choices=[(name, name) for name in networks],
                                                   help_text=_("%(name)s in VMware") % {"name": told} if told else "")
            self.cards.append(field)

    def card_fields(self):
        return [self[field] for field in self.cards]


def group_of(compute, path):
    """The VM group of the form, and its cluster, as a job has them."""
    cluster = Cluster.of(compute)
    return {"vm_group": path[:80], "cluster_id": cluster.pk} if path and cluster else {}


def _params(compute, conn, data, source, found, cards):
    params = own_params(compute, None, conn, {
        "name": data["name"], "guest_profile": data["guest_profile"], "vcpu": data["vcpu"], "memory": data["memory"] / 1024, "hdd_size": 0, "storage": "",
        "networks": ",".join(data[field] for field in cards), "iso": ""})
    virtio = data["drivers"] == VIRTIO
    models = conn.get_network_models(params["arch"])
    model = "virtio" if virtio else next((model for model in ("e1000e", "e1000", "virtio") if model in models), "virtio")
    buses = conn.get_disk_bus_types(params["arch"], params["machine"])
    bus = "virtio" if virtio else next((bus for bus in ("sata", "scsi", "ide") if bus in buses), "virtio")
    return {**params, "firmware": data["firmware"], "net_model": model, "import_pool": data["storage"], "devices": [["disk", bus]],
            "source": source, "source_disks": [disk["name"] for disk in found["disks"]], "source_sizes": [int(disk.get("size") or 0) for disk in found["disks"]]}


@superuser_only
@panel_form
@require_http_methods(["GET", "POST"])
def import_vm(request, compute_id=None):
    """The host, an export on it, then the VM as the export describes it, to change before it is made."""
    if compute_id is None:
        from computes.views import read_hosts

        chosen, hosts = request.GET.get("host", ""), fleet_tree.scoped(request, list(Compute.objects.order_by("name").prefetch_related("tags")))
        if any(str(host.pk) == chosen for host in hosts):
            return redirect(reverse("instances:import_vm", args=[int(chosen)]) + ("?panel=1" if request.in_panel else ""))
        read_hosts(hosts)
        ready = [host for host in hosts if host.status is True and not host.maintenance and not host.read_only]
        if len(ready) == 1:
            return redirect(reverse("instances:import_vm", args=[ready[0].pk]) + ("?panel=1" if request.in_panel else ""))
        return render(request, "instances/import_vm.html", {"hosts": ready})
    compute = get_object_or_404(Compute, pk=compute_id)
    source = request.POST.get("source") or request.GET.get("source", "")
    context = {"compute": compute, "source": source}
    try:
        compute.refuse_new_vms()
        conn = wvmCreate(compute.hostname, compute.login, compute.type)
        context["exports"] = exports(compute, conn)
        if source:
            found = look(compute, source_path(compute, source))
            arch = app_settings.INSTANCE_ARCH_DEFAULT_TYPE
            firmwares = conn.get_firmwares(arch, default_machine(conn, arch))
            wanted = "UEFI Secure Boot" if found["secure"] else "UEFI" if found["uefi"] else "BIOS"
            kept = set(BackupTargetPool.objects.filter(compute=compute).values_list("pool", flat=True))
            free = {name: pool.info()[3] for name, (pool, _folder) in conn.file_pools().items() if name not in kept and not managed_pool(compute, name)}
            pools = sorted(free, key=lambda name: (-free[name], name))  # the emptiest first
            networks = sorted(conn.get_networks())
            form = ImportForm({**request.POST.dict(), "memory": in_mib(request.POST, "memory"), "memory_unit": ""} if "import" in request.POST else None, pools=pools, networks=networks, firmwares=firmwares, cards=found["cards"] or [""],
                              initial={**{key: found[key] for key in ("name", "vcpu", "memory")}, "guest_profile": found["profile"],
                                       "firmware": wanted if wanted in firmwares else None})
            context.update(form=form, found=found, total=sum(disk["size"] for disk in found["disks"]), lacks=wanted if wanted not in firmwares else "")
            if form.is_valid():
                op = jobs.submit("instance.import", request.user, {**_params(compute, conn, form.cleaned_data, source, found, form.cards), "redundant": request.POST.get("redundant", ""), **group_of(compute, request.POST.get("vm_group", "")), "backup_policy": request.POST.get("backup_policy", "")[:18],
                                                                   "vm_tags": ",".join(tag_names(request.POST.getlist("vm-tags")))},
                                 request.POST.get("submission_key", ""))
                jobs.remember_job(request, op)
                return leave_panel(request, reverse("operations:job", args=[op.pk]))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (util.OperationError, libvirtError, jobs.SubmissionConflict, OSError) as err:
        messages.error(request, error_text(request, err))
    return render(request, "instances/import_vm.html", context)
