"""The Optimization page's findings as ready-made changes: the section of a VM's settings that Fix Settings opens."""
import hashlib

from django.contrib import messages
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from logs.audit import audit_vm
from molnheim.middleware import error_text
from vmbackups.models import BackupTargetPool
from vrtManager.instance.fixes import disk_of

from .tuning import findings, signature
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


def _change(vm, tree, key, value):
    """{fix, before, after} of a finding a setting changes, with check: why to look first; {move, pools} of one
    that copies a disk; {note} of one that is changed by hand."""
    kind, _sep, name = key.partition("-")
    if key == "Windows":
        return {"fix": "hyperv", "name": _("Hyper-V features"),
                "text": _("Windows reads the clock and waits for busy vCPUs with less CPU use. KVM hosts support them."),
                "before": _("Off"), "after": "relaxed, vapic, spinlocks, hypervclock"}
    if key == "Video":
        if "vga" not in vm.proxy.get_video_models(vm.arch, vm.machine):
            return {"name": _("Display adapter"), "note": _("This host has no VGA display adapter to change to.")}
        return {"fix": "video", "name": _("Display adapter"),
                "text": _("Cirrus limits the screen resolution. VGA does not, and needs no driver in the guest."),
                "before": value, "after": "vga"}
    if key == "on_crash":
        return {"fix": "crash", "name": _("After a crash"),
                "text": _("The VM stays off after its guest crashes. Restart brings the service back by itself."),
                "before": value, "after": "restart"}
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
        if disk.get("device") != "cdrom" or disk.find("target").get("bus") == "usb":
            return {"name": drive, "note": _("Detach this drive on the Disks tab.")}
        return {"fix": f"eject:{name}", "name": drive, "before": disk.find("source").get("file") or _("Media"), "after": _("No media"),
                "check": _("The media is ejected at once. Leave it in while the guest is being installed from it.")}
    if value == "volume":
        source = disk_of(tree, name).find("source")
        path = vm.proxy.volume_file(disk_of(tree, name))
        if path is None:
            return {"note": _("Its storage pool keeps no files: copy the disk into a file pool.")}
        return {"fix": f"file:{name}", "before": f"{source.get('pool')}/{source.get('volume')}", "after": path}
    if value == "block":
        path = disk_of(tree, name).find("source").get("dev")
        details = vm.proxy._volume_details(path)
        if details is None:
            return {"note": _("No storage pool of the host has this device: copy the disk into a file pool by hand.")}
        return {"move": name, "path": path, "size": details[1], "pools": _pools(vm, details[1])}
    return {"note": _("A disk on this kind of storage takes no external snapshots. Copy it into a file pool by hand.")}


def suggestions(vm):
    """The VM's findings nobody acknowledged, each with its change."""
    tree = etree.fromstring(vm.inst_xml)
    rows = []
    for key, value, _tab, text in findings(vm.inst_xml):
        if vm.tuning_ack.get(key) == signature(vm, key, value):
            continue
        rows.append({"key": key, "text": text, "name": _("Disk %(dev)s") % {"dev": key.partition("-")[2]},
                     **_change(vm, tree, key, value)})
    return rows


def seen(xml):
    return hashlib.sha256(xml.encode()).hexdigest()


@superuser_only
@require_GET
@never_cache
def suggested_fixes(request, pk):
    """The section's form, loaded when it opens: what it suggests is read from the host."""
    vm = get_instance(request.user, pk, perm_type="change")
    context = {"instance": vm}
    try:
        if vm.persistent:
            rows = suggestions(vm)
            context.update(
                seen=seen(vm.inst_xml), saved=vm.has_managed_save_image, running=vm.status != 5,
                changes=[row for row in rows if "fix" in row], moves=[row for row in rows if "move" in row],
                notes=[row for row in rows if "note" in row])
        else:
            context["error"] = _("A VM that exists only while it runs has no settings to change.")
    except libvirtError as err:
        context["error"] = error_text(request, err)
    return render(request, "instances/fixes_form.html", context)


@require_POST
@superuser_only
@serialize_instance_mutation
def apply_fixes(request, pk):
    """Makes the chosen changes in one save, only as they were shown."""
    vm = get_instance(request.user, pk, perm_type="change")
    chosen = set(request.POST.getlist("fix"))
    if not chosen:
        messages.error(request, _("Choose at least one change"))
        return _back(request, pk, "optimize")
    try:
        xml = vm.inst_xml
        offered = [row["fix"] for row in suggestions(vm) if "fix" in row]
        if request.POST.get("seen") != seen(xml) or not chosen <= set(offered) or not vm.persistent:
            messages.error(request, _("The VM's settings changed meanwhile; review them again"))
            return _back(request, pk, "optimize")
        keys = [key for key in offered if key in chosen]
        with audit_vm(request, vm, "fix settings: " + ", ".join(keys)):
            vm.proxy.apply_fixes(keys, xml)
    except libvirtError as err:
        messages.error(request, error_text(request, err))
        return _back(request, pk, "optimize")
    text = ngettext("%(count)s setting fixed.", "%(count)s settings fixed.", len(keys)) % {"count": len(keys)}
    if vm.proxy.get_status() != 5:
        text += " " + _("The VM uses it after it is shut down and started again.")
    messages.success(request, text)
    return _back(request, pk, "optimize")
