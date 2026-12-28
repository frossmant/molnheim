"""The recovery plan of a cluster: what to do when everything was off, a host is lost or a VM's disks are, written for paper, as the panel
may be down too. It holds addresses and logins, and no password."""
from django.http import HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header, urlencode
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from instances.models import Instance
from operations.utils import words
from power.models import StartOrder
from vmbackups.models import Backup, BackupTargetPool

from . import availability, bmc, drills, focus, lost
from .failover import Where, behaviour, groups_of


def _place(row):
    """Where the files of a backup target are, as the host has it: the server's address with NFS."""
    row.path = row.server = ""
    if not row.compute.status:
        return row
    try:
        tree = etree.fromstring(row.compute.connection.storagePoolLookupByName(row.pool).XMLDesc(0))
    except (libvirtError, OSError):
        return row
    row.path, host, folder = tree.findtext("target/path") or "", tree.find("source/host"), tree.find("source/dir")
    if host is not None and folder is not None:
        row.server = f"{host.get('name')}:{folder.get('path')}"
    return row


def _hosts(cluster, members, answers, where, vms):
    by_pk = {host.pk: host for host in members}
    for host in members:
        groups = groups_of(cluster, host.pk)
        host.group_name = ", ".join(group["name"] for group in groups)
        host.takers = sorted(by_pk[pk].name for pk in where.takers(host.pk))
        host.minutes = behaviour(cluster, host.pk).lost_after if groups else 0
        host.by_itself = bool(groups and host.takers) and not bmc.trouble(host)
        host.guests = [vm for vm in vms if vm.compute_id == host.pk]
        host.ups_names = ", ".join(ups.name for ups in host.upses.all())
        host.address = host.hostname.rsplit("@", 1)[-1]
        host.tried = words(drills.stands(host)[1]) if host.drills else ""
        host.redundant = sum(answers[vm.pk].on for vm in host.guests if vm.pk in answers)


def _vm(vm, answer, where, names, backup):
    """What is told of a VM: its size and disks as last read, where it may start and its newest backup."""
    xml = lost.latest_xml(vm)
    tree = etree.fromstring(xml) if xml else None
    vm.memory_gib = round(int(tree.findtext("memory") or 0) / 1024**2, 1) if tree is not None else None
    vm.cpus = tree.findtext("vcpu") if tree is not None else ""
    vm.disk_paths = [source.get("file") or source.get("dev") or source.get("name") or "" for source in tree.xpath("devices/disk[not(@device) or @device='disk' or @device='lun']/source")] if tree is not None else []
    vm.goes = sorted(names[pk] for pk in where.of(vm) if pk in names) if answer and answer.on and not answer.stays else []
    vm.kept = backup


def told(cluster, panel=None):
    """What the plan of the cluster says. panel: the address of the panel; None: as its settings know it."""
    members = focus.members(cluster)
    vms = list(Instance.objects.filter(compute__in=members, is_template=False).select_related("compute").order_by("name"))
    places, where = dict(StartOrder.objects.filter(instance__in=vms).values_list("instance", "place")), Where(members, cluster)
    newest = {}
    for backup in Backup.objects.filter(instance__in=vms, state=Backup.READY, copy_of=None, damage=[]).select_related("target").order_by("created_at", "pk"):
        newest[backup.instance_id] = backup
    copies = {}
    for backup in Backup.objects.filter(instance__in=vms, state=Backup.READY, damage=[]).exclude(copy_of=None).select_related("target").order_by("created_at", "pk"):
        copies[backup.instance_id] = backup
    answers, names = focus.answers(members, cluster), {host.pk: host.name for host in members}
    for vm in vms:
        vm.place = places.get(vm.pk)
        _vm(vm, answers.get(vm.pk), where, names, newest.get(vm.pk))
        vm.copy = copies.get(vm.pk)
    vms.sort(key=lambda vm: (vm.place or 10**6, vm.name))
    _hosts(cluster, members, answers, where, vms)
    used = {backup.target_id for backup in [*newest.values(), *copies.values()]}
    return {"cluster": cluster, "members": members, "vms": vms, "numbered": bool(places), "bare": sum(not vm.kept for vm in vms), "now": timezone.localtime(),
               "pools": [_place(row) for row in BackupTargetPool.objects.filter(target__in=used, compute__in=members).select_related("target", "compute").order_by("target__name", "compute__name")],
               "panel": panel or cluster.plan_mail.get("panel", ""), "controllers": [host for host in members if bmc.known(host)]}


def as_file(cluster, context):
    """(its name, the page): the plan as one file."""
    return _("Recovery plan") + f" {cluster.name} {context['now']:%Y-%m-%d}.html", render_to_string("computes/plan_file.html", context)


def address(cluster):
    return reverse("recovery_plan") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})


@never_cache
@superuser_only
@require_GET
def page(request):
    navigation, cluster = availability._cluster(request)
    context = {**navigation, **told(cluster, request.build_absolute_uri("/")), "mailed": bool(cluster.plan_mail.get("to")), "mail_error": cluster.plan_mail.get("error")}
    if "download" not in request.GET:
        return render(request, "computes/plan.html", context)
    name, page_ = as_file(cluster, context)
    return HttpResponse(page_, headers={"Content-Disposition": content_disposition_header(True, name)})
