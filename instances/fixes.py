"""The Optimization page's findings as ready-made changes: the VM overview dialog that Fix Settings opens."""
import hashlib

from django.contrib import messages
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop, ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from logs.audit import audit_vm
from molnheim.middleware import error_text
from vmbackups.models import BackupTargetPool
from vrtManager.instance.storage import source_name
from vrtManager.util import OperationError
from vrtManager.instance.fixes import disk_of, q35_for, shared_ports, vcpu_step

from .tuning import SHARED_PORT, advisory_checks, findings, pressure, signature
from .usage import sizing, smaller
from .views import _back, get_instance, serialize_instance_mutation


def _pools(vm, size):
    """The pools of the VM's host a disk of size bytes fits into as a file, the emptiest first; not the backup targets."""
    kept = set(BackupTargetPool.objects.filter(compute=vm.compute).values_list("pool", flat=True))
    pools = []
    for name, (pool, _path) in vm.proxy.file_pools().items():
        free = pool.info()[3]
        if name not in kept and free > size:
            pools.append({"name": name, "free": free})
    return sorted(pools, key=lambda pool: -pool["free"])


def _copied(vm, dev, path, size):
    return {"move": dev, "path": path, "size": size, "pools": _pools(vm, size)}


def _bigger(vm, tree, key):
    """The change of a VM short of CPU or memory: a number to start from, half as much again."""
    if key == "CPU":
        now, step, limit = int(tree.findtext("vcpu")), vcpu_step(tree), vm.proxy.get_max_cpus()[-1]
        fix, name, unit = "vcpu", _("vCPUs"), ""
        wanted = now + max(now // 2, 1)
        check = _("Look for a process that hangs before this: it takes the new vCPUs too.")
        ran = vm.tuning_samples[-1][2]
    else:
        now, step, limit = int(tree.findtext("memory")) // 1024, 256, vm.proxy.get_max_memory() // 1048576
        fix, name, unit = "memory", _("Memory"), "MiB"
        wanted = now + now // 2
        check = _("Look for swapping, and for a process that leaks memory, before this.")
        running = etree.fromstring(vm.proxy._XMLDesc(0)).findtext("memory") if vm.status != 5 else None
        ran = int(running) // 1024 if running else now
    if ran < now:
        return {"name": name, "note": _("The VM has more from its next start on: shut it down and start it again.")}
    amount = min(-(-wanted // step) * step, limit // step * step)
    if amount <= now:
        return {"name": name, "note": _("The host has no more to give: migrate the VM to a larger one.")}
    return {"fix": fix, "name": name, "before": f"{now} {unit}".strip(), "amount": amount, "unit": unit, "step": step if fix == "vcpu" else 1,
            "least": now + (step if fix == "vcpu" else 1), "most": limit, "check": check}


def _smaller(vm, tree, key):
    """The change of a VM with more vCPUs or memory than it uses."""
    _peak, enough, now = smaller(vm)[key]
    cpu = key == "oversized-cpu"
    step = vcpu_step(tree) if cpu else 1
    name, unit = (_("vCPUs"), "") if cpu else (_("Memory"), "MiB")
    amount = -(-enough // step) * step
    if amount >= now:
        return {"name": name, "note": _("Its CPU topology allows no smaller number: change the topology in the XML.")}
    return {"fix": "vcpu" if cpu else "memory", "name": name, "before": f"{now} {unit}".strip(), "amount": amount, "unit": unit,
            "step": step, "least": step if cpu else 256, "most": now - step,
            "check": _("Leave it if the VM has a busy time of year, or work, that the last month did not show.")}


def _advised(vm, tree, key, value):
    """_change of what tuning.advisory_checks and usage.sizing find, None of another finding."""
    if key in ("oversized-cpu", "oversized-memory"):
        return _smaller(vm, tree, key)
    if key == "Required CPU features":
        return {"fix": "features", "name": _("Required CPU features"),
                "text": _("The VM still gets these features on every host that has them, and it can also start on a host that lacks them."),
                "before": _("%(features)s required") % {"features": value}, "after": _("Used where the host has them"),
                "check": _("Leave them required if a program in the guest does not run without them.")}
    if key == "Host-specific CPU":
        if "host-model" not in vm.proxy.cpu_options(tree)["choices"]:
            return {"name": _("CPU type"), "note": _("This host has no other CPU type to change to.")}
        return {"fix": "cpu", "name": _("CPU type"),
                "text": _("The guest gets the closest CPU model libvirt knows, and a migration to a host that lacks it is refused before it starts."),
                "before": value, "after": "host-model", "use": "host-model",
                "check": _("The guest sees another CPU: Windows may ask to be activated again, and programs built for this exact processor may run slower.")}
    if key == "i440FX":
        machine = q35_for(value, vm.proxy.get_all_machine_types(vm.arch))
        if machine is None:
            return {"name": _("Machine type"), "note": _("This host has no Q35 machine type.")}
        return {"fix": "q35", "name": _("Machine type"),
                "text": _("The devices move to PCIe and IDE drives to SATA. The disks and their contents are not touched."),
                "before": value, "after": machine, "use": machine,
                "check": _("Try it on a clone first and keep a backup. The guest finds its devices in new places: a network card may "
                           "get another name in Linux, and Windows may need its static address again.")}
    if key.startswith(SHARED_PORT):
        cards = [parameters.getparent().getparent().find("mac").get("address") for parameters in shared_ports(tree, value)]
        return {"fix": f"port:{value}", "name": _("Network card %(mac)s") % {"mac": ", ".join(cards)}, "before": value, "after": _("A new ID"),
                "text": _("Changing it on one of the VMs is enough."),
                "check": _("A network controller such as OVN that knows the port by this ID must be given the new one.")}
    if key == "agent-offline":
        return {"name": _("Guest agent"), "note": _(
            "Inside the guest, install and start the agent. openSUSE and SLES: zypper install qemu-guest-agent. Debian and Ubuntu: apt install "
            "qemu-guest-agent. RHEL: dnf install qemu-guest-agent. Then: systemctl enable --now qemu-guest-agent. Windows: run "
            "virtio-win-guest-tools.exe from the VirtIO driver ISO.")}
    return None


def _change(vm, tree, key, value):
    """{fix, before, after} of a finding a setting changes, with check: why to look first, and amount, the
    number to change it to, or use, the choice made for it; {move, pools} of one that copies a disk; {note} of one
    that is changed by hand."""
    kind, _sep, name = key.partition("-")
    if advised := _advised(vm, tree, key, value):
        return advised
    if key in ("CPU", "RAM"):
        return _bigger(vm, tree, key)
    if key == "Windows":
        return {"fix": "hyperv", "name": _("Hyper-V features"),
                "text": _("Windows reads the clock and waits for busy vCPUs with less CPU use. KVM hosts support them."),
                "before": _("Off"), "after": "relaxed, vapic, spinlocks, hypervclock"}
    if key == "Video":
        models = vm.proxy.get_video_models(vm.arch, vm.machine)
        model = next((model for model in ("vga", "bochs", "virtio", "qxl") if model in models), None)
        if model is None:
            return {"name": _("Display adapter"), "note": _("This host has no other display adapter to change to.")}
        return {"fix": "video", "name": _("Display adapter"),
                "text": _("Cirrus limits the screen resolution. VGA does not, and needs no driver in the guest.") if model == "vga"
                else _("Cirrus limits the screen resolution."),
                "before": value, "after": model, "use": model,
                **({} if model == "vga" else {"check": _("The guest needs the driver of this display adapter.")})}
    if key == "on_crash":
        return {"fix": "crash", "name": _("After a crash"),
                "text": _("Leave the VM off after a reported crash, or a hang its watchdog notices, to prevent restart loops. Its disks are kept."),
                "before": value, "after": "destroy",
                "check": _("Confirm that the service can stay offline until you start it manually.")}
    if key == "guest-agent":
        return {"fix": "agent", "name": _("Guest agent"), "before": _("None"), "after": "org.qemu.guest_agent.0"}
    if kind == "disk":
        return {"fix": f"bus:{name}", "before": value, "after": "virtio",
                "check": _("The guest needs the VirtIO driver before this, or it does not start. The disk gets another "
                           "device name: check that nothing in the guest uses the old one.")}
    if kind == "nic":
        return {"fix": f"nic:{name}", "name": _("Network card %(mac)s") % {"mac": name}, "before": value, "after": "virtio",
                "check": _("The guest needs the VirtIO driver before this, or it has no network. Windows sees a new "
                           "network card: a static address is set again.")}
    if value == "media":
        disk = disk_of(tree, name)
        drive = _("Drive %(dev)s") % {"dev": name}
        if disk.find("target").get("bus") == "usb":  # QEMU neither ejects a USB drive nor starts with an empty one
            return {"fix": f"drop:{name}", "name": drive, "before": source_name(disk.find("source")) or _("Media"),
                    "after": _("Removed at the next start"), "text": _("A USB drive cannot be emptied, so the drive goes.")}
        return {"fix": f"eject:{name}", "name": drive, "before": source_name(disk.find("source")) or _("Media"), "after": _("No media"),
                "check": _("The media is ejected at once. Leave it in while the guest is being installed from it.")}
    if value == "volume":
        source = disk_of(tree, name).find("source")
        path = vm.proxy.volume_file(disk_of(tree, name))
        if path is None:  # its pool keeps no files: LVM, a disk, RBD
            volume = vm.proxy.get_storage(source.get("pool")).storageVolLookupByName(source.get("volume"))
            return _copied(vm, name, volume.path(), volume.info()[1])
        return {"fix": f"file:{name}", "before": f"{source.get('pool')}/{source.get('volume')}", "after": path}
    if value in ("block", "network"):
        path = source_name(disk_of(tree, name).find("source"))
        if value == "block" and (details := vm.proxy._volume_details(path)):
            return _copied(vm, name, path, details[1])
        if vm.status == 1:  # QEMU copies what no storage pool of the host has
            return _copied(vm, name, path, vm.proxy.instance.blockInfo(name)[0])
        return {"note": _("No storage pool of the host has this disk, so it can be copied only while the VM runs: start the VM, then come back.")}
    return {"note": _("A disk on this kind of storage takes no external snapshots. Copy it into a file pool by hand.")}


def pending_findings(vm, only=None, advice=False):
    """Filter before resolving any host-dependent changes. advice: what the Health page alone tells, too."""
    advised = (*advisory_checks(vm), *sizing(vm)) if advice else ()
    for key, value, _tab, text in (*findings(vm.inst_xml), *pressure(vm.tuning_samples), *advised):
        sign = signature(vm, key, value)
        if vm.tuning_ack.get(key) == sign or (only is not None and sign not in only):
            continue
        yield key, value, sign, text


def suggestions(vm, only=None, advice=None):
    """The VM's findings nobody acknowledged, each with its change; only: the signatures of those to read, which
    may be advice."""
    tree = etree.fromstring(vm.inst_xml)
    rows = []
    for key, value, sign, text in pending_findings(vm, only, only is not None if advice is None else advice):
        rows.append({"key": key, "signature": sign, "text": text, "name": _("Disk %(dev)s") % {"dev": key.partition("-")[2]},
                     **_change(vm, tree, key, value)})
    return rows


def amounts_of(rows, posted=None):
    """{fix: the number or choice it is made with}: the suggested one, or the one posted, within its limits."""
    amounts = {}
    for row in rows:
        if "use" in row:
            amounts[row["fix"]] = row["use"]
        elif "amount" in row:
            amount = (posted or {}).get("amount-" + row["fix"], str(row["amount"]))
            if not (amount.isdecimal() and len(amount) < 12 and row["least"] <= int(amount) <= row["most"]):
                raise OperationError(gettext_noop("Enter a number from %(least)s to %(most)s"), least=row["least"], most=row["most"])
            amounts[row["fix"]] = int(amount)
    return amounts


def seen(xml):
    return hashlib.sha256(xml.encode()).hexdigest()


@superuser_only
@require_GET
@never_cache
def suggested_fixes(request, pk):
    """The section's form, loaded when it opens: what it suggests is read from the host. ?finding=, a
    signature, for the change of one finding, as the Optimization page's Remediate opens it."""
    vm = get_instance(request.user, pk, perm_type="change")
    if vm.held_by_job:
        return render(request, "instances/fixes_form.html", {"error": _("Wait for the current VM job to finish.")})
    finding = request.GET.get("finding")
    context = {"instance": vm, "single": finding is not None}
    try:
        if vm.persistent:
            rows = suggestions(vm, None if finding is None else {finding})
            context.update(
                seen=seen(vm.inst_xml), saved=vm.has_managed_save_image, running=vm.status != 5,
                changes=[row for row in rows if "fix" in row], moves=[row for row in rows if "move" in row],
                notes=[row for row in rows if "note" in row])
        else:
            context["error"] = _("A VM that exists only while it runs has no settings to change.")
    except libvirtError as err:
        context["error"] = error_text(request, err)
    return render(request, "instances/fixes_form.html", context)


def told(keys, amounts):
    """The changes for the log: "agent, vcpu 6"."""
    return ", ".join(f"{key} {amounts[key]}" if key in amounts else key for key in keys)


@require_POST
@superuser_only
@serialize_instance_mutation
def apply_fixes(request, pk):
    """Makes the chosen changes in one save, only as they were shown."""
    vm = get_instance(request.user, pk, perm_type="change")
    chosen = set(request.POST.getlist("fix"))
    if not chosen:
        messages.error(request, _("Choose at least one change"))
        return _back(request, pk, "overview")
    try:
        xml = vm.inst_xml
        rows = [row for row in suggestions(vm, advice=True) if "fix" in row]
        offered = [row["fix"] for row in rows]
        if request.POST.get("seen") != seen(xml) or not chosen <= set(offered) or not vm.persistent:
            messages.error(request, _("The VM's settings changed meanwhile; review them again"))
            return _back(request, pk, "overview")
        keys = [key for key in offered if key in chosen]
        amounts = amounts_of([row for row in rows if row["fix"] in chosen], request.POST)
        with audit_vm(request, vm, "fix settings: " + told(keys, amounts)):
            vm.proxy.apply_fixes(keys, xml, amounts)
    except libvirtError as err:
        messages.error(request, error_text(request, err))
        return _back(request, pk, "overview")
    text = ngettext("%(count)s setting fixed.", "%(count)s settings fixed.", len(keys)) % {"count": len(keys)}
    if vm.proxy.get_status() != 5:
        text += " " + _("The VM uses it after it is shut down and started again.")
    messages.success(request, text)
    return _back(request, pk, "overview")
