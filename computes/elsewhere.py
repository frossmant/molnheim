"""Whether the VMs that are to start again on another host could: their disks and networks are looked for on each host they may go to, continually
and not only when it is too late. Instance.elsewhere keeps the answers."""
import logging
import threading
from datetime import timedelta

from django.db import close_old_connections
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_noop
from libvirt import libvirtError
from lxml import etree

from operations.alerts import alert
from operations.utils import said, say

from . import focus, lost
from .failover import Where
from .models import Cluster

logger = logging.getLogger(__name__)
EVERY = timedelta(minutes=15)
# file systems that give a file the same number on every host: another number is another file
NUMBERED = {"nfs", "ceph", "gfs/gfs2", "gfs2", "ocfs2", "lustre", "gpfs"}
_running = None


def ask(vms, target):
    """{VM: why it could not start on the target, a message, or [] when it has all its disks and networks}. Raises libvirtError when the target
    cannot be asked. elsewhere["files"] of a VM: the numbers of its files where it runs."""
    needs, found = {}, {}
    for vm in vms:
        xml = lost.latest_xml(vm)
        if xml is None:
            found[vm.pk] = say(gettext_noop("Its settings were never read"))
            continue
        tree = etree.fromstring(xml)
        disks, _media, links = lost._needs(tree)
        needs[vm.pk] = vm.elsewhere.get("files", {}), disks, set(tree.xpath("devices/interface[@type='network']/source/@network")), links
    if not needs:
        return found
    files, _media, there = lost.look(target, sorted({path for _numbers, disks, _nets, _links in needs.values() for path in disks}), [],
                                     sorted({link for _numbers, _disks, _nets, links in needs.values() for link in links}))
    networks = {net.name() for net in target.connection.listAllNetworks() if net.isActive()} if any(nets for _numbers, _disks, nets, _links in needs.values()) else set()
    for pk, (numbers, disks, nets, links) in needs.items():
        found[pk] = _why(target, numbers, disks, nets, links, files, networks, there)
    return found


def _why(target, numbers, disks, nets, links, files, networks, there):
    for path in disks:
        if path not in files:
            return say(gettext_noop("%(host)s does not have the disk %(path)s"), host=target.name, path=path)
        if files[path][1] not in lost.SHARED:
            return say(gettext_noop("On %(host)s the disk %(path)s is not on storage that hosts share: it may be another file"), host=target.name, path=path)
        if path in numbers and files[path][1] in NUMBERED and files[path][2] != numbers[path]:
            return say(gettext_noop("On %(host)s the disk %(path)s is another file than the one the VM runs on"), host=target.name, path=path)
    if missing := [*sorted(nets - networks), *(link for link in links if link not in there)]:
        return say(gettext_noop("%(host)s does not have these networks of the VM: %(names)s"), host=target.name, names=", ".join(missing))
    return []


def ready(vm):
    """Whether a host has all it needs; None when that is not known yet."""
    answers = vm.elsewhere.get("hosts")
    return None if answers is None else any(not why for why in answers.values())


def failing():
    """The VMs that are to start again elsewhere and could on no host, each with why (restart_why)."""
    from instances.models import Instance

    rows = []
    for vm in Instance.objects.exclude(elsewhere={}).select_related("compute").order_by("name"):
        if ready(vm) is False:
            vm.restart_why = next(iter(vm.elsewhere["hosts"].values()), None) or say(gettext_noop("No host of the cluster is chosen for it"))
            rows.append(vm)
    return rows


def numbered(host, vms):
    """Gives each VM of the host the numbers of its disks' files there; one that cannot be asked now keeps what is known."""
    disks = {vm.pk: lost._needs(etree.fromstring(xml))[0] for vm in vms if (xml := lost.latest_xml(vm))}
    if host.status is not True or not any(disks.values()):
        return
    try:
        files = lost.look(host, sorted({path for paths in disks.values() for path in paths}), [], [])[0]
    except libvirtError as error:
        logger.warning("%s could not be asked for the disks of its VMs: %s", host.name, said(error))
        return
    for vm in vms:
        vm.elsewhere = {**vm.elsewhere, "files": {path: files[path][2] for path in disks.get(vm.pk, ()) if path in files and files[path][1] in NUMBERED}}


def look(cluster):
    """Asks the hosts of one cluster for the VMs that are to start again on them."""
    from instances.models import Instance

    hosts = focus.members(cluster)
    vms = list(focus.restarted(hosts).prefetch_related("saved_configs"))
    Instance.objects.filter(compute__in=hosts).exclude(pk__in=[vm.pk for vm in vms]).exclude(elsewhere={}).update(elsewhere={})
    if len(hosts) < 2 or not vms:
        return
    where, answers = Where(hosts, cluster.failover), {vm.pk: {} for vm in vms}
    was = {vm.pk: ready(vm) for vm in vms}
    for host in hosts:
        numbered(host, [vm for vm in vms if vm.compute_id == host.pk])
    for host in hosts:
        there = [vm for vm in vms if host.pk in where.of(vm)]
        if not there:
            continue
        try:
            found = ask(there, host) if host.status is True else None
        except libvirtError as error:
            logger.warning("%s could not be asked for the disks of VMs: %s", host.name, said(error))
            found = None
        for vm in there:
            if found is not None:
                answers[vm.pk][str(host.pk)] = found[vm.pk]
            elif str(host.pk) in vm.elsewhere.get("hosts", {}):  # it does not answer now: as it was
                answers[vm.pk][str(host.pk)] = vm.elsewhere["hosts"][str(host.pk)]
    now = timezone.now().timestamp()
    for vm in vms:
        if not answers[vm.pk] and where.of(vm):
            continue  # none of its hosts has answered yet
        vm.elsewhere = {"at": now, "hosts": answers[vm.pk], "files": vm.elsewhere.get("files", {})}
        Instance.objects.filter(pk=vm.pk).update(elsewhere=vm.elsewhere)
        if ready(vm) is False and was[vm.pk] is not False:
            why = next(iter(vm.elsewhere["hosts"].values()), None) or say(gettext_noop("No host of the cluster is chosen for it"))
            _tell(vm, why)
        elif ready(vm) and was[vm.pk] is False:
            _tell(vm, say(gettext_noop("Another host has its disks and networks again.")), resolved=True)


def _tell(vm, why, resolved=False):
    alert(say(gettext_noop("%(vm)s could not start on another host"), vm=vm.name), why, event="vm.no_restart", resolved=resolved, vm=vm,
          path=reverse("instances:instance", args=[vm.pk]) + "#options")


def run():
    """The worker's periodic task, in a thread of its own: a host may take long to answer."""
    global _running
    if _running and _running.is_alive():
        return
    old, due = (timezone.now() - EVERY).timestamp(), []
    for cluster in Cluster.objects.all():
        hosts = focus.members(cluster)
        if focus.restarted(hosts).filter(Q(elsewhere={}) | Q(elsewhere__at__lt=old)).exists() or leftover(hosts):
            due.append(cluster)
    if not due:
        return

    def work():
        try:
            for cluster in due:
                try:
                    look(cluster)
                except Exception:  # one cluster's does not keep another's from being asked
                    logger.exception("looking for the disks of the VMs of cluster %s elsewhere failed", cluster.pk)
        finally:
            close_old_connections()

    _running = threading.Thread(target=work, name="elsewhere", daemon=True)
    _running.start()


def leftover(hosts):
    """Whether answers are kept of VMs that no longer are to start again elsewhere."""
    from instances.models import Instance

    return Instance.objects.filter(compute__in=hosts).exclude(elsewhere={}).exclude(pk__in=focus.restarted(hosts).values("pk")).exists()
