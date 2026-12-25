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
from vrtManager.instance.fixes import disk_of, item_of, q35_for, shared_ports, vcpu_step

from . import rules
from .tuning import signature
from .usage import enough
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


def _bigger(vm, tree, finding, _wanted):
    """The change of a VM short of CPU or memory: a number to start from, half as much again."""
    if finding.rule.action == "more-vcpus":
        now, step, limit = int(tree.findtext("vcpu")), vcpu_step(tree), vm.proxy.get_max_cpus()[-1]
        fix, name, unit = "vcpu", _("vCPUs"), ""
        wanted = now + max(now // 2, 1)
        check = _("Look for a process that hangs before this: it takes the new vCPUs too.")
        ran = vm.tuning_samples[-1][2] if vm.tuning_samples else now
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


def _smaller(vm, tree, finding, _wanted):
    """The change of a VM with more vCPUs or memory than it uses."""
    cpu = finding.rule.action == "fewer-vcpus"
    name, unit = (_("vCPUs"), "") if cpu else (_("Memory"), "MiB")
    found = enough(vm, "oversized-cpu" if cpu else "oversized-memory")
    if found is None:
        return {"name": name, "note": _("The VM has not been watched for long enough to say how much it needs.")}
    _peak, least, now = found
    step = vcpu_step(tree) if cpu else 1
    amount = -(-least // step) * step
    if amount >= now:
        return {"name": name, "note": _("Its CPU topology allows no smaller number: change the topology in the XML.") if least < now
                else _("The last month needed what it has.")}
    return {"fix": "vcpu" if cpu else "memory", "name": name, "before": f"{now} {unit}".strip(), "amount": amount, "unit": unit,
            "step": step, "least": step if cpu else 256, "most": now - step,
            "check": _("Leave it if the VM has a busy time of year, or work, that the last month did not show.")}


def _amount(vm, tree, finding, wanted):
    """vCPUs or memory to the number a rule names."""
    cpu = finding.rule.action == "vcpus"
    name, unit = (_("vCPUs"), "") if cpu else (_("Memory"), "MiB")
    now = int(tree.findtext("vcpu")) if cpu else int(tree.findtext("memory")) // 1024
    step = vcpu_step(tree) if cpu else 1
    most = (vm.proxy.get_max_cpus()[-1] if cpu else vm.proxy.get_max_memory() // 1048576) // step * step
    amount = min(-(-int(float(wanted)) // step) * step, most)
    if amount == now:
        return {"name": name, "note": _("It has that already.")}
    return {"fix": "vcpu" if cpu else "memory", "name": name, "before": f"{now} {unit}".strip(), "amount": amount, "unit": unit,
            "step": step, "least": step if cpu else 256, "most": most}


def _features(_vm, _tree, finding, _wanted):
    return {"fix": "features", "name": _("Required CPU features"),
            "text": _("The VM still gets these features on every host that has them, and it can also start on a host that lacks them."),
            "before": _("%(features)s required") % {"features": finding.value or _("Some")}, "after": _("Used where the host has them"),
            "check": _("Leave them required if a program in the guest does not run without them.")}


def _cpu(vm, tree, _finding, wanted):
    options = vm.proxy.cpu_options(tree)
    if wanted not in options["choices"]:
        return {"name": _("CPU type"), "note": _("This host has no other CPU type to change to.")}
    return {"fix": "cpu", "name": _("CPU type"), "before": options["current"], "after": wanted, "use": wanted,
            **({"text": _("The guest gets the closest CPU model libvirt knows, and a migration to a host that lacks it is refused before it starts.")}
               if wanted == "host-model" else {}),
            "check": _("The guest sees another CPU: Windows may ask to be activated again, and programs built for this exact processor may run slower.")}


def _q35(vm, tree, _finding, _wanted):
    now = tree.find("os/type").get("machine", "")
    machine = q35_for(now, vm.proxy.get_all_machine_types(vm.arch))
    if machine is None:
        return {"name": _("Machine type"), "note": _("This host has no Q35 machine type.")}
    if "q35" in now:
        return {"name": _("Machine type"), "note": _("It has that already.")}
    return {"fix": "q35", "name": _("Machine type"),
            "text": _("The devices move to PCIe and IDE drives to SATA. The disks and their contents are not touched."),
            "before": now, "after": machine, "use": machine,
            "check": _("Try it on a clone first and keep a backup. The guest finds its devices in new places: a network card may "
                       "get another name in Linux, and Windows may need its static address again.")}


def _port(_vm, tree, finding, _wanted):
    card = tree.xpath("./devices/interface[mac/@address=$mac]//parameters/@interfaceid", mac=finding.item)
    if not card:
        return {"note": _("The network card has no Open vSwitch interface ID.")}
    cards = [parameters.getparent().getparent().find("mac").get("address") for parameters in shared_ports(tree, card[0])]
    return {"fix": f"port:{card[0]}", "name": _("Network card %(mac)s") % {"mac": ", ".join(cards)}, "before": card[0], "after": _("A new ID"),
            "text": _("Changing it on one of the VMs is enough."),
            "check": _("A network controller such as OVN that knows the port by this ID must be given the new one.")}


def _agent_service(_vm, _tree, _finding, _wanted):
    return {"name": _("Guest agent"), "note": _(
        "Inside the guest, install and start the agent. openSUSE and SLES: zypper install qemu-guest-agent. Debian and Ubuntu: apt install "
        "qemu-guest-agent. RHEL: dnf install qemu-guest-agent. Then: systemctl enable --now qemu-guest-agent. Windows: run "
        "virtio-win-guest-tools.exe from the VirtIO driver ISO.")}


def _hyperv(_vm, _tree, _finding, _wanted):
    return {"fix": "hyperv", "name": _("Hyper-V features"),
            "text": _("Windows reads the clock and waits for busy vCPUs with less CPU use. KVM hosts support them."),
            "before": _("Off"), "after": "relaxed, vapic, spinlocks, hypervclock"}


def _video(vm, tree, _finding, wanted):
    now = (tree.xpath("devices/video/model/@type") or [""])[0]
    models = vm.proxy.get_video_models(vm.arch, vm.machine)
    model = next((model for model in ((wanted,) if wanted else ("vga", "bochs", "virtio", "qxl")) if model in models), None)
    if model is None:
        return {"name": _("Display adapter"), "note": _("This host has no other display adapter to change to.")}
    if "cirrus" in tree.xpath("devices/video/model/@type"):
        now, text = "cirrus", (_("Cirrus limits the screen resolution. VGA does not, and needs no driver in the guest.") if model == "vga"
                               else _("Cirrus limits the screen resolution."))
    else:
        text = ""
    return {"fix": "video" if now == "cirrus" else f"video:{now}", "name": _("Display adapter"), "before": now, "after": model, "use": model,
            **({"text": text} if text else {}),
            **({} if model == "vga" else {"check": _("The guest needs the driver of this display adapter.")})}


def _crash(_vm, tree, _finding, wanted):
    now = tree.findtext("on_crash") or "destroy"
    if wanted == "restart":
        return {"fix": "crash", "name": _("After a crash"), "before": now, "after": wanted, "use": wanted,
                "check": _("A VM that crashes again and again restarts each time.")}
    return {"fix": "crash", "name": _("After a crash"),
            "text": _("Leave the VM off after a reported crash, or a hang its watchdog notices, to prevent restart loops. Its disks are kept."),
            "before": now, "after": "destroy",
            "check": _("Confirm that the service can stay offline until you start it manually.")}


def _listen(_vm, tree, _finding, _wanted):
    addresses = {graphics.get("listen", "") for graphics in tree.findall("devices/graphics") if rules.open_listener(graphics)}
    if not addresses:
        return {"name": _("Console"), "note": _("It has that already.")}
    return {"fix": "listen", "name": _("Console"), "before": ", ".join(sorted(filter(None, addresses))) or _("All interfaces"), "after": "127.0.0.1",
            "check": _("A viewer such as virt-viewer on another computer can no longer connect to it. The console in the browser works as before.")}


def _agent(_vm, _tree, _finding, _wanted):
    return {"fix": "agent", "name": _("Guest agent"), "before": _("None"), "after": "org.qemu.guest_agent.0"}


def _rng(_vm, _tree, _finding, _wanted):
    return {"fix": "rng", "name": "VirtIO RNG", "before": _("None"), "after": "/dev/urandom"}


def _balloon(_vm, tree, _finding, wanted):
    now = (tree.xpath("devices/memballoon/@model") or ["none"])[0]
    return {"fix": "balloon", "name": _("Memory balloon"), "before": now, "after": wanted, "use": wanted}


def _bus(_vm, tree, finding, wanted):
    now = disk_of(tree, finding.item).find("target").get("bus")
    return {"fix": f"bus:{finding.item}", "name": _("Disk %(dev)s") % {"dev": finding.item}, "before": now, "after": wanted, "use": wanted,
            "check": _("The guest needs the VirtIO driver before this, or it does not start. The disk gets another "
                       "device name: check that nothing in the guest uses the old one.") if wanted == "virtio" else
            _("The disk gets another device name: check that nothing in the guest uses the old one.")}


def _driver(name):
    def change(_vm, tree, finding, wanted):
        driver = disk_of(tree, finding.item).find("driver")
        now = driver.get(name, "default") if driver is not None else "default"
        row = {"fix": f"{name}:{finding.item}", "name": _("Disk %(dev)s") % {"dev": finding.item}, "before": f"{name} {now}",
               "after": f"{name} {wanted}", "use": wanted}
        if name == "cache" and wanted in ("writeback", "default"):
            row["check"] = _("A power failure of the host can lose what the guest wrote last.")
        return row
    return change


def _nic(_vm, tree, finding, wanted):
    model = tree.xpath("./devices/interface[mac/@address=$mac]/model/@type", mac=finding.item)
    return {"fix": f"nic:{finding.item}", "name": _("Network card %(mac)s") % {"mac": finding.item}, "before": (model or ["—"])[0],
            "after": wanted, "use": wanted,
            "check": _("The guest needs the VirtIO driver before this, or it has no network. Windows sees a new "
                       "network card: a static address is set again.") if wanted == "virtio" else
            _("The guest sees a new network card: a static address is set again.")}


def _queues(_vm, tree, finding, wanted):
    now = tree.xpath("./devices/interface[mac/@address=$mac]/driver/@queues", mac=finding.item)
    wanted = str(int(float(wanted)))
    return {"fix": f"queues:{finding.item}", "name": _("Network card %(mac)s") % {"mac": finding.item},
            "before": _("%(count)s queues") % {"count": (now or ["1"])[0]}, "after": _("%(count)s queues") % {"count": wanted}, "use": wanted,
            "check": _("Only a VirtIO card has queues; more than the VM has vCPUs do nothing.")}


def _eject(_vm, tree, finding, _wanted):
    disk = disk_of(tree, finding.item)
    drive, media = _("Drive %(dev)s") % {"dev": finding.item}, source_name(disk.find("source"))
    if disk.find("target").get("bus") == "usb":  # QEMU neither ejects a USB drive nor starts with an empty one
        return {"fix": f"drop:{finding.item}", "name": drive, "before": media or _("Media"),
                "after": _("Removed at the next start"), "text": _("A USB drive cannot be emptied, so the drive goes.")}
    return {"fix": f"eject:{finding.item}", "name": drive, "before": media or _("Media"), "after": _("No media"),
            "check": _("The media is ejected at once. Leave it in while the guest is being installed from it.")}


def _file(vm, tree, finding, _wanted):
    """A disk that is no file: named by its volume's file, or copied into one."""
    dev, disk = finding.item, disk_of(tree, finding.item)
    name, source, kind = _("Disk %(dev)s") % {"dev": dev}, disk.find("source"), disk.get("type", "file")
    if kind == "volume":
        path = vm.proxy.volume_file(disk)
        if path is None:  # its pool keeps no files: LVM, a disk, RBD
            volume = vm.proxy.get_storage(source.get("pool")).storageVolLookupByName(source.get("volume"))
            return {"name": name, **_copied(vm, dev, volume.path(), volume.info()[1])}
        return {"fix": f"file:{dev}", "name": name, "before": f"{source.get('pool')}/{source.get('volume')}", "after": path}
    if kind in ("block", "network"):
        path = source_name(source)
        if kind == "block" and (details := vm.proxy._volume_details(path)):
            return {"name": name, **_copied(vm, dev, path, details[1])}
        if vm.status == 1:  # QEMU copies what no storage pool of the host has
            return {"name": name, **_copied(vm, dev, path, vm.proxy.instance.blockInfo(dev)[0])}
        return {"name": name, "note": _("No storage pool of the host has this disk, so it can be copied only while the VM runs: start the VM, then come back.")}
    if kind == "file":
        return {"name": name, "note": _("It has that already.")}
    return {"name": name, "note": _("A disk on this kind of storage takes no external snapshots. Copy it into a file pool by hand.")}


def _xml(_vm, tree, finding, wanted):
    path, _sep, value = wanted.partition("=")
    element = item_of(tree, finding.rule.each, finding.item)
    found = element.xpath(path) if element is not None else []
    now = [node if isinstance(node, str) else node.text or "" for node in found]
    return {"fix": f"xml:{finding.rule.each}|{finding.item}|{path}", "name": path, "before": (now or ["—"])[0] or "—", "after": value or "—", "use": value,
            "check": _("The value goes into the VM's XML as the rule has it; libvirt refuses one it does not know.")}


# the change each action of a rule (rules.ACTIONS) makes: (vm, its definition, the finding, the value wanted) -> what _change gives
CHANGES = {
    "hyperv": _hyperv, "agent": _agent, "agent-service": _agent_service, "rng": _rng, "crash": _crash, "cpu": _cpu, "features": _features,
    "q35": _q35, "vcpus": _amount, "memory": _amount, "more-vcpus": _bigger, "more-memory": _bigger, "fewer-vcpus": _smaller,
    "less-memory": _smaller, "balloon": _balloon, "file": _file, "bus": _bus, "cache": _driver("cache"), "discard": _driver("discard"),
    "io": _driver("io"), "eject": _eject, "nic": _nic, "queues": _queues, "port": _port, "listen": _listen, "video": _video, "xml": _xml,
}


def _change(vm, tree, finding):
    """{fix, before, after} of a finding a setting changes, with check: why to look first, and amount, the
    number to change it to, or use, the choice made for it; {move, pools} of one that copies a disk; {note} of one
    that is changed by hand."""
    if not finding.rule.action:
        return {"note": ""}
    return CHANGES[finding.rule.action](vm, tree, finding, finding.rule.wanted)


def pending_findings(vm, only=None, advice=False):
    """[(finding, its signature)] of those nobody acknowledged, before their changes are looked up on the host.
    advice: what the Health page alone tells, too."""
    found = []
    for finding in rules.check(rules.Facts(vm), [rule for rule in rules.active() if advice or rule.on_vm]):
        sign = signature(vm, finding.key, finding.value)
        if vm.tuning_ack.get(finding.key) != sign and (only is None or sign in only):
            found.append((finding, sign))
    return found


def suggestions(vm, only=None, advice=None):
    """The VM's findings nobody acknowledged, each with its change; only: the signatures of those to read, which
    may be advice."""
    tree = etree.fromstring(vm.inst_xml)
    rows = []
    offered = set()
    for finding, sign in pending_findings(vm, only, only is not None if advice is None else advice):
        row = {"key": finding.key, "signature": sign, "text": finding.text, "name": finding.title, **_change(vm, tree, finding)}
        if row.get("fix") not in offered:  # two rules that change the same: the first
            rows.append(row)
        if "fix" in row:
            offered.add(row["fix"])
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
    """Makes the chosen changes in one save, only as they were shown: of the findings the form names, as another rule
    may change the same setting to something else."""
    vm = get_instance(request.user, pk, perm_type="change")
    chosen = set(request.POST.getlist("fix"))
    if not chosen:
        messages.error(request, _("Choose at least one change"))
        return _back(request, pk, "overview")
    try:
        xml = vm.inst_xml
        rows = [row for row in suggestions(vm, set(request.POST.getlist("finding")) or None, advice=True) if "fix" in row]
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
