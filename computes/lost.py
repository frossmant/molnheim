"""What becomes of a host's VMs when it fails: which of them another host could take, asked while it runs, and starting
them there once it is lost. A VM that runs twice on one disk destroys it: the host's BMC (computes.rescue) or an
administrator says that the host is off, and each VM is checked again before it starts (computes.jobs.StartElsewhere)."""
import hashlib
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
from operations.utils import words as words_of
from vrtManager import util
from vrtManager.connection import CONN_SSH
from vrtManager.instance import HOST_DEVICES, wvmInstances
from vrtManager.instance.migration import qemu_of

from . import bmc, drills, focus
from .apart import Apart, forbidden, refuse
from .failover import Where, behaviour
from .models import Cluster, Compute
from .reach import Reach
from .remote import ssh, words
from .spare import memory, own

GONE_FOR = timedelta(minutes=3)  # a host is lost after this long without an answer
LATE = 60  # seconds after it was lost in which a disk may still be written: the clocks differ
SHARED = {"nfs", "ceph", "gfs/gfs2", "gfs2", "ocfs2", "lustre", "gpfs", "smb2", "cifs"}  # stat -f, of a file system several hosts have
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
    if power_of(host) == bmc.ON:
        raise util.OperationError(gettext_noop("The BMC of %(host)s says that it is switched on, so its VMs may still run. Switch its power off first."), host=host.name)
    return since


def power_of(host):
    """What the host's BMC says of its power: bmc.ON or OFF; None without a BMC, or when it does not answer, as one without power."""
    if not bmc.known(host):
        return None
    try:
        return bmc.state(host)
    except util.OperationError:
        return None


def tpm_backup(uuid):
    """The newest ready backup of the VM that has its TPM, or None."""
    from vmbackups.models import Backup, BackupFile

    return Backup.objects.filter(vm_uuid=uuid, state=Backup.READY, damage=[], files__role=BackupFile.TPM).order_by("-created_at").first()


def tpm_for(conn, target, uuid):
    """{name: contents} for the VM's TPM: as the panel copied it, or from a backup when that is newer or there is no copy."""
    from instances.restart_copy import blank, tpm_of

    if blank(uuid, "tpm"):
        return {}
    copy, backup = tpm_of(uuid), tpm_backup(uuid)
    return copy[0] if copy and not (backup and backup.created_at > copy[1]) else tpm_of_backup(conn, target, uuid)


def put_nvram(conn, target, uuid, xml):
    """(the definition, the file made or None): writes the UEFI settings that the panel copied where libvirt looks for them. On storage that the
    hosts share they are there already. A file of that name may be another VM's: then it gets one of its own."""
    from instances.restart_copy import nvram_of, parts
    from vmbackups.jobs import _owner
    from vrtManager.backup import remove_files
    from vrtManager.connection import NVRAM_DIR

    path, copy = parts(xml)[0], nvram_of(uuid)
    if not path or not copy:
        return xml, None
    try:
        done = subprocess.run(ssh(target), input=f"stat -f -c %T {NVRAM_DIR}\n".encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError, ValidationError):
        done = None
    if done is None or not (kind := done.stdout.decode("ascii", "replace").strip()):
        raise util.OperationError(gettext_noop("%(host)s could not be asked over SSH"), host=target.name)
    if kind in SHARED:
        return xml, None
    name = path.rpartition("/")[2]
    with conn._nvram_pool() as pool:
        if name in pool.listVolumes():
            stem, dot, end = name.rpartition(".")
            name = f"{stem or end}-{uuid[:8]}{dot}{end if stem else ''}"
            if name in pool.listVolumes():  # from an earlier stay of this VM
                remove_files(pool, [name])
        conn.upload_volume(pool, name, copy[0], owner=_owner(), mode="0600")
    tree = etree.fromstring(xml)
    node = tree.find("os/nvram")
    if (source := node.find("source")) is not None:
        source.set("file", f"{NVRAM_DIR}/{name}")
    else:
        node.text = f"{NVRAM_DIR}/{name}"
    return etree.tostring(tree, encoding="unicode"), f"{NVRAM_DIR}/{name}"


def tpm_kept(uuid):
    from instances.restart_copy import blank, tpm_of

    return blank(uuid, "tpm") or bool(tpm_of(uuid)) or tpm_backup(uuid)


def tpm_of_backup(conn, target, uuid):
    """{name: contents} of the TPM's state in that backup, read on the host the VM is to start on."""
    from vmbackups.models import BackupFile
    from vrtManager.backup import get_file, target_pool

    backup = tpm_backup(uuid)
    row = backup and backup.target.pool_on(target)
    if not row:
        raise util.OperationError(gettext_noop("%(host)s cannot read a backup with the TPM of the VM"), host=target.name)
    pool, found = target_pool(conn, row.pool, row.pool_uuid), {}
    for file in backup.files.filter(role=BackupFile.TPM):
        if not file.dev or "/" in file.dev or file.dev.startswith("."):
            raise util.OperationError(gettext_noop("The backup's TPM state file %(name)s is not a plain file name"), name=file.dev)
        data = get_file(conn, pool, file.volume)
        if file.sha256 and hashlib.sha256(data).hexdigest() != file.sha256:
            raise util.OperationError(gettext_noop("The TPM in the backup is damaged"))
        found[file.dev] = data
    return found


def put_tpm(conn, uuid, files):
    """Writes the TPM's state where libvirt looks for it, in place of what an earlier stay of the VM left there."""
    from vrtManager.backup import remove_files

    with conn._tpm_pool(uuid, build=True) as pool:
        remove_files(pool, [name for name in pool.listVolumes() if not name.startswith(".")])
        for name, data in files.items():
            conn.upload_volume(pool, name, data, owner=(0, 0), mode="0600")  # root's: libvirt gives it to swtpm as the VM starts


def latest_xml(vm):
    row = vm.saved_configs.first()
    return row.xml if row else None


def stays(xml, uuid=""):
    """Why a VM of that definition starts on no other host, or None. uuid: the VM's, whose TPM a backup may have."""
    tree = etree.fromstring(xml)
    if tree.xpath(HOST_DEVICES):
        return _("It uses a device of its host")
    if tree.xpath("devices/tpm[backend/@type='emulator']") and not (uuid and tpm_kept(uuid)):
        return _("What its TPM holds is on its host, and neither the panel nor a backup has it")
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
    """What the target sees of the paths and network devices, read over SSH: ({path: (last written, file system, its number there)}, {media there}, {links there})."""
    if target.type != CONN_SSH:
        raise util.OperationError(gettext_noop("%(host)s is not reached over SSH, so its disks cannot be checked"), host=target.name)
    paths = [*disks, *media]
    script = "export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin\nn=0\nfor p in " + words(*paths) + "\ndo\n" + """\
  if [ -f "$p" ]; then echo "file $n $(stat -L -c '%Y %i' -- "$p") $(stat -f -c %T -- "$p")"; fi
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
    found = {int(n): (int(at), kind, int(number)) for n, at, number, kind in re.findall(r"^file (\d+) (\d+) (\d+) (\S+)$", text, re.M)}
    there = {int(n) for n in re.findall(r"^link (\d+)$", text, re.M)}
    return ({path: found[n] for n, path in enumerate(disks) if n in found}, {path for n, path in enumerate(media, len(disks)) if n in found},
            {name for n, name in enumerate(links) if n in there})


def ready(vm, xml, target, since):
    """The definition to start the VM with on the target; refuses (OperationError) one that cannot start there, or whose
    disks somebody still writes. since: when its host was lost."""
    from instances.models import Instance

    if xml is None:
        raise util.OperationError(gettext_noop("Its settings were never read"))
    if why := stays(xml, vm.uuid):
        raise util.OperationError(why)
    target.refuse_new_vms()
    if not target.status:
        raise util.OperationError(gettext_noop("%(compute)s is not reachable"), compute=target.name)
    refuse(vm.pk, target)
    if Instance.objects.filter(uuid=vm.uuid).exclude(pk=vm.pk).exists():
        raise util.OperationError(gettext_noop("The panel knows this VM on another host too"))
    tree = etree.fromstring(xml)
    conn = wvmInstances(target.hostname, target.login, target.type)
    try:
        conn.wvm.lookupByUUIDString(vm.uuid)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise
    else:
        raise util.OperationError(gettext_noop("%(host)s has this VM already"), host=target.name)
    conn.check_emulator(*qemu_of(xml))
    if tree.find("devices/tpm") is not None and not conn.get_tpm_model(*qemu_of(xml)[1:3]):
        raise util.OperationError(gettext_noop("This host offers no TPM 2.0: install swtpm on it"))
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
        written, kind = files[path][:2]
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
    left, plan, waiting = dict(room), {}, dict(rows)
    for vm, need in sorted(rows, key=lambda row: (-row[1], row[0])):
        fits = [pk for pk in allowed.get(vm, ()) if left.get(pk, 0) >= need and apart.allows(vm, pk)]
        if fits:
            best = min(fits, key=lambda pk: (apart.clashes(vm, pk), apart.crowds(vm, left[pk], waiting), -left[pk], pk))
            left[best] -= need
            apart.move(vm, best)
            plan[vm] = best
            waiting.pop(vm)
    return plan


def _others(request, host):
    """(the hosts that could take its VMs, the memory each has left)"""
    from .views import read_hosts

    peers = [other for other in Compute.objects.exclude(pk=host.pk).order_by("name") if host.shares_cluster(other) or not host.cluster]
    read_hosts(peers)
    peers = [other for other in peers if other.status is True and other.shown_capacity and not other.maintenance and not other.read_only]
    return peers, {other.pk: (other.shown_capacity["memory"] - other.shown_capacity["assigned"]["running"]) // 1024 - own(Cluster.of(host)) for other in peers}


def outlook(vms, running, peers, room, reach, alive=True, first=(), where=None, near=None):
    """Of a host's VMs those to tell of (while it is alive, those that run), each with ran, memory (KiB), why it goes nowhere or goes, the name
    of the host it fits on, and choices. first: [the keys of those that get their room before all others, then the next ones, ...].
    where(VM): the keys of the hosts it is to start on; choices has the others too, for an administrator.
    near(VM): of those the ones to take first, as failover.Where.of_first gives them. A host that does not answer is not asked: each of its VMs is checked as it starts."""
    from instances.restart_copy import blank, nvram_of, tpm_of

    names, rows, allowed, choices, sizes, by_pk = {peer.pk: peer.name for peer in peers}, [], {}, {}, [], {peer.pk: peer for peer in peers}
    for vm in vms:
        xml = latest_xml(vm)
        vm.ran, vm.why, vm.memory, vm.notes = vm.uuid in running, None, memory(xml) if xml else 0, []
        if alive and not vm.ran:
            continue
        if alive and vm.info:
            vm.memory = vm.info[1]  # the most it may take, KiB
        rows.append(vm)
        if xml is None:
            vm.why = _("Its settings were never read")
        elif why := stays(xml, vm.uuid):
            vm.why = why
        elif not peers:
            vm.why = _("There is no other host in its cluster that can take it")
        elif alive:
            refusals = {pk: reach.refusal(vm, by_pk[pk]) for pk in names}
            allowed[vm.pk] = [pk for pk, why in refusals.items() if why is None]
            if not allowed[vm.pk]:
                vm.why = " · ".join(dict.fromkeys(str(why) for why in refusals.values()))
        else:
            allowed[vm.pk] = [pk for pk in names if not forbidden(vm.pk, by_pk[pk])]
            if not allowed[vm.pk]:
                vm.why = _("A placement rule lets it run on none of the other hosts")
        choices[vm.pk] = allowed.get(vm.pk, [])
        if vm.why is None and where:
            allowed[vm.pk] = [pk for pk in choices[vm.pk] if pk in where(vm)]
            if not allowed[vm.pk]:
                vm.why, vm.full = _("The hosts it is to start again on cannot take it: see its own host and the redundancy group"), True
        if vm.why is None:
            nvram, tpm = nvram_of(vm.uuid), tpm_of(vm.uuid)
            if "<nvram" in xml and not nvram and not blank(vm.uuid, "nvram"):
                vm.notes.append(_("Starts with new UEFI settings: the old ones are on its host"))
            elif "<nvram" in xml and nvram:
                vm.notes.append(_("Starts with its UEFI settings of %(time)s") % {"time": f"{timezone.localtime(nvram[1]):%Y-%m-%d %H:%M}"})
            backup = tpm_backup(vm.uuid) if "<tpm" in xml else None
            if "<tpm" in xml and tpm and not (backup and backup.created_at > tpm[1]):
                vm.notes.append(_("Starts with its TPM of %(time)s") % {"time": f"{timezone.localtime(tpm[1]):%Y-%m-%d %H:%M}"})
            elif backup:
                vm.notes.append(_("Starts with the TPM of its backup of %(time)s. BitLocker may ask for its recovery key.") % {
                    "time": f"{timezone.localtime(backup.created_at):%Y-%m-%d %H:%M}"})
            if vm.ran:
                sizes.append((vm.pk, vm.memory))
    apart = Apart.read()
    for vm in rows if near else ():
        if pks := near(vm):
            apart.prefer[vm.pk] = [*apart.prefer.get(vm.pk, []), *pks]
    left, plan, seen = dict(room), {}, set()
    for turn in [*first, {vm for vm, _need in sizes}]:
        now = [row for row in sizes if row[0] in turn and row[0] not in seen]
        seen |= {vm for vm, _need in now}
        there, needs = place(now, left, allowed, apart), dict(now)
        for vm, pk in there.items():
            left[pk] -= needs[vm]
        plan |= there
    for vm in rows:
        vm.goes, vm.choices = names.get(plan.get(vm.pk)), [(pk, names[pk], pk == plan.get(vm.pk)) for pk in choices.get(vm.pk, ())]
        if vm.why is None and vm.ran and vm.goes is None:
            vm.why, vm.full = _("No other host has enough memory left"), True
    return rows


ASKED, AGAIN = 86400, 3600  # seconds until a cluster is asked again: one whose VMs all fitted, and one with some that did not


def run():
    """Asks of the hosts of one cluster, the one asked longest ago, which of their VMs would fit elsewhere; the Health page tells of those that
    would not. Only while all of its hosts answer: one that is away for a while is no finding."""
    from .views import read_fleet

    now, due = time.time(), []
    for cluster in Cluster.objects.all():
        members = [host for host in Compute.objects.filter(cluster=cluster.name) if cluster.contains(host)]
        if len(members) < 2 or not focus.restarted(members).exists():
            for host in members:
                if host.loss:
                    Compute.objects.filter(pk=host.pk).update(loss={})
            continue
        asked = min(host.loss.get("at", 0) for host in members)
        if now - asked > (AGAIN if any(host.loss.get("stuck") for host in members) else ASKED):
            due.append((asked, cluster.pk, cluster))
    if not due:
        return
    cluster = min(due)[2]
    members, hosts, instances, _loads, room, _sizes = read_fleet(cluster=cluster, leaving=True)
    whole = len(hosts) == len(members) and not any(host.maintenance for host in members)
    reach, first, roomy = Reach(None), set(focus.restarted(members).values_list("pk", flat=True)), focus.roomy(members)
    for host in members:
        if not whole:  # asked again in an hour, and what was found stays
            Compute.objects.filter(pk=host.pk).update(loss={**host.loss, "at": now if any(other.loss.get("stuck") for other in members) else now - ASKED + AGAIN})
            continue
        peers = [other for other in members if other.pk != host.pk and not other.read_only]
        vms = [vm for vm in instances if vm.compute_id == host.pk and not vm.is_template]
        rows = outlook(vms, {vm.uuid for vm in vms if vm.info and vm.info[0] in (1, 2, 3)}, peers, {pk: left - (own(cluster) if cluster.account["mode"] == "tell" else 0) for pk, left in room.items()}, reach, first=[roomy, first], where=(there := Where(members, cluster)).of, near=there.of_first)
        rows = [vm for vm in rows if vm.pk in first]
        Compute.objects.filter(pk=host.pk).update(loss={"at": now, "all": len(rows), "stuck": sorted(vm.name for vm in rows if vm.goes is None)[:200], "short": any(vm.goes is None for vm in rows if vm.pk in roomy)})


def sign(host):
    """What an acknowledgement holds for: other VMs are another finding."""
    return hashlib.sha256("\0".join(host.loss.get("stuck", [])).encode()).hexdigest()


def unsafe():
    """The hosts with VMs that fit on no other, which nobody acknowledged."""
    from .elsewhere import failing

    told = {(vm.compute_id, vm.name) for vm in failing()}  # those have a finding of their own
    rows = [{"host": host, "stuck": [name for name in host.loss["stuck"] if (host.pk, name) not in told], "all": host.loss["all"]}
            for host in Compute.objects.exclude(loss={}).order_by("name") if host.loss.get("stuck") and sign(host) != host.loss_accepted]
    return [row for row in rows if row["stuck"]]


@superuser_only
def failure(request, compute_id):
    """If the host fails: where its VMs could go; when it has: starting them there; when it is back: its old copies."""
    from instances.models import Instance, LostStart
    from instances.utils import read_list_rows

    host = get_object_or_404(Compute, pk=compute_id)
    if request.method == "POST":
        return (_clean if "clean" in request.POST else _switch if "power" in request.POST else _start)(request, host)
    alive = host.status is True
    peers, room = _others(request, host)
    vms = list(Instance.objects.filter(compute=host, is_template=False).order_by("name"))
    running = {dom.UUIDString() for dom in host.proxy.wvm.listAllDomains(VIR_CONNECT_LIST_DOMAINS_ACTIVE)} if alive else set(_ran(host))
    if alive:
        read_list_rows(vms, [host])
    cluster = Cluster.of(host)
    first = set(focus.restarted([host]).values_list("pk", flat=True))
    there = Where(focus.members(cluster), cluster) if cluster and host.host_group else None  # in no group, an administrator can start them on any
    rows = sorted(outlook(vms, running, peers, room, Reach(request), alive, [focus.roomy([host]), first], there.of if there else None, there.of_first if there else None), key=lambda vm: vm.pk not in first)
    # those that are redundant are to go on; where there are none, any
    only = bool(first)
    for vm in rows:
        vm.follows = vm.pk in first
        vm.chosen = vm.goes is not None and (vm.follows or not only)
    since = lost_since(host)
    asked = [vm for vm in rows if vm.ran and (vm.pk in first or not only)]
    fit = sum(vm.goes is not None for vm in asked)
    from power.models import StartOrder

    from .availability import drill
    from .models import Loss
    from .rescue import history

    order = {row.instance_id: row for row in StartOrder.objects.filter(instance__in=[vm.pk for vm in rows])}
    for vm in rows:
        vm.turn = order.get(vm.pk)
    if alive:  # as they would start
        rows.sort(key=lambda vm: (vm.pk not in first, vm.turn.place if vm.turn else 10**6, vm.name))
    loss = Loss.objects.filter(compute=host).first()
    old = list(LostStart.objects.filter(source=host, cleared_at=None).select_related("target").order_by("name"))
    return render(request, "computes/failure.html", {
        "compute": host, "alive": alive, "vms": rows, "fit": fit, "all": len(asked), "only": only, "auto": bool(first) and bool(cluster), "lost_after": behaviour(cluster, host.pk).lost_after if cluster else 0, "told": words_of(host.rescue["message"]) if host.rescue.get("message") else "", "peers": [(peer.name, max(room[peer.pk], 0) * 1024) for peer in peers],
        "since": since, "power": power_of(host), "bmc": bmc.known(host), "bmc_why": words_of(bmc.trouble(host)) if bmc.known(host) else "", "ready": not alive and since is not None and timezone.now() - since >= GONE_FOR, "old": old, "peer_hosts": peers, "loss": loss, "loss_rows": history(loss) if loss else [],
        "drills": drills.shown(host), "drill": drill(host, cluster, peers) if alive and "drill" in request.GET else None})


def _ran(host):
    power = getattr(host, "power", None)
    return power.running if power else []


def _switch(request, host):
    """Switches the power of a lost host off through its BMC, or on again."""
    here, wanted = redirect(reverse("host_failure", args=[host.pk])), request.POST["power"]
    if wanted not in (bmc.ON, bmc.OFF) or not bmc.known(host):
        return here
    if request.POST.get("name", "").strip() != host.name:
        messages.error(request, _("Write the host's name to switch its power."))
        return here
    since = lost_since(host)
    if host.status is True or since is None or timezone.now() - since < GONE_FOR:
        messages.error(request, _("The panel switches the power only of a host it has not reached for three minutes."))
        return here
    try:
        with audit(request, host, f"Compute {host.name}", f"switch its power {wanted} through its BMC"):
            bmc.switch(host, wanted)
    except libvirtError as err:
        messages.error(request, error_text(request, err))
    else:
        messages.success(request, _("The host is switched off.") if wanted == bmc.OFF else _("The host is switched on. It is reached once it has started."))
    return here


def _start(request, host):
    """Queues a job for each chosen VM, after the administrator said that the host is off."""
    from instances.models import Instance
    from power.models import StartOrder

    here = redirect(reverse("host_failure", args=[host.pk]))
    if request.POST.get("off") != "yes" and power_of(host) != bmc.OFF or request.POST.get("name", "").strip() != host.name:
        messages.error(request, _("Say that the host is off, and write its name."))
        return here
    if power_of(host) == bmc.ON:
        messages.error(request, _("The host's BMC says that it is switched on. Switch its power off first."))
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
            why = error_text(request, err) if isinstance(err, libvirtError) else _("Choose a host")
            messages.error(request, f"{vm.name}: {why}")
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


def clear_copy(host, row):
    """Removes the definition that a host which was lost still has of a VM (LostStart) that runs elsewhere."""
    from instances.models import LostStart

    if row.target is None or row.target.status is not True:
        raise util.OperationError(gettext_noop("The host it runs on cannot be asked"))
    row.target.proxy.wvm.lookupByUUIDString(row.uuid)  # it is there: raises otherwise
    try:
        dom = host.proxy.wvm.lookupByUUIDString(row.uuid)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise
    else:
        if dom.isActive():
            raise util.OperationError(gettext_noop("It runs on this host: force it off here first"))
        dom.undefineFlags(OLD_COPY)
    LostStart.objects.filter(pk=row.pk).update(cleared_at=timezone.now())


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
                clear_copy(host, row)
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
