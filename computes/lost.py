"""What becomes of a host's VMs when it fails: which of them another host could take, asked while it runs, and starting
them there once it is lost. A VM that runs twice on one disk destroys it, so nothing here is done by itself: an
administrator says that the host is off, and each VM is checked again before it starts (computes.jobs.StartElsewhere)."""
import re
import socket
import subprocess
import time
from datetime import datetime, timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop, ngettext
from libvirt import (
    VIR_CONNECT_LIST_DOMAINS_ACTIVE,
    VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA,
    VIR_DOMAIN_UNDEFINE_KEEP_NVRAM,
    VIR_DOMAIN_UNDEFINE_MANAGED_SAVE,
    VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA,
    VIR_ERR_NO_DOMAIN,
    libvirtError,
)
from lxml import etree

from admin.decorators import superuser_only
from logs.audit import audit
from molnheim.middleware import error_text
from operations import claims, jobs
from operations.utils import busy_message
from vrtManager import util
from vrtManager.connection import CONN_SSH
from vrtManager.instance import HOST_DEVICES, wvmInstances
from vrtManager.instance.migration import qemu_of

from .apart import Apart
from .models import Compute
from .reach import Reach
from .remote import ssh, words

GONE_FOR = timedelta(minutes=3)  # a host is lost after this long without an answer
LATE = 60  # seconds after it was lost in which a disk may still be written: the clocks differ
SHARED = {"nfs", "ceph", "gfs/gfs2", "gfs2", "ocfs2", "lustre", "gpfs", "smb2", "cifs"}  # stat -f, of a file system several hosts have
OWN = 1 << 20  # KiB of memory left to a host
# the UEFI settings stay: on shared storage they are the running VM's
OLD_COPY = (VIR_DOMAIN_UNDEFINE_KEEP_NVRAM | VIR_DOMAIN_UNDEFINE_MANAGED_SAVE | VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
            | VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA)


def lost_since(host):
    """When the worker first did not reach the host, or None while it answers."""
    from instances.models import HostSample

    samples = HostSample.objects.filter(compute=host)
    answered = samples.filter(online=True).order_by("-at").values_list("at", flat=True).first()
    away = samples.filter(online=False, **({"at__gt": answered} if answered else {}))
    return away.order_by("at").values_list("at", flat=True).first()


def answers(host):
    """Whether anything of the host still answers: its SSH port says that it runs, also when libvirt does not."""
    if host.status:
        return True
    name, _sep, port = host.hostname.partition(":") if host.hostname.count(":") == 1 else (host.hostname, "", "")
    for number in {22, *([int(port)] if port.isdecimal() else [])}:
        try:
            socket.create_connection((name, number), timeout=3).close()
            return True
        except ConnectionRefusedError:
            return True  # its network does
        except OSError:
            continue
    return False


def refuse_alive(host):
    since = lost_since(host)
    if since is None or timezone.now() - since < GONE_FOR:
        raise util.OperationError(gettext_noop("%(host)s has not been away for three minutes: its VMs may still run"), host=host.name)
    if answers(host):
        raise util.OperationError(gettext_noop("%(host)s still answers on the network, so its VMs may still run. Switch its power off first."), host=host.name)
    return since


def latest_xml(vm):
    row = vm.saved_configs.first()
    return row.xml if row else None


def stays(xml):
    """Why a VM of that definition starts on no other host, or None."""
    tree = etree.fromstring(xml)
    if tree.xpath(HOST_DEVICES):
        return _("It uses a device of its host")
    if tree.xpath("devices/tpm[backend/@type='emulator']"):
        return _("What its TPM holds is on its host")
    if tree.xpath("devices/disk/encryption | devices/disk/source/encryption | devices/disk/auth | devices/disk/source/auth"):
        return _("A disk needs a secret that is kept on its host")
    if any(disk.get("type") != "file" for disk in tree.findall("devices/disk") if disk.get("device", "disk") in ("disk", "lun")):
        return _("A disk is not set up as a file")
    return None


def _needs(tree):
    """(its disks, its media, the bridges and devices of its network cards)"""
    disks, media = [], []
    for disk in tree.findall("devices/disk"):
        path = disk.xpath("string(source/@file)")
        if path:
            (disks if disk.get("device", "disk") in ("disk", "lun") else media).append(path)
    return disks, media, sorted(set(tree.xpath("devices/interface/source/@bridge | devices/interface/source/@dev")))


def look(target, disks, media, links):
    """What the target sees of the paths and network devices, read over SSH: ({path: (last written, file system)}, {media there}, {links there})."""
    if target.type != CONN_SSH:
        raise util.OperationError(gettext_noop("%(host)s is not reached over SSH, so its disks cannot be checked"), host=target.name)
    paths = [*disks, *media]
    script = "export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin\nn=0\nfor p in " + words(*paths) + "\ndo\n" + """\
  if [ -f "$p" ]; then echo "file $n $(stat -L -c %Y -- "$p") $(stat -f -c %T -- "$p")"; fi
  n=$((n+1))
done
n=0
for d in """ + words(*links) + """
do
  if [ -e "/sys/class/net/$d" ]; then echo "link $n"; fi
  n=$((n+1))
done
echo whole
"""
    try:
        done = subprocess.run(ssh(target), input=script.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
        text = done.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError, ValidationError):
        text = ""
    if not text.endswith("whole\n"):
        raise util.OperationError(gettext_noop("%(host)s could not be asked over SSH"), host=target.name)
    found = {int(n): (int(at), kind) for n, at, kind in re.findall(r"^file (\d+) (\d+) (\S+)$", text, re.M)}
    there = {int(n) for n in re.findall(r"^link (\d+)$", text, re.M)}
    return ({path: found[n] for n, path in enumerate(disks) if n in found}, {path for n, path in enumerate(media, len(disks)) if n in found},
            {name for n, name in enumerate(links) if n in there})


def ready(vm, xml, target, since):
    """The definition to start the VM with on the target; refuses (OperationError) one that cannot start there, or whose
    disks somebody still writes. since: when its host was lost."""
    from instances.models import Instance

    if xml is None:
        raise util.OperationError(gettext_noop("Its settings were never read"))
    if why := stays(xml):
        raise util.OperationError(why)
    target.refuse_new_vms()
    if not target.status:
        raise util.OperationError(gettext_noop("%(compute)s is not reachable"), compute=target.name)
    if Instance.objects.filter(uuid=vm.uuid).exclude(pk=vm.pk).exists():
        raise util.OperationError(gettext_noop("The panel knows this VM on another host too"))
    tree = etree.fromstring(xml)
    conn = wvmInstances(target.hostname, target.login, target.password, target.type)
    try:
        conn.wvm.lookupByUUIDString(vm.uuid)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise
    else:
        raise util.OperationError(gettext_noop("%(host)s has this VM already"), host=target.name)
    conn.check_emulator(*qemu_of(xml))
    networks = set(tree.xpath("devices/interface[@type='network']/source/@network"))
    if missing := sorted(networks - {net.name() for net in conn.wvm.listAllNetworks() if net.isActive()}):
        raise util.OperationError(gettext_noop("The destination host does not have these networks of the VM: %(names)s"), names=", ".join(missing))
    disks, media, links = _needs(tree)
    files, media_there, links_there = look(target, disks, media, links)
    if missing := [name for name in links if name not in links_there]:
        raise util.OperationError(gettext_noop("The destination host does not have these networks of the VM: %(names)s"), names=", ".join(missing))
    for path in disks:
        if path not in files:
            raise util.OperationError(gettext_noop("%(host)s does not have the disk %(path)s"), host=target.name, path=path)
        written, kind = files[path]
        if kind not in SHARED:
            raise util.OperationError(gettext_noop("On %(host)s the disk %(path)s is not on storage that hosts share: it may be another file"), host=target.name, path=path)
        if written > since.timestamp() + LATE:
            raise util.OperationError(gettext_noop("The disk %(path)s was written at %(time)s, after the host was lost: the VM may still run there"),
                                      path=path, time=f"{datetime.fromtimestamp(written, timezone.get_current_timezone()):%H:%M:%S}")
    return prepared(tree, media_there)


def prepared(tree, media):
    """As it was saved, but for media the new host does not have, and with a new console password: the saved one is not kept."""
    tree.attrib.pop("id", None)
    for disk in tree.xpath("devices/disk[@device='cdrom' or @device='floppy']"):
        if (source := disk.find("source")) is not None and source.get("file") not in media:
            disk.remove(source)
    for graphics in tree.xpath("devices/graphics[@type='vnc' or @type='spice']"):
        graphics.set("passwd", util.randomPasswd(length=8))
    return etree.tostring(tree, encoding="unicode")


def place(rows, room, allowed, apart):
    """{VM: host}: the largest first, each where the most memory is left of the hosts allowed to it, away from those a rule keeps it from."""
    left, plan = dict(room), {}
    for vm, memory in sorted(rows, key=lambda row: (-row[1], row[0])):
        fits = [pk for pk in allowed.get(vm, ()) if left.get(pk, 0) >= memory]
        if fits:
            best = min(fits, key=lambda pk: (apart.clashes(vm, pk), -left[pk], pk))
            left[best] -= memory
            apart.move(vm, best)
            plan[vm] = best
    return plan


def _others(request, host):
    """(the hosts that could take its VMs, the memory each has left)"""
    from .views import read_hosts

    peers = [other for other in Compute.objects.exclude(pk=host.pk).order_by("name") if host.shares_cluster(other) or not host.cluster]
    read_hosts(peers)
    peers = [other for other in peers if other.status is True and other.shown_capacity and not other.maintenance and not other.read_only]
    return peers, {other.pk: (other.shown_capacity["memory"] - other.shown_capacity["assigned"]["running"]) // 1024 - OWN for other in peers}


def _memory(xml):
    """KiB the VM starts with."""
    node = etree.fromstring(xml).find("memory")
    return 0 if node is None else int(node.text) // {"b": 1024, "bytes": 1024}.get(node.get("unit", "KiB"), 1) * {"MiB": 1024, "GiB": 1048576}.get(node.get("unit"), 1)


@superuser_only
def failure(request, compute_id):
    """If the host fails: where its VMs could go; when it has: starting them there; when it is back: its old copies."""
    from instances.models import Instance, LostStart
    from instances.utils import read_list_rows

    host = get_object_or_404(Compute, pk=compute_id)
    if request.method == "POST":
        return _clean(request, host) if "clean" in request.POST else _start(request, host)
    alive = host.status is True
    peers, room = _others(request, host)
    vms = list(Instance.objects.filter(compute=host, is_template=False).order_by("name"))
    running = {dom.UUIDString() for dom in host.proxy.wvm.listAllDomains(VIR_CONNECT_LIST_DOMAINS_ACTIVE)} if alive else set(_ran(host))
    if alive:
        read_list_rows(vms, [host])
    names, rows, allowed, sizes = {peer.pk: peer.name for peer in peers}, [], {}, []
    reach, by_pk = Reach(request), {peer.pk: peer for peer in peers}
    since = lost_since(host)
    for vm in vms:
        xml = latest_xml(vm)
        vm.ran, vm.why, vm.memory = vm.uuid in running, None, _memory(xml) if xml else 0
        if alive and not vm.ran:
            continue
        if alive and vm.info:
            vm.memory = vm.info[1]  # the most it may take, KiB
        rows.append(vm)
        if xml is None:
            vm.why = _("Its settings were never read")
        elif why := stays(xml):
            vm.why = why
        elif not peers:
            vm.why = _("There is no other host in its cluster that can take it")
        elif alive:
            refusals = {pk: reach.refusal(vm, by_pk[pk]) for pk in names}
            allowed[vm.pk] = [pk for pk, why in refusals.items() if why is None]
            if not allowed[vm.pk]:
                vm.why = " · ".join(dict.fromkeys(str(why) for why in refusals.values()))
        else:
            allowed[vm.pk] = list(names)  # each is checked as it starts
        if vm.why is None and "<nvram" in xml:
            vm.note = _("Starts with new UEFI settings: the old ones are on its host")
        if vm.why is None and vm.ran:
            sizes.append((vm.pk, vm.memory))
    plan = place(sizes, room, allowed, Apart.read())
    for vm in rows:
        vm.goes, vm.choices = names.get(plan.get(vm.pk)), [(pk, names[pk], pk == plan.get(vm.pk)) for pk in allowed.get(vm.pk, ())]
        if vm.why is None and vm.ran and vm.goes is None:
            vm.why, vm.full = _("No other host has enough memory left"), True
    fit = sum(vm.goes is not None for vm in rows if vm.ran)
    old = list(LostStart.objects.filter(source=host, cleared_at=None).select_related("target").order_by("name"))
    return render(request, "computes/failure.html", {
        "compute": host, "alive": alive, "vms": rows, "fit": fit, "all": sum(vm.ran for vm in rows), "peers": [(peer.name, max(room[peer.pk], 0) * 1024) for peer in peers],
        "since": since, "ready": not alive and since is not None and timezone.now() - since >= GONE_FOR, "old": old})


def _ran(host):
    power = getattr(host, "power", None)
    return power.running if power else []


def _start(request, host):
    """Queues a job for each chosen VM, after the administrator said that the host is off."""
    from instances.models import Instance
    from power.models import StartOrder

    here = redirect(reverse("host_failure", args=[host.pk]))
    if request.POST.get("off") != "yes" or request.POST.get("name", "").strip() != host.name:
        messages.error(request, _("Say that the host is off, and write its name."))
        return here
    chosen = Instance.objects.filter(compute=host, is_template=False, pk__in=[pk for pk in request.POST.getlist("vm") if pk.isdecimal() and len(pk) < 11])
    places = dict(StartOrder.objects.filter(instance__in=chosen).values_list("instance", "place"))
    chosen = sorted(chosen, key=lambda vm: (places.get(vm.pk, 10**6), vm.name))
    if not chosen:
        messages.error(request, _("Choose at least one VM"))
        return here
    try:
        refuse_alive(host)
    except libvirtError as err:
        messages.error(request, error_text(request, err))
        return here
    if not host.maintenance:  # nothing starts there by the panel when it is back
        with audit(request, host, f"Compute {host.name}", "maintenance on"):
            Compute.objects.filter(pk=host.pk, maintenance_since=None).update(maintenance_since=timezone.now())
    key, queued = request.POST.get("submission_key", ""), 0
    for vm in chosen:
        target = request.POST.get(f"target-{vm.pk}", "")
        try:
            jobs.submit("instance.start_elsewhere", request.user, {"instance": vm.pk, "source": host.pk, "target": target if target.isdecimal() else 0}, f"{key[:40]}-{vm.pk}")
            queued += 1
        except claims.Busy as busy:
            messages.error(request, f"{vm.name}: {busy_message(busy, request.user)}")
        except (ValueError, jobs.SubmissionConflict, libvirtError, Compute.DoesNotExist) as err:
            messages.error(request, f"{vm.name}: {error_text(request, err) if isinstance(err, libvirtError) else _('Choose a host')}")
    if queued:
        messages.success(request, ngettext("%(count)s VM is being started on another host", "%(count)s VMs are being started on other hosts", queued) % {"count": queued})
        return redirect("operations:jobs")
    return here


def note(host):
    """A host that was lost answers again: the VMs that run elsewhere since are not started there by libvirt, and one that
    runs there too is told at once."""
    from instances.models import LostStart
    from instances.monitoring import event

    rows = {row.uuid: row for row in LostStart.objects.filter(source=host, cleared_at=None)}
    if not rows:
        return
    there = {dom.UUIDString(): dom for dom in host.proxy.wvm.listAllDomains()}
    for uuid, row in rows.items():
        dom = there.get(uuid)
        if dom is None:
            LostStart.objects.filter(pk=row.pk).update(cleared_at=timezone.now())
            continue
        if dom.autostart():
            dom.setAutostart(0)
        if dom.isActive() and not row.twice:
            LostStart.objects.filter(pk=row.pk).update(twice=True)
            event(host.name, f"{row.name} runs on this host and on {row.target.name if row.target else 'another'}: force it off here at once", True,
                  notify="vm.fault", compute=host)
        elif row.twice and not dom.isActive():
            LostStart.objects.filter(pk=row.pk).update(twice=False)


def _clean(request, host):
    """Removes the definitions the lost host still has of VMs that run elsewhere; their disks are the VMs', and stay."""
    from instances.models import LostStart

    here = redirect(reverse("host_failure", args=[host.pk]))
    if host.status is not True:
        messages.error(request, _("The host cannot be reached"))
        return here
    removed = 0
    for row in LostStart.objects.filter(source=host, cleared_at=None).select_related("target"):
        try:
            with audit(request, host, f"VM {row.name}", "remove its old copy", instance=row.name, uuid=row.uuid):
                if row.target is None or row.target.status is not True:
                    raise util.OperationError(gettext_noop("The host it runs on cannot be asked"))
                row.target.proxy.wvm.lookupByUUIDString(row.uuid)  # it is there: raises otherwise
                dom = host.proxy.wvm.lookupByUUIDString(row.uuid)
                if dom.isActive():
                    raise util.OperationError(gettext_noop("It runs on this host: force it off here first"))
                dom.undefineFlags(OLD_COPY)
                LostStart.objects.filter(pk=row.pk).update(cleared_at=timezone.now())
            removed += 1
        except libvirtError as err:
            messages.error(request, f"{row.name}: {error_text(request, err)}")
    if removed:
        messages.success(request, ngettext("%(count)s old copy removed", "%(count)s old copies removed", removed) % {"count": removed})
    return here


def record(op, vm, target):
    """The panel's side of a VM that started on another host."""
    from instances.models import LostStart
    from instances.utils import record_migration
    from power.models import HostPower

    with transaction.atomic():
        LostStart.objects.update_or_create(uuid=vm.uuid, source_id=op.params["source"], cleared_at=None,
                                           defaults={"name": vm.name, "target": target, "username": op.username})
        row = HostPower.objects.select_for_update().filter(compute=op.params["source"]).first()
        if row:  # the start order does not start it there again
            for part in ("running", "autostart", "vms"):
                setattr(row, part, [uuid for uuid in getattr(row, part) if uuid != vm.uuid])
            row.save(update_fields=["running", "autostart", "vms"])
        if vm.compute_id != target.pk:
            record_migration(vm, target)


def wait_started(dom, seconds=5):
    """Whether it still runs a moment after its start."""
    time.sleep(seconds)
    return bool(dom.isActive())
