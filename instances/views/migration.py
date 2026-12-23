# Modified for Molnheim.
from admin.decorators import superuser_only
from computes.models import Compute
from django.contrib import messages
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from lxml import etree
from libvirt import VIR_DOMAIN_XML_INACTIVE, libvirtError
from instances.tuning import migration_volumes
from computes.apart import neighbours
from operations import claims, jobs
from molnheim.middleware import error_text
from vrtManager.instance import wvmInstances
from vrtManager.instance.migration import destination_cpu, qemu_of
from . import _back, _busy, get_instance, get_safe_redirect


def migration_refusal(instance, computes_count, host_devices, *, snapshot_count=None):
    # what keeps the Migrate tab from migrating the VM to any destination
    if computes_count == 1:
        return _("There is no other host to migrate to.")
    elif instance.status not in (1, 3, 5):
        return _("A VM migrates when it is running, paused or shut off.")
    elif (instance.snapshots if snapshot_count is None else snapshot_count):
        return _("A VM with snapshots cannot be migrated: its snapshots stay on this host. Delete them first.")
    elif any(host_devices):
        return _("A VM with host devices cannot be migrated: the destination may not have them. Remove them first.")
    else:
        return None


@require_POST
@superuser_only
def migrate(request, pk):
    get_instance(request.user, pk)
    compute_id = request.POST.get("compute_id", "")
    if not compute_id.isdigit():
        raise Http404
    target_host = get_object_or_404(Compute, pk=compute_id)
    raw = {"instance": pk, "target": target_host.pk, "live": request.POST.get("live_migrate"),
           "unsafe": request.POST.get("unsafe_migrate"),
           "autoconverge": request.POST.get("autoconverge"), "compress": request.POST.get("compress"),
           "delete_source": request.POST.get("delete_source"),
           "disk_pools": {key.removeprefix("pool-"): value for key, value in request.POST.items()
                          if key.startswith("pool-")}}
    try:
        op = jobs.submit("instance.migrate", request.user, raw, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        return _busy(request, pk, busy)
    except (jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return get_safe_redirect(request, default=reverse("instances:instance", args=[pk]))


@require_POST
@superuser_only
def move_disk(request, pk):
    get_instance(request.user, pk)
    raw = {"instance": pk, "dev": request.POST.get("dev", ""), "pool": request.POST.get("pool", "")}
    try:
        op = jobs.submit("disk.move", request.user, raw, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        return _busy(request, pk, busy)
    except (jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return _back(request, pk, "disks")


@superuser_only
def migrate_targets(request, pk):
    """The Migrate tab's destinations that cannot be chosen, {id: why}: one
    that cannot be reached, or the VM's own host under another record.
    Loaded when the tab opens, so the page does not wait for the hosts."""
    from instances.jobs import migration_target

    instance = get_instance(request.user, pk)
    if instance.held_by_job:
        return JsonResponse({"detail": _("Wait for the current VM job to finish.")}, status=409)
    refused = {}
    for target in Compute.objects.exclude(pk=instance.compute_id):
        try:
            migration_target(instance, target.pk)
        except libvirtError as err:
            refused[target.pk] = error_text(request, err)
    return JsonResponse(refused)


def _interfaces(dest):
    """The destination's interface names, or None when it does not tell."""
    try:
        # The SSH fallback also returns an empty list when no reading was possible.
        return set(dest.get_ifaces()) or None
    except libvirtError:
        return None


@superuser_only
def migrate_plan(request, pk):
    """The disks of the Migrate tab for the chosen destination, loaded when
    one is chosen: each with the pools of the destination it can be copied
    into, or the storage both hosts share."""
    instance = get_instance(request.user, pk)
    if instance.held_by_job:
        return JsonResponse({"detail": _("Wait for the current VM job to finish.")}, status=409)
    compute_id = request.GET.get("compute_id", "")
    if not compute_id.isdigit():
        raise Http404
    target = get_object_or_404(Compute, pk=compute_id)
    try:
        dest = wvmInstances(target.hostname, target.login, target.password, target.type)
        pools = [{"name": name, "free": pool.info()[3]} for name, (pool, directory) in sorted(dest.file_pools().items())]
        domain = instance.proxy.instance
        definitions = (domain.XMLDesc(0), domain.XMLDesc(VIR_DOMAIN_XML_INACTIVE))
        trees = [etree.fromstring(xml) for xml in definitions]
        platforms = list(dict.fromkeys(map(qemu_of, definitions)))
        checked = [dest.check_emulator(*platform) for platform in platforms]
        shut_off = instance.proxy.get_status() == 5
        cpu = trees[0].find("cpu")
        cpu_checked = destination_cpu(dest, trees[0], platforms[0]) if not shut_off else None
        warnings = dest.check_migration_networks(instance.proxy, trees)
        devices = sorted({dev for tree in trees for dev in tree.xpath(
            "devices/interface[@type='bridge']/source/@bridge | devices/interface[@type='direct']/source/@dev")})
        there = _interfaces(dest) if devices else None
        disks, pending = dest.migration_plan(instance.proxy, *definitions)
        context = {"apart": neighbours(instance, target), "network_warnings": warnings, "platforms": platforms, "machine_checked": all(checked),
                   "cpu_checked": cpu_checked, "cpu_model": trees[0].findtext("cpu/model"),
                   "cpu_mode": cpu.get("mode") if cpu is not None else None,
                   "required_features": trees[0].xpath("cpu/feature[@policy='require']/@name"),
                   "interfaces_unknown": bool(devices) and there is None,
                   "missing_devices": [dev for dev in devices if there is not None and dev not in there],
                   "devices": [dev for dev in devices if there is None or dev in there],
                   "disks": disks, "pending": pending, "pools": pools, "shut_off": shut_off,
                   "missing_volumes": migration_volumes(dest, definitions)}
    except libvirtError as err:
        context = {"error": error_text(request, err)}
    return render(request, "instances/migrate_plan.html", context)
