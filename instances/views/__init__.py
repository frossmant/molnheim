# Modified for Molnheim.
from contextlib import suppress
import functools
import os
import re
import subprocess
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

from accounts.models import UserInstance, UserSSHKey
from accounts.models import Role
from accounts.rights import VM_RIGHTS, create_places, groups_with, sees_all, visible_vms, vm_rights
from admin.decorators import superuser_only
from appsettings.settings import app_settings
from computes import focus, powersave
from computes import inventory as fleet_tree
from computes.failover import group_of
from computes.forms import TagsForm
from computes.models import Cluster, Compute, PowerGroup, Tag
from computes.validators import validate_hostname, validate_login
from computes.utils import (
    libvirt_compute_lock,
    libvirt_instance_lock,
    lock_ownership,
    refresh_instance_database,
    user_quota_lock,
)
from django.contrib import messages
from django.contrib.auth.models import User
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse, JsonResponse
from django.db import transaction
from django.db.models import Prefetch, prefetch_related_objects
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from molnheim.common_tags import binary_size
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters
from passlib.exc import PasswordValueError
from passlib.hash import sha512_crypt
from libvirt import VIR_DOMAIN_PAUSED, VIR_ERR_NO_DOMAIN, libvirtError
from logs.audit import audit_vm
from operations import claims, jobs
from operations.utils import HOST_BUSY, busy_message, summary
from molnheim.middleware import error_text, panel_page, panel_steps, same_origin_referer
from vrtManager import util
from vrtManager.instance import BYTES_MAX, IOPS_MAX, USAGE_MAX_WINDOW, VIR_ERR_AGENT_COMMAND_TIMEOUT
from vrtManager.nodedevs import device_names
from instances.chosen import scope_of, told
from instances.models import CloudTemplate, Instance, PowerSchedule, VMProfile, VMSample
from instances.activity import activity, blocks_reads, current_job, inventory_activity, percent_done, reservations
from vmbackups.models import last_backups
from vmbackups.utils import backup_problem, vm_tab

from .. import cloudinit
from .. import usage as vm_usage
from .. import restart_copy, utils, wastebasket
from ..api.serializers import DestroyOptionsSerializer
from ..forms import ConsoleForm
from ..snapshot_review import note_review
from ..states import STATES, UNKNOWN, allowed_actions

# the VM page waits this long (seconds) for the compute's drbdadm status
DRBD_STATUS_TIMEOUT = 10
# the stats tab sends the sample of each answer back with its next poll
STATS_SAMPLE_SIGNER = signing.TimestampSigner(salt="instances.stats-sample")


@panel_steps
def new_vm(request):
    """The first step of a new VM: its host."""
    computes = list(_listed_computes(request.user, Compute.objects.order_by("name")))
    from computes.apart import unwanted
    from computes.views import read_hosts

    computes = fleet_tree.scoped(request, computes)
    clusters = Cluster.objects.all()
    cluster = next((c for c in clusters if (c.datacenter, c.customer, c.name) ==
                    tuple(request.GET.get(k) for k in ("site", "customer", "cluster"))), None)
    if request.GET.get("group") and not cluster:
        raise Http404
    if cluster and cluster.placement_rule != "manual":
        read_hosts(computes)
    reachable = [c for c in computes if c.status is True and c.ram_usage is not None]
    # a rule it joins: a host that the rule wants is recommended, if there is one
    rules = list(cluster.apart_rules.prefetch_related("instances__compute", "hosts")) if cluster else []
    rule = next((rule for rule in rules if str(rule.pk) == request.GET.get("apart")), None)
    taken = unwanted(rule, computes) if rule else set()
    if cluster:
        from computes import redundancy

        waiting, recovery = redundancy.standing_by(cluster), redundancy.recovery(cluster)
    free = [c for c in reachable if c.pk not in taken] or reachable
    if cluster:
        free = redundancy.suggest(cluster, free)
    return render(request, "choose_host.html", {
        "computes": computes, "clusters": clusters, "cluster": cluster,
        "preferred": fleet_tree.choose_host(free, cluster.placement_rule) if cluster else None,
        "rules": rules, "rule": rule, "taken": taken, "waiting": waiting if cluster else (), "recovery": recovery if cluster else (),
        "reachable_computes": reachable,
    })


def index(request):
    if request.user.is_superuser and request.GET.get("new"):
        return new_vm(request)
    # a user who sees no hosts makes the panel read only those of their own VMs
    computes = list(_listed_computes(request.user, Compute.objects.order_by("name")))
    all_hosts = computes
    computes = fleet_tree.scoped(request, computes)
    # read first: the poll's first answer then tells a change made while the page was read
    vm_states = utils.vm_states(request.user, computes)
    for compute in computes:
        refresh_instance_database(compute)

    show_hosts = sees_all(request.user)
    own_hosts_down = False
    layout = getattr(getattr(request.user, "userattributes", None), "vm_layout", "")
    grouped = request.user.is_superuser and (layout or app_settings.VIEW_INSTANCES_LIST_STYLE) == "grouped"
    if grouped:
        # each host's VMs by name: the database keeps no order of its own
        prefetch_related_objects(computes, "tags", Prefetch("instance_set", queryset=Instance.objects.order_by("name")),
                                 "instance_set__userinstance_set__user", "instance_set__tags")
        instances = [inst for compute in computes for inst in compute.instance_set.all()]
    elif show_hosts:
        instances = list(Instance.objects.filter(compute__in=computes).order_by("name").select_related("compute").prefetch_related(
            "userinstance_set__user", "tags", "compute__tags"))
    else:
        instances = list(visible_vms(request.user).order_by("name").select_related("compute").prefetch_related("userinstance_set__user", "tags"))
        # other users get no host names or connection errors, only whether
        # a host of their own VMs is down
        own_hosts_down = any(c.status is not True for c in computes)
    if request.user.is_superuser and request.GET.get("site"):
        group = request.GET.get("group")
        instances = [vm for vm in instances if not vm.is_template and (not group or vm.vm_group == group or vm.vm_group.startswith(group + " / "))]
    utils.read_list_rows(instances, computes)
    navigation = fleet_tree.tree(request, all_hosts, rows=instances)
    if navigation.get("scope_group"):
        member_hosts = {vm.compute_id for vm in instances}
        computes = [host for host in computes if host.pk in member_hosts]
        navigation["group_overview"] = request.GET.get("tab") != "vms"
    states_url = reverse("instances:states")
    if navigation.get("scope_query"):
        states_url += "?" + navigation["scope_query"]

    down = [c for c in computes if c.status is not True and not c.slow]
    return render(
        request,
        "allinstances.html",
        {**navigation, "computes": computes, "show_hosts": show_hosts, "own_hosts_down": own_hosts_down,
         "fleet": fleet_summary(request.user, instances, computes),
         "grouped": grouped,
         "online_count": sum(c.status is True for c in computes),
         "may_create": not request.user.is_superuser and bool(create_places(request.user)),
         # the hosts a new VM can go to: one that stopped answering since status has no numbers
         "unreachable": why_unreachable(down), "unreachable_count": len(down),
         "slow_computes": [c for c in computes if c.status is not True and c.slow],
         **vm_list_context(request, instances, states_url, vm_states)},
    )


def why_unreachable(computes):
    """[(names, error)]: hosts that differ in their address alone share a line."""
    found = {}
    for compute in computes:
        error = compute.connection_error or ""
        found.setdefault(error.replace(compute.hostname, "…") if compute.hostname else error, []).append((compute.name, error))
    return [([name for name, _error in rows], rows[0][1] if len(rows) == 1 else error) for error, rows in found.items()]


def fleet_summary(user, instances, computes=()):
    """Reuse the authorized list snapshot without opening another host connection. The vCPUs and
    memory are of the VMs whose details the user may see (sized: whether there are any); assigned, a superuser's, is the running VMs'
    share of the memory of computes that answer."""
    known = [vm.info for vm in instances if vm.info and len(vm.info) >= 4]
    sized = known if user.is_superuser else [
        vm.info for vm in instances if vm.info and len(vm.info) >= 4 and "details" in (vm_rights(user, vm) or ())]
    running = [info for info in known if info[0] in (1, 2)]
    sized_running = [info for info in sized if info[0] in (1, 2)]
    room = sum(host.ram_size or 0 for host in computes if host.status is True) if user.is_superuser else 0
    return {
        "room": room, "assigned": round(sum(info[2] for info in sized_running) * 1024 * 100 / room) if room else None,
        "running": len(running),
        "unknown": len(instances) - len(known),
        "sized": user.is_superuser or bool(sized),
        "cpus": sum(info[3] for info in sized),
        "memory": sum(info[2] for info in sized) * 1024,
        "running_cpus": sum(info[3] for info in sized_running),
        "running_memory": sum(info[2] for info in sized_running) * 1024,
    }


def vm_roles():
    """The roles that give rights on a VM."""
    return [role for role in Role.objects.order_by("name").prefetch_related("permissions") if any(role.vm_flags().values())]


def owner_flags(request):
    """The rights a new owner gets: of a role of the Roles page, whose VM permissions are copied, or of a preset."""
    role = request.POST.get("role", "operator")
    if role.startswith("role-") and role[5:].isdigit():
        return get_object_or_404(Role, pk=role[5:]).vm_flags()
    if role in ("viewer", "power", "console", "operator"):
        return {"is_power": role in ("power", "operator"), "is_console": role in ("console", "operator"), "is_details": True}
    raise PermissionDenied


def vm_list_context(request, instances, states_url, vm_states):
    """What the VM list (instances/vm_list.html) shows of instances, read with their info, on the
    VM list and on a host's Instances page: its filters, its states' poll and its bulk bar; their DRBD
    states read afresh while the list shows them."""
    if app_settings.VM_DRBD_STATUS == "True":
        # read here, once per host and all hosts at once (a list waits DRBD_STATUS_TIMEOUT at most):
        # the VM page alone left the list showing an old state
        hosts = list({instance.compute for instance in instances})
        with ThreadPoolExecutor(max_workers=max(len(hosts), 1)) as pool:
            reports = dict(zip(hosts, pool.map(drbd_report, hosts)))
        for instance in instances:
            state = drbd_state(reports[instance.compute], instance.name)
            if state != instance.drbd:
                instance.drbd = state
                Instance.objects.filter(pk=instance.pk).update(drbd=state)
    busy = set(reservations().filter(resource__in=[claims.instance_key(vm.uuid) for vm in instances])
               .values_list("resource", flat=True))
    vm_rights_listed = {i.pk: vm_rights(request.user, i) or () for i in instances}
    now = vm_usage.current([vm for vm in instances if "details" in vm_rights_listed[vm.pk]])
    activities = inventory_activity()
    backed_up = last_backups([vm.uuid for vm in instances if "details" in vm_rights_listed[vm.pk]])
    for vm in instances:
        vm.usage_now = now.get(vm.pk)
        vm.activity = activities.get(str(vm.uuid))
        vm.last_backup = backed_up.get(vm.uuid)
    shut = powersave.closing(instances)
    for vm in instances:
        vm.power_shut = shut.get(vm.pk)
    restart_states, power_groups = [], []
    if request.user.is_superuser:
        named = PowerGroup.objects.filter(removed=False).in_bulk({vm.power_group_id for vm in instances} - {None})
        for vm in instances:
            vm.power_named = named.get(vm.power_group_id)
        power_groups = sorted(named.values(), key=lambda group: group.name.casefold())
        from computes import availability

        stands = availability.standing(instances)
        for vm in instances:
            vm.restart = stands.get(vm.pk, "")
            vm.restart_said = availability.called(vm.restart) if vm.restart else ""
        restart_states = [(state, availability.called(state)) for state in (availability.READY, availability.LOOK, availability.STAYS, availability.OFF)
                          if state in stands.values()]
    return {
        "power_groups": power_groups, "restart_states": restart_states if len(restart_states) > 1 else [],
        "instances": instances,
        "states": [label for label, _color in STATES.values()] + [UNKNOWN[0]],
        "tags": Tag.counts(instances),
        "states_url": states_url, "vm_states": vm_states,
        # a superuser's bulk tag box offers every tag, as the Settings tab's picker
        "tag_names": list(Tag.objects.order_by("name").values_list("name", flat=True)) if request.user.is_superuser else [],
        "bulk_max": BULK_MAX,
        "bulk_users": User.objects.filter(is_active=True, is_superuser=False).order_by("username") if request.user.is_superuser else [],
        "bulk_roles": vm_roles() if request.user.is_superuser else [],
        "saved_views": getattr(getattr(request.user, "userattributes", None), "vm_views", []),
        "bulk_busy": {vm.uuid for vm in instances if claims.instance_key(vm.uuid) in busy},
        # the bulk snapshot box: for one who may snapshot a listed VM
        "snapshotable": request.user.is_superuser or any("snapshot" in rights for rights in vm_rights_listed.values()),
        # the VMs this user may power (_power_instance)
        "powerable": {pk for pk, rights in vm_rights_listed.items() if "power" in rights},
    }


def _listed_computes(user, computes):
    """The hosts of the VM list: every host for a user who sees hosts, else
    only those of the user's own VMs."""
    if sees_all(user):
        return computes
    own = visible_vms(user).values("compute_id")
    return computes.filter(pk__in=own)


def states(request):
    """The VM lists' poll: utils.vm_states of the list's hosts; ?compute=id
    for one host's list (administrators)."""
    if compute := request.GET.get("compute"):
        if not request.user.is_superuser:
            raise PermissionDenied
        if not compute.isdigit():
            raise Http404
        computes = [get_object_or_404(Compute, pk=compute)]
    else:
        computes = _listed_computes(request.user, Compute.objects.all())
    computes = list(computes)
    computes = fleet_tree.scoped(request, computes)
    fleet = request.GET.get("fleet") == "1"
    inventory = request.user.is_superuser and request.GET.get("inventory") == "1"
    result = {"computes": utils.vm_states(request.user, computes, resources=fleet or inventory)}
    if inventory:
        result["activities"] = inventory_activity()
        result["agents"] = {f"{host}:{uuid}": issue for host, uuid, issue in
                            Instance.objects.filter(compute__in=computes, agent_acknowledged=False).exclude(agent_issue="").values_list(
                                "compute_id", "uuid", "agent_issue")}
        result["warnings"] = {f"{host}:{uuid}": warning for host, uuid, warning in
                              Instance.objects.filter(compute__in=computes, disk_acknowledged=False).exclude(disk_warning="").values_list(
                                  "compute_id", "uuid", "disk_warning")}
        rest = powersave.closing(Instance.objects.filter(compute__in=computes, is_template=False))
        result["rests"] = {f"{vm.compute_id}:{vm.uuid}": powersave.told(rest[vm.pk]) for vm in Instance.objects.filter(pk__in=rest)}
        result["differs"] = [f"{host}:{uuid}" for host, uuid in Instance.objects.filter(
            compute__in=computes, config_differs=True).values_list("compute_id", "uuid")]
    if request.GET.get("counts") == "1":
        guests = Instance.objects.filter(compute__in=computes, is_template=False)
        guests = visible_vms(request.user, guests)
        counts = {"online": 0, "offline": 0, "unknown": 0, "paused": 0}
        status = {1: "online", 2: "online", 3: "paused", 5: "offline", 6: "offline", 7: "paused"}
        for host_id, uuid in guests.values_list("compute_id", "uuid"):
            state = result["computes"].get(str(host_id), {}).get("vms", {}).get(uuid, [None, None])[1]
            counts[status.get(state, "unknown")] += 1
        result = counts
    elif fleet:
        from django.template.loader import render_to_string

        show = sees_all(request.user)
        rows = Instance.objects.select_related("compute").prefetch_related("userinstance_set").filter(compute__in=computes)
        rows = visible_vms(request.user, rows)
        if request.user.is_superuser and request.GET.get("site"):
            rows = rows.filter(is_template=False)
            if request.GET.get("group"):
                rows = fleet_tree.group_members(rows, request.GET["group"])
        rows = list(rows)
        utils.read_list_rows(rows, computes, totals=True)
        activities = inventory_activity()
        result["working"] = {str(vm.uuid): activities[str(vm.uuid)] for vm in rows if str(vm.uuid) in activities}
        result["usage"] = vm_usage.current([vm for vm in rows if "details" in (vm_rights(request.user, vm) or ())])
        if request.user.is_superuser and request.GET.get("site") and (
                request.GET.get("group") or request.GET.get("logical") == "1"):
            member_hosts = {vm.compute_id for vm in rows}
            computes = [host for host in computes if host.pk in member_hosts]
        # one line above the list, tiles on a group's overview
        result["fleet"] = render_to_string("instances/fleet_line.html" if request.GET.get("line") == "1" else "instances/overview.html", {
            "instances": rows, "computes": computes, "fleet": fleet_summary(request.user, rows, computes), "show_hosts": show,
            "online_count": sum(result["computes"].get(str(c.pk), {}).get("ok", False) for c in computes),
        }, request=request)
    response = JsonResponse(result)
    response["Cache-Control"] = "no-store"
    return response


def _limited_summary(vm):
    """Only stored data. Never follow a live VM property while a disk job holds it."""
    from lxml import etree

    saved = vm.saved_configs.only("at", "xml").first()
    if not saved:
        return None
    root = etree.fromstring(saved.xml)
    cpu = root.find("vcpu")
    memory = root.find("memory")
    amount = memory.text if memory is not None else None
    unit = memory.get("unit", "KiB") if memory is not None else ""
    if amount and amount.isdecimal() and unit == "KiB":
        amount, unit = binary_size(int(amount) * 1024), ""
    return {
        "at": saved.at,
        "title": root.findtext("title"),
        "cpus": cpu.get("current", cpu.text) if cpu is not None else None,
        "memory": amount,
        "unit": unit,
        "disks": [_saved_disk(disk) for disk in root.xpath("./devices/disk[not(@device) or @device='disk']")],
        "nics": [_words(nic.find("mac"), "address", nic.find("source"), "network", "bridge", "dev", nic.find("model"), "type")
                 for nic in root.findall("./devices/interface")],
    }


def _words(*parts):
    """The attributes, named after the element they are of, that it has."""
    found, element = [], None
    for part in parts:
        if not isinstance(part, str):
            element = part
        elif element is not None and element.get(part):
            found.append(element.get(part))
    return found


def _saved_disk(disk):
    source = disk.find("source")
    return {"dev": disk.find("target").get("dev") if disk.find("target") is not None else "", "kind": _words(disk.find("target"), "bus", disk.find("driver"), "type"),
            "source": " / ".join(_words(source, "pool", "volume")) or next(iter(_words(source, "file", "dev", "name")), "")}


def _busy_page(request, vm, job):
    """What the page has of a VM that a job holds: the database's alone."""
    rights = vm_rights(request.user, vm)
    if "details" not in rights:
        return {}
    last = vm.usage_samples.filter(level=VMSample.RAW).order_by("-at").first()
    # only a running VM is read, and what holds it here neither starts nor stops it
    ran = bool(last and job.kind == "backup.create" and last.at > job.created_at - timedelta(minutes=15))
    return {"show_details": True, "saved": _limited_summary(vm), "last": last if ran else None, "ran": ran,
            "console_open": ran and utils.can_open_console(request.user, vm),
            "locked": {"power": "power" in rights, "settings": bool(rights & {"change", "console_settings", "delete"})},
            "backups": vm_tab(vm, request.user) if "backup" in rights and not vm.is_template else None}


@panel_page
def instance(request, pk):
    if request.GET.get("fragment") == "snapshots":
        vm = get_instance(request.user, pk, perm_type="snapshot")
        if vm.is_template:
            raise PermissionDenied
        if current_job(vm):
            return HttpResponse(status=409)
        with vm.proxy.cached_reads():
            profile = VMProfile.objects.filter(instance=vm).only("keep").first() if request.user.is_superuser else None
            note_review(vm.snapshots, profile.keep if profile else 0)
            response = render(request, "instances/snapshots_tab.html", {"instance": vm, "keep": profile.keep if profile else 0})
        response["Cache-Control"] = "private, no-store"
        return response
    if request.GET.get("fragment") == "backup-check":
        instance = get_instance(request.user, pk, perm_type="backup")
        if instance.is_template:
            raise PermissionDenied
        job = current_job(instance)
        response = JsonResponse({"problem": activity(job.kind)["label"] if job else backup_problem(instance)})
        response["Cache-Control"] = "private, no-store"
        return response
    instance: Instance = get_instance(request.user, pk)
    compute: Compute = instance.compute
    # Even read-only libvirt calls can wait behind a running domain job.
    job = current_job(instance)
    polling = request.GET.get("fragment") == "job-status"
    if job or polling:
        from operations.api.serializers import OperationSerializer
        from operations.jobs import KINDS

        context = {}
        if job:
            context["activity"] = activity(job.kind)
            context["limited"] = job.kind == "backup.create" or job.kind.startswith("snapshot.")
            if job.kind in ("instance.restart", "instance.shutdown"):
                from instances.jobs import RestartVM

                context.update(instance=instance, can_open_console=utils.can_open_console(request.user, instance),
                               restarting=job.kind == "instance.restart", wait_minutes=RestartVM.wait // 60)
            context["percent"] = percent_done(job.progress_done, job.progress_total)
            if request.user.is_superuser or job.user_id == request.user.pk:
                kind = KINDS.get(job.kind)
                context.update(op=job, phase=OperationSerializer().get_phase(job),
                               progress_bytes=kind and kind.progress_bytes)
        if polling:
            response = render(request, "vm_job_progress.html", context) if job else HttpResponse(status=204)
        else:
            if context.get("restarting") and compute.status is True:
                try:
                    with instance.proxy.cached_reads():
                        response = _instance_page(request, pk, instance, compute, context)
                    response["Cache-Control"] = "private, no-store"
                    return response
                except libvirtError:
                    # The domain may be between shutdown and startup.
                    pass
            context.update(fleet_tree.detail(request, compute, instance), instance=instance)
            if not context.get("restarting"):
                context.update(_busy_page(request, instance, job))
            response = render(request, "vm_busy.html", context)
        response["Cache-Control"] = "private, no-store"
        return response
    # the page reads the VM from libvirt throughout; without the host it would
    # be the error page, with a connection error that names the host
    if compute.status is not True:
        if isinstance(compute.connection, util.HostBusy):
            msg = _(HOST_BUSY)
        elif sees_all(request.user):
            msg = _("The host %(host)s of '%(name)s' cannot be reached: %(error)s") % {
                "host": compute.name,
                "name": instance.name,
                "error": compute.connection_error,
            }
        else:
            msg = _("The host of '%(name)s' cannot be reached right now.") % {"name": instance.name}
        messages.error(request, msg + _(" Jobs on it can be followed under Jobs in the menu."))
        return redirect(reverse("instances:index"))
    try:
        instance.proxy
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise
        # removed outside the panel: the list's sync forgets its record
        messages.error(request, _("'%(name)s' is no longer on its host.") % {"name": instance.name})
        return redirect(reverse("instances:index"))
    # The page only reads the VM, and its getters read the same XML some 30
    # times: libvirt is asked once per kind of XML.
    with instance.proxy.cached_reads():
        return _instance_page(request, pk, instance, compute)


def _instance_page(request, pk, instance, compute, restart_context=None):
    from ..fixes import pending_findings

    computes = Compute.objects.all().order_by("name")
    computes_count = computes.count()
    # the add-owner choices: users who are not owners yet; a superuser can use every VM
    users = User.objects.filter(is_superuser=False).exclude(userinstance__instance=instance).order_by("username")
    publickeys = UserSSHKey.objects.filter(user_id=request.user.id).order_by("keyname")
    # The console form renders the VNC password, so only users who may manage
    # console settings get the form (and the password) at all.
    can_manage_console = utils.can_manage_console(request.user, instance)
    console_form = None
    if can_manage_console:
        console_form = ConsoleForm(instance=instance, is_superuser=request.user.is_superuser)
    # The page offers only what the backend allows this user (get_instance,
    # utils.can_open_console); the global view_instances permission is read-only.
    rights = vm_rights(request.user, instance)
    can_open_console = utils.can_open_console(request.user, instance)
    can_power = "power" in rights
    power_actions = allowed_actions(request.user, instance, instance.status)
    # a remote viewer on the user's computer reaches a VNC or SPICE console that listens beyond the host's loopback
    vdi_reachable = instance.console_type in ("vnc", "spice") and not util.is_loopback(instance.console_listener_address)
    # root's password and keys change in a shut-off VM's disk (guest_access, on the host), or through a running VM's agent
    guest_access_ready = instance.status == 5 or (instance.status == 1 and instance.guest_agent_ready)
    # its screen beside the summary: what the console shows, so for those who may open it
    show_screen = can_open_console and not instance.is_template and instance.status in (1, 3) \
        and instance.console_type in ("vnc", "spice")
    # clicked, it opens the console where the console page can: a VNC one
    screen_opens_console = show_screen and instance.console_type == "vnc"
    can_delete, can_change = "delete" in rights, "change" in rights
    can_clone, can_snapshot = "clone" in rights, "snapshot" in rights
    show_settings = (
        request.user.is_superuser or can_manage_console or can_change or can_delete
        or ("details" in rights and instance.guest_agent_ready)
    )

    clone_free_names = utils.get_clone_free_names if can_clone else []

    default_bus = app_settings.INSTANCE_VOLUME_DEFAULT_BUS
    default_cache = app_settings.INSTANCE_VOLUME_DEFAULT_CACHE
    default_format = app_settings.INSTANCE_VOLUME_DEFAULT_FORMAT

    userinstances = instance.userinstance_set.order_by("user__username")
    # Host resources
    vcpu_host = len(instance.proxy.get_max_cpus())
    memory_host = instance.proxy.get_max_memory()
    bus_host = instance.proxy.get_disk_bus_types(instance.arch, instance.machine)
    cdrom_buses = cdrom_bus_choices(instance)
    tpm_support = bool(instance.proxy.get_tpm_model(instance.arch, instance.machine))
    # Django resolves these callables only in sections visible to the current user.
    @functools.cache
    def networks_host():
        return sorted(instance.proxy.get_networks())

    @functools.cache
    def interfaces_host():
        return sorted(instance.proxy.get_ifaces())

    @functools.cache
    def storages_host():
        return sorted(instance.proxy.get_storages(True))

    @functools.cache
    def pool_facts():
        return instance.proxy.pool_facts()

    @functools.cache
    def nwfilters_host():
        return instance.proxy.get_nwfilters()

    @functools.cache
    def net_models_host():
        return instance.proxy.get_network_models(instance.arch)

    if app_settings.VM_DRBD_STATUS == "True" and instance.drbd != (current_drbd := drbd_status(request, pk)):
        instance.drbd = current_drbd
        # the state alone: a whole-row save would undo a migration or delete finished meanwhile
        Instance.objects.filter(pk=instance.pk).update(drbd=instance.drbd)

    usb_hostdevs, pci_hostdevs, other_hostdevs = instance.proxy.get_hostdevs()
    if usb_hostdevs or pci_hostdevs:
        names = device_names(instance.proxy)
        for row in usb_hostdevs:
            row["name"] = names.get((row["vendor"], row["product"]), "")
        for row in pci_hostdevs:
            row["name"] = names.get(row["address"], "")
    # owners see the devices their VM has; only superusers change them
    show_hostdevs = not instance.is_template and (
        request.user.is_superuser or "details" in rights and bool(usb_hostdevs or pci_hostdevs or other_hostdevs))
    show_settings = show_settings or show_hostdevs

    if not instance.is_template:
        instance.note_drift()
        if request.user.is_superuser:
            with suppress(libvirtError):
                instance.note_warnings(instance.proxy._XMLDesc(0))
                instance.note_findings(instance.inst_xml)

    from ..own_vm import vm_pools
    from .migration import migration_refusal
    migrate_refusal = None
    if request.user.is_superuser and show_settings and not instance.is_template:
        migrate_refusal = migration_refusal(instance, computes_count, (usb_hostdevs, pci_hostdevs, other_hostdevs),
                                            snapshot_count=instance.snapshot_count)

    # superusers back VMs up; not a template, which is cloned
    # superusers, and those with the backup right
    may_back_up = not compute.read_only and "backup" in rights
    backups = vm_tab(instance, request.user) if may_back_up and not instance.is_template else None

    agent_issue = instance.agent_issue if (request.user.is_superuser and instance.status == 1 and not instance.is_template
                                           and not instance.agent_acknowledged) else ""
    recommendations = []
    if request.user.is_superuser and not instance.is_template and not compute.read_only and not restart_context and instance.persistent:
        recommendations = [{"key": finding.key, "title": finding.title, "sign": sign, "text": finding.text, "resources": finding.rule.page == "resources"}
                           for finding, sign in pending_findings(instance)]
    agent_fix = next((r for r in recommendations if r["key"] == "guest-agent"), None)
    snapshot_fixes = [r for r in recommendations if r["key"].startswith("snapshot-")]
    show_snapshot_warning = bool(can_snapshot and instance.snapshot_warning and
                                 (not snapshot_fixes or instance.snapshot_fixed_next_start)
                                 and not (request.user.is_superuser and instance.disk_acknowledged))
    # warnings first
    recommendations.sort(key=lambda row: not row["key"].startswith("snapshot-"))
    if agent_issue == "missing" and agent_fix:
        recommendations.remove(agent_fix)
    profile, cloud_text, templates = None, None, []
    if request.user.is_superuser:
        profile = VMProfile.objects.filter(instance=instance).first() or VMProfile(instance=instance)
        templates = list(CloudTemplate.objects.all())
        cloud_text = request.session.pop(f"cloud-init-{instance.pk}", profile.cloud)  # one that was refused is not lost
    answer = focus.answers([compute]).get(instance.pk) if request.user.is_superuser else None
    follows = bool(answer) and answer.on
    # the redundancy group it is in, or was added to
    home = focus.named(instance.redundancy_group)[1] if answer and answer.outside else group_of(Cluster.of(compute), compute.pk) if follows else None
    restart_state = restart_copy.state(instance) if request.user.is_superuser and not instance.is_template and follows else []
    power_groups = [row for row in powersave.groups_of(Cluster.of(compute)) if scope_of(row) == "instances" or row.pk == instance.power_group_id] if (
        request.user.is_superuser and not instance.is_template) else []
    return render(request, "instance.html", {
        "home_name": home["name"] if home else "", "home_hosts": {pk for side in home["sides"] for pk in side["hosts"]} if home else set(),
        "power_astray": instance.power_group_id is not None and request.user.is_superuser and instance.power_group_id not in {row.pk for row in power_groups},
        "power_by": told(instance.power_group) if power_groups and instance.power_group and scope_of(instance.power_group) != "instances" else "",
        "power_groups": power_groups, "power_shut": powersave.closing([instance]).get(instance.pk),
        "power_url": powersave.address(power_groups[0].cluster) if power_groups else "", "profile": profile, "cloud_text": cloud_text,
        "cloud_templates": templates, "cloud_texts": {row.pk: cloudinit.fill(row.data, instance.name, instance.name) for row in templates},
        "show_snapshot_warning": show_snapshot_warning,
        "agent_issue": agent_issue,
        "agent_fix": agent_fix,
        "recommendations": recommendations,
        **(restart_context or {}),
        **fleet_tree.detail(request, compute, instance),
        "instance": instance,
        "backups": backups,
        "last_backup": last_backups([instance.uuid]).get(instance.uuid),
        "compute": compute,
        "computes": computes,
        "users": users,
        "vm_roles": vm_roles()
        if request.user.is_superuser else (),
        "edits_templates": "edit_templates" in rights,
        "groups_with": groups_with(instance) if request.user.is_superuser else (),
        "tags_form": TagsForm(initial={"tags": [t.name for t in instance.tags.all()]}) if request.user.is_superuser else None,
        "publickeys": publickeys,
        "userinstances": userinstances,
        "can_see_details": "details" in rights,
        # the notifications under the overview's meters (instances/notifications.html)
        "beside": focus.beside(compute) if request.user.is_superuser else [], "crashes": Cluster.CRASHES, "group": group_of(Cluster.of(compute), compute.pk) if request.user.is_superuser else None,
        "restart_answer": answer, "restart_state": restart_state, "restart_gaps": [text for good, text in restart_state if good is False],
        "service_checks": instance.service_checks.all(),
        "notice_count": len(recommendations) + bool(agent_issue) + show_snapshot_warning
        + bool("details" in rights and not instance.is_template and instance.config_drift),
        "can_access": can_open_console or (can_change and "True" in (
            app_settings.SHOW_ACCESS_ROOT_PASSWORD, app_settings.SHOW_ACCESS_SSH_KEYS)),
        "can_manage_console": can_manage_console,
        "console_form": console_form,
        "can_open_console": can_open_console,
        "show_screen": show_screen,
        "screen_opens_console": screen_opens_console,
        "can_power": can_power,
        "can_delete": can_delete,
        "can_change": can_change,
        "can_clone": can_clone,
        "can_snapshot": can_snapshot,
        "restart_due": PowerSchedule.objects.filter(instance=instance, action="restart", daily=False).order_by("due").first(),
        "power_actions": power_actions,
        "vdi_reachable": vdi_reachable,
        "guest_access_ready": guest_access_ready,
        "show_settings": show_settings,
        "can_own_hardware": "hardware" in rights and not request.user.is_superuser and not compute.read_only,
        "own_pools": lambda: vm_pools(compute, instance.proxy),
        "can_fix": bool(recommendations or agent_fix),
        # saving the running settings needs no recommendation
        "can_keep": request.user.is_superuser and not instance.is_template and not compute.read_only,
        "show_hostdevs": show_hostdevs,
        "clone_free_names": clone_free_names,
        "default_bus": default_bus,
        "default_cache": default_cache,
        "default_format": default_format,
        "vcpu_host": vcpu_host,
        "memory_host": memory_host,
        "bus_host": bus_host,
        "cdrom_buses": cdrom_buses,
        "tpm_support": tpm_support,
        "networks_host": networks_host,
        "interfaces_host": interfaces_host,
        "nwfilters_host": nwfilters_host,
        "storages_host": storages_host,
        "pool_facts": pool_facts,
        "net_models_host": net_models_host,
        "usb_hostdevs": usb_hostdevs,
        "pci_hostdevs": pci_hostdevs,
        "other_hostdevs": other_hostdevs,
        "migrate_refusal": migrate_refusal,
        "job_resource": claims.instance_key(instance.uuid),
    })


def status(request, pk):
    instance = get_instance(request.user, pk)
    if blocks_reads(instance):
        return JsonResponse({"busy": True}, status=409)
    state, reason = instance.proxy.get_state()
    return JsonResponse({"status": state, "reason": reason})


def screen(request, pk):
    """The VM's screen as a PNG, for the users who may open its console (utils.can_open_console):
    404 while it has none to show (not running or paused, no graphics, or a host whose libvirt
    gives no PNG)."""
    instance = get_instance(request.user, pk)
    if not utils.can_open_console(request.user, instance):
        raise PermissionDenied
    if blocks_reads(instance):
        return HttpResponse(status=409)
    if instance.status not in (1, 3) or instance.console_type not in ("vnc", "spice"):
        raise Http404
    try:
        mime, data = instance.proxy.screenshot()
    except libvirtError:
        raise Http404 from None
    if mime != "image/png":
        raise Http404
    response = HttpResponse(data, content_type="image/png")
    response["Cache-Control"] = "no-store"
    return response


def nic_addresses(request, pk):
    """The VM's addresses by MAC, which its page shows once it has loaded
    (vm_addresses.js): the guest agent may take its whole timeout. A host
    that cannot be read gives none."""
    instance = get_instance(request.user, pk, perm_type="details")
    if blocks_reads(instance):
        return JsonResponse({})
    try:
        found = instance.proxy.get_addresses()
    except libvirtError:
        found = {}
    return JsonResponse({mac: {"ipv4": ipv4 or [], "ipv6": ipv6 or []} for mac, (ipv4, ipv6) in found.items()})


def _valid_ssh_target(compute):
    """The login and hostname reach ssh as a command-line argument; a compute
    whose values would inject an ssh option (an existing or bypassed row that
    the field validators did not cover) is skipped rather than run."""
    try:
        validate_login(compute.login)
        validate_hostname(compute.hostname)
    except ValidationError:
        return False
    return True


def drbd_report(compute):
    """The compute's drbdadm status, "" for a compute it is not asked of
    (only SSH ones are), None when it does not tell."""
    if compute.type != 2 or not _valid_ssh_target(compute):
        return ""
    try:
        status = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=yes", "--", f"{compute.login}@{compute.hostname}", "sudo", "/usr/sbin/drbdadm", "status"],
                                stdout=subprocess.PIPE, text=True, timeout=DRBD_STATUS_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return status.stdout or "" if status.returncode == 0 else None


def drbd_state(report, name):
    """The DRBD state of VM name in its compute's report (drbd_report):
    role/disk, "None DRBD" without resources, "Unknown" without a report."""
    if report is None:
        return _("Unknown")  # not "None DRBD": the compute did not tell
    # the VM's resources are its name or its name_SUFFIX, at the start of a line
    resources = re.findall("^" + re.escape(name) + "(?:_[A-Z]+)? role:(.+?)\n  disk:(.+?)\n", report,
                           re.IGNORECASE | re.MULTILINE)
    if not resources:
        return "None DRBD"
    roles = {role for role, _disk in resources}
    disk = "OK" if all(disk == "UpToDate" for _role, disk in resources) else "NOK"
    if {"Primary", "Secondary"} <= roles:  # a VM's resources on both sides
        role = "NOK"
    else:
        role = "Primary" if "Primary" in roles else "Secondary"
    return f"{role}/{disk}"


def drbd_status(request, pk):
    instance = get_instance(request.user, pk)
    return drbd_state(drbd_report(instance.compute), instance.name)


def needs_details(func):
    """For users who may see the VM's details and statistics."""
    @functools.wraps(func)
    def wrapper(request, pk):
        get_instance(request.user, pk, perm_type="details")
        return func(request, pk)

    return wrapper


def _stats_sample(instance, token):
    """The usage sample in a token of this VM's stats on its current compute,
    or None when there is none, it is altered or too old."""
    if not token:
        return None
    try:
        data = STATS_SAMPLE_SIGNER.unsign_object(token, max_age=USAGE_MAX_WINDOW)
    except signing.BadSignature:
        return None
    if data.get("vm") != [instance.id, instance.compute_id, instance.uuid]:
        return None
    return data["sample"]


@needs_details
def stats(request, pk):
    instance = get_instance(request.user, pk)
    if blocks_reads(instance):
        return JsonResponse({"busy": True}, status=409)
    usage = instance.proxy.usage(_stats_sample(instance, request.GET.get("sample")))
    mem_usage = instance.proxy.mem_usage()

    def mega(value):
        return None if value is None else value / 10**6

    result = {
        "cpudata": None if usage["cpu"] is None else round(usage["cpu"], 1),
        "memdata": mem_usage,
        # MB/s and Mbit/s
        "blkdata": [{"dev": disk["dev"], "data": [mega(disk["rd"]), mega(disk["wr"])]} for disk in usage["disks"]],
        "netdata": [{"mac": nic["mac"], "data": [mega(nic["rx"]), mega(nic["tx"])]} for nic in usage["nics"]],
        "timeline": timezone.localtime().strftime("%H:%M:%S"),  # the panel's time, as the host charts
    }
    if "sample" in usage:
        result["window"] = None if usage["window"] is None else round(usage["window"], 1)
        result["sample"] = STATS_SAMPLE_SIGNER.sign_object(
            {"vm": [instance.id, instance.compute_id, instance.uuid], "sample": usage["sample"]}, compress=True
        )
    return JsonResponse(result)


@needs_details
def osinfo(request, pk):
    instance = get_instance(request.user, pk)
    if blocks_reads(instance):
        return JsonResponse({"busy": True}, status=409)
    if request.GET.get("icon") == "1":
        from instances.os_icons import guest_icon
        summary = guest_icon(instance)
        try:
            if instance.guest_agent_ready:
                summary["agent_version"] = instance.proxy.guest_agent_version()
        except libvirtError:
            pass  # Some guests disable guest-info independently of guest-get-osinfo.
        return JsonResponse(summary)
    try:
        info = instance.proxy.osinfo()
        for fs in info.get("filesystems", []):  # sizes in the page's words
            fs.update(used_text=binary_size(fs["used"]), total_text=binary_size(fs["total"]),
                      percent=min(100, fs["used"] * 100 // fs["total"]))  # used may pass a BSD guest's total
        return JsonResponse(info)
    except libvirtError as err:
        return JsonResponse({"error": error_text(request, err)}, status=400)


@superuser_only
def guess_mac_address(request, vname):
    data = {"vname": vname}
    mac = utils.get_dhcp_mac_address(vname)
    if request.GET.get("reserved") == "1":
        return JsonResponse({"mac": mac or None})
    if not mac:
        mac = utils.get_random_mac_address()
    data["mac"] = mac
    return JsonResponse(data)


@superuser_only
def random_mac_address(request):
    data = dict()
    data["mac"] = utils.get_random_mac_address()
    return JsonResponse(data)


@superuser_only
def guess_clone_name(request):
    dhcp_file = utils.dhcpd_conf()
    prefix = app_settings.CLONE_INSTANCE_DEFAULT_PREFIX
    if os.path.isfile(dhcp_file):
        instance_names = [
            i.name for i in Instance.objects.filter(name__startswith=prefix)
        ]
        with open(dhcp_file, "r") as f:
            for line in f:
                line = line.strip()
                if f"host {prefix}" in line:
                    fqdn = line.split(" ")[1]
                    hostname = fqdn.split(".")[0]
                    if hostname.startswith(prefix) and hostname not in instance_names:
                        return JsonResponse({"name": hostname})
    return JsonResponse({})


def sshkeys(request, pk):
    """The public SSH keys of the VM's owners, owner by owner, for a script that puts them in the
    guest: for one who may change the VM, as its Console tab's SSH keys are."""
    instance = get_instance(request.user, pk)
    if "change" not in vm_rights(request.user, instance):
        raise PermissionDenied
    instance_keys = list(UserSSHKey.objects.filter(user__userinstance__instance=instance)
                         .order_by("user__userinstance__id", "id").values_list("keypublic", flat=True))
    if request.GET.get("plain", ""):
        response = "\n".join(instance_keys)
        response += "\n"
        return HttpResponse(response, content_type="text/plain; charset=utf-8")
    return JsonResponse(instance_keys, safe=False)


def get_safe_redirect(request, default=None):
    return redirect(same_origin_referer(request, default or reverse("instances:index")))


def _is_int(value):
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _back(request, pk, tab):
    """Back to the page the form was on, at the given tab; the VM page if
    the Referer is missing or from another site."""
    return redirect(same_origin_referer(request, reverse("instances:instance", args=[pk])) + "#" + tab)


def _disk_changed(request, disks):
    """Whether the disk a form was loaded with, its device and path, is no
    longer one of disks: another tab or user replaced it since. The user is
    told to reload."""
    dev = request.POST.get("dev", "")
    # a network disk may have no path: the form posts an empty one
    if any(disk["dev"] == dev and (disk["path"] or "") == request.POST.get("path") for disk in disks):
        return False
    messages.error(request, _("Disk %(dev)s has changed since the page was loaded; reload the page") % {"dev": dev})
    return True


def get_instance(user, pk, perm_type="view"):
    """
    Check that instance is available for user, if not raise 404 or PermissionDenied.
    perm_type:
      - 'view': whoever sees the VM (accounts.rights.vm_rights)
      - a right on it (VM_RIGHTS): superusers and users who have it, not on a read-only host
      - 'mutate': power, change or media rights, only for acquiring a VM lock
    """
    if perm_type not in ("view", "mutate", *VM_RIGHTS):
        raise PermissionDenied

    instance = get_object_or_404(Instance.objects.select_related("compute"), pk=pk)
    rights = vm_rights(user, instance)
    if rights is None:
        raise Http404()
    if perm_type == "view" or (perm_type == "details" and "details" in rights):
        return instance
    if instance.compute.read_only or not rights & ({"power", "change", "media"} if perm_type == "mutate" else {perm_type}):
        raise PermissionDenied
    return instance


def _power_instance(user, pk):
    """The VM to power on, off or cycle: a VM an administrator paused stays
    paused until an administrator resumes it."""
    instance = get_instance(user, pk, perm_type="power")
    if not user.is_superuser and instance.proxy.get_status() == VIR_DOMAIN_PAUSED:
        raise PermissionDenied
    return instance


# the most VMs the VM list's bulk form takes at once (a form of more fields Django refuses: 1000)
BULK_MAX = 500


def _visible_vms(request, vms):
    """Those of the VMs (ids) the user may see: superusers and view_instances users every one."""
    return visible_vms(request.user, Instance.objects.filter(pk__in=vms))


def _visible_name(request, pk):
    """The VM's name if the user may see it, else words that do not name it."""
    return _visible_vms(request, [pk]).values_list("name", flat=True).first() or _("a chosen VM")


def from_script(request):
    """A form a page's script sends and answers itself: the create page's
    flavor forms (it swaps in the reply), the XML editor's dialog (JSON)."""
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _busy(request, pk, busy):
    if hasattr(request, "accepted_renderer") or from_script(request):
        blocker = busy.blocker
        return JsonResponse({"detail": busy_message(busy, request.user),
                             "operation": summary(blocker, request.user) if blocker else None}, status=409)
    messages.error(request, busy_message(busy, request.user))
    return get_safe_redirect(request, default=reverse("instances:instance", args=[pk]))


def _moved(request, pk):
    if hasattr(request, "accepted_renderer") or from_script(request):
        return JsonResponse({"detail": _("The VM was moved meanwhile; try again.")}, status=409)
    messages.error(request, _("The VM was moved meanwhile; try again."))
    return get_safe_redirect(request, default=reverse("instances:instance", args=[pk]))


def _moved_meanwhile(pk, inst):
    """A migration may have moved the VM before the request took its
    compute's claim: the claim held is then the old compute's. The retry locks
    the new one (or finds the record merged away)."""
    return not Instance.objects.filter(pk=pk, compute_id=inst.compute_id).exists()


def serialize_instance_mutation(func):
    """Serialize one VM, without blocking sibling VMs. Only a user who may
    change settings or power the VM takes its claim: a
    refused request must not hold up others."""
    @functools.wraps(func)
    def wrapper(request, pk, *args, **kwargs):
        inst = get_instance(request.user, pk, perm_type="mutate")
        try:
            with libvirt_instance_lock(inst):
                if _moved_meanwhile(pk, inst):
                    return _moved(request, pk)
                return func(request, pk, *args, **kwargs)
        except claims.Busy as busy:
            return _busy(request, pk, busy)

    return wrapper


def quota_refused(quota, text, **values):
    """The message for a change the quota refuses: text names the change
    after %(quota)s, the quota it would exceed."""
    if quota == utils.QUOTA_UNVERIFIED:
        return _(utils.QUOTA_UNVERIFIED_TEXT)
    return util.render(text, {"quota": utils.quota_message(quota), **values}, _)


def serialize_user_quota(func):
    """Outermost lock for quota-checked changes: concurrent requests of one
    user (also on different computes) must not pass the check together."""
    @functools.wraps(func)
    def wrapper(request, pk, *args, **kwargs):
        if request.user.is_superuser:  # quotas do not apply
            return func(request, pk, *args, **kwargs)
        try:
            with user_quota_lock(request.user):
                return func(request, pk, *args, **kwargs)
        except claims.Busy as busy:
            return _busy(request, pk, busy)

    return wrapper


def serialize_compute_mutation(func):
    """Hold the whole compute: disk deletions must not race another VM attaching that disk.
    Only a user who may delete the VM (destroy's right; the other views are
    superuser-only) takes the claim: a refused request must not hold up others."""
    @functools.wraps(func)
    def wrapper(request, pk, *args, **kwargs):
        inst = get_instance(request.user, pk, perm_type="delete")
        if request.method in ("GET", "HEAD"):  # e.g. the destroy confirmation page
            return func(request, pk, *args, **kwargs)
        try:
            with libvirt_compute_lock(inst.compute):
                if _moved_meanwhile(pk, inst):
                    return _moved(request, pk)
                return func(request, pk, *args, **kwargs)
        except claims.Busy as busy:
            return _busy(request, pk, busy)

    return wrapper


DISK_FORMAT_RE = re.compile(r"^[a-z0-9]+$")
DISK_SERIAL_RE = re.compile(r"^[A-Za-z0-9_.+-]*$")
VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")


def invalid_disk_options(
    instance,
    bus=None,
    cache=None,
    io=None,
    discard=None,
    zeroes=None,
    format=None,
    serial=None,
):
    """
    Return the names of the given disk options whose values are not allowed.
    These values end up in libvirt disk XML, so they must come from the
    hypervisor's own lists (or match a strict pattern). None means "not given".
    """
    proxy = instance.proxy
    checks = {
        "bus": (
            bus,
            lambda v: v in proxy.get_disk_bus_types(instance.arch, instance.machine),
        ),
        "cache": (cache, lambda v: v in proxy.get_cache_modes()),
        "io": (io, lambda v: v in proxy.get_io_modes()),
        "discard": (discard, lambda v: v in proxy.get_discard_modes()),
        "detect_zeroes": (zeroes, lambda v: v in proxy.get_detect_zeroes_modes()),
        "format": (format, lambda v: bool(DISK_FORMAT_RE.fullmatch(v))),
        "serial": (serial, lambda v: bool(DISK_SERIAL_RE.fullmatch(v))),
    }
    return [
        name
        for name, (value, is_valid) in checks.items()
        if value is not None and not is_valid(value)
    ]


# libvirt's words when a running q35 VM has no free root port for a PCIe device
PCI_SLOTS_FULL = "No more available PCI slots"
# a disk on the scsi bus needs no slot of its own when the VM already has a SCSI controller
DISK_NO_PCI_SLOT = gettext_lazy("The running VM has no free PCI slot for another disk on this bus: choose the scsi bus "
                     "if the VM has a SCSI controller, or shut the VM down and start it again: it then has "
                     "free ones. A new volume stays in its pool, "
                     "to attach as an existing volume.")
SCSI_NO_PCI_SLOT = gettext_lazy("The running VM has no free PCI slot for the SCSI controller the disk needs: shut the VM "
                     "down and start it again: it then has free ones. A new volume stays in its pool, to attach as an existing volume.")


def no_pci_slot(request, err, advice):
    """True, with advice shown, when libvirt refused a running VM's new device
    for want of a PCI slot: q35 gives each PCIe device a root port of its own
    and a running VM gets no new one."""
    if PCI_SLOTS_FULL not in str(err):
        return False
    messages.error(request, advice)
    return True


def reject_disk_options(request, pk, invalid):
    messages.error(
        request,
        _("Invalid disk options: %(options)s") % {"options": ", ".join(invalid)},
    )
    return _back(request, pk, "disks")


def destroy(request, pk):
    if request.method in ["POST", "DELETE"]:
        get_instance(request.user, pk, perm_type="delete")
        options = DestroyOptionsSerializer(data=request.POST)
        if not options.is_valid():
            messages.error(request, _("Invalid options: %(options)s") % {"options": ", ".join(options.errors)})
            return redirect(reverse("instances:destroy", args=[pk]))
        if "disk_review" in request.POST:
            selected = sorted(set(request.POST.getlist("selected_disk")))
            options.validated_data.update(delete_disk=bool(selected), selected_disk=selected,
                                          disk_review=sorted(set(request.POST.getlist("disk_review")) - {""}))
        if request.POST.get("keep") == "yes" and wastebasket.days():
            options.validated_data["keep_days"] = wastebasket.days()
        try:
            op = jobs.submit("instance.delete", request.user, {"instance": pk, **options.validated_data},
                             request.POST.get("submission_key", ""))
        except claims.Busy as busy:
            return _busy(request, pk, busy)
        except (jobs.SubmissionConflict, libvirtError) as err:
            messages.error(request, error_text(request, err))
            return redirect(reverse("instances:destroy", args=[pk]))
        jobs.remember_job(request, op)
        return redirect(reverse("instances:instance", args=[pk]))

    instance = get_instance(request.user, pk, perm_type="delete")
    return render(
        request,
        "instances/destroy_instance_form.html",
        {
            "show_host": sees_all(request.user),
            "instance": instance,
            "disk_choices": {} if instance.protected else utils.deletion_disks(instance.disks + instance.config_disks),
            # get_instance(perm_type="delete") above already refused the rest
            "can_delete": True, "keep_days": wastebasket.days(),
        },
    )


# root password and SSH key: the host changes a shut-off VM's disk, the QEMU
# guest agent a running VM
AGENT_OR_SHUT_OFF = gettext_lazy("Shut the VM down, or start its QEMU guest agent, and try again")


def access_error(request, err):
    """The error of a root password or SSH key change. A command that timed
    out was sent to the agent, which still runs it when it answers again."""
    text = error_text(request, err)
    if isinstance(err, libvirtError) and err.get_error_code() == VIR_ERR_AGENT_COMMAND_TIMEOUT:
        text += " " + _("The change may still be made when the agent answers again.")
    return text


@sensitive_post_parameters()
@require_POST
@serialize_instance_mutation
def set_root_pass(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    if app_settings.SHOW_ACCESS_ROOT_PASSWORD != "True":  # turned off in Settings, the form too
        raise PermissionDenied
    back = get_safe_redirect(request, default=reverse("instances:instance", args=[instance.id]) + "#access")

    passwd = request.POST.get("passwd", "")
    if not passwd:
        messages.error(request, _("Enter a password"))
        return back
    try:
        passwd_hash = sha512_crypt.hash(passwd)
    except PasswordValueError:
        messages.error(request, _("Enter a password of at most 4096 characters, without NUL characters"))
        return back
    # the host opens the domain by name: send the host's current one.
    data = {"action": "password", "passwd": passwd_hash, "vname": instance.proxy.instance.name()}

    status = instance.proxy.get_status()
    if status == 5 or (status == 1 and instance.guest_agent_ready):
        try:
            with audit_vm(request, instance, "reset root password"):
                if status == 5:
                    change_guest(instance.compute, data)
                else:
                    instance.proxy.set_user_password("root", passwd_hash)
        except (util.OperationError, libvirtError) as err:
            messages.error(request, access_error(request, err))
        else:
            messages.success(request, _("Reset root password"))
    else:
        messages.error(request, AGENT_OR_SHUT_OFF)
    return back


@require_POST
@serialize_instance_mutation
def add_public_key(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    if app_settings.SHOW_ACCESS_SSH_KEYS != "True":  # turned off in Settings, the form too
        raise PermissionDenied

    if request.method == "POST":
        sshkeyid = request.POST.get("sshkeyid", "")
        if not _is_int(sshkeyid):
            messages.error(request, _("Select an SSH public key"))
            return get_safe_redirect(
                request, default=reverse("instances:instance", args=[instance.id]) + "#access"
            )
        publickey = get_object_or_404(UserSSHKey, id=sshkeyid, user=request.user)
        data = {
            "action": "publickey",
            "key": publickey.keypublic,
            "vname": instance.proxy.instance.name(),
        }

        status = instance.proxy.get_status()
        if status == 5 or (status == 1 and instance.guest_agent_ready):
            try:
                with audit_vm(request, instance, f"install SSH key {publickey.keyname}"):
                    if status == 5:
                        change_guest(instance.compute, data)
                    else:
                        instance.proxy.add_authorized_key("root", publickey.keypublic)
            except (util.OperationError, libvirtError) as err:
                messages.error(request, access_error(request, err))
            else:
                messages.success(request, _("Installed new SSH public key %(keyname)s") % {
                    "keyname": publickey.keyname
                })
        else:
            messages.error(request, AGENT_OR_SHUT_OFF)
    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id]) + "#access"
    )


@require_POST
@superuser_only
def add_owner(request, pk):
    instance = get_instance(request.user, pk)
    user_id = request.POST.get("user_id", "")
    if not user_id.isdigit():
        raise Http404
    user = get_object_or_404(User, pk=user_id)

    flags = owner_flags(request)
    with audit_vm(request, instance, f"add owner {user.username}") as entry, transaction.atomic():
        lock_ownership()  # not while the VM's owners move to another record of it (computes.utils)
        entry.skip = not UserInstance.objects.get_or_create(instance=instance, user=user, defaults=flags)[1]
    if entry.skip:
        messages.warning(request, _("%(user)s is already an owner") % {"user": user})
    return _back(request, pk, "users")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_tags(request, pk):
    """The VM's tags, those not there yet made; the VM held, so a move does not lose them."""
    instance = get_instance(request.user, pk)
    form = TagsForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(form.errors["tags"]))
        return _back(request, pk, "options")
    names = form.cleaned_data["tags"]
    with audit_vm(request, instance, f"tags {', '.join(sorted(names)) or 'none'}") as entry, transaction.atomic():
        lock_ownership()  # not while the VM's tags are kept or given back (computes.utils.forget)
        moved = _moved_meanwhile(pk, instance)  # its host's list may have dropped it meanwhile
        entry.skip = moved or not form.has_changed() or set(names) == set(instance.tags.values_list("name", flat=True))
        if not entry.skip:
            instance.tags.set(Tag.named(names))
    return _moved(request, pk) if moved else _back(request, pk, "options")


# Buses for the empty CD-ROM of a new VM: fdc and virtio have no ejectable
# media, and libvirt refuses an empty usb disk.
CDROM_BUSES = ("ide", "sata", "scsi")


@require_POST
@serialize_instance_mutation
def change_options(request, pk):
    """The title and description of the persistent definition: they apply
    at the next start, so a running VM's are changed too."""
    instance = get_instance(request.user, pk, perm_type="change")
    options = {key: request.POST.get(key, "") for key in ("title", "description") if key in request.POST}
    with audit_vm(request, instance, "edit options"):
        instance.proxy.set_options(options)
    messages.success(request, _("Title and description saved"))
    return _back(request, pk, "options")


@require_POST
@serialize_user_quota
@serialize_instance_mutation
def set_template(request, pk):
    """Marks a shut-off VM as a template, or a template as a VM again; only
    superusers and template editors. A template is not counted and cannot be started:
    making it a VM again adds it to the owner's usage, so the quota applies."""
    instance = get_instance(request.user, pk, perm_type="change")
    if "edit_templates" not in vm_rights(request.user, instance):
        raise PermissionDenied
    is_template = bool(request.POST.get("is_template"))
    if instance.proxy.get_status() != 5:
        messages.error(request, _("Shut the VM down to change whether it is a template."))
        return _back(request, pk, "options")
    if instance.is_template and not is_template and not request.user.is_superuser:
        quota_msg = utils.check_user_quota(request.user, 1, instance.vcpu, instance.memory,
                                           utils.disk_gib(instance.disks), vm=instance)
        if quota_msg:
            messages.error(request, quota_refused(quota_msg, gettext_noop("%(quota)s: '%(instance_name)s' stays a template."),
                                                  instance_name=instance.name))
            return _back(request, pk, "options")
    with audit_vm(request, instance, "mark as template" if is_template else "unmark as template"):
        if is_template and instance.autostart:  # the host would start it
            instance.proxy.set_autostart(0)
        instance.is_template = is_template
        instance.save(update_fields=["is_template"])
    return _back(request, pk, "options")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_disk_limit(request, pk):
    """A disk's I/O limit, IOPS and MiB/s (0: none), at once on a running VM and from its next start."""
    instance = get_instance(request.user, pk)
    dev = request.POST.get("dev", "")
    iops, mibps = (request.POST.get(field, "").strip() for field in ("iops", "mibps"))
    # both given, as plain digits: a missing one would clear its limit
    if not all(value.isascii() and value.isdigit() and len(value) <= 8 for value in (iops, mibps)) \
            or int(iops) > IOPS_MAX or int(mibps) * 2**20 > BYTES_MAX:
        messages.error(request, _("An I/O limit is whole numbers of IOPS and MiB/s, 0 for none"))
        return _back(request, pk, "disks")
    if _disk_changed(request, instance.config_disks):  # the form's disk was replaced since
        return _back(request, pk, "disks")
    try:
        with audit_vm(request, instance, f"disk {dev} I/O limit {int(iops)} IOPS, {int(mibps)} MiB/s"):
            instance.proxy.set_disk_limit(dev, int(iops), int(mibps) * 2**20)
    except libvirtError as err:  # the panel's refusals (OperationError) and libvirt's
        messages.error(request, error_text(request, err))
    return _back(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation  # not while a deletion or a restore over it runs: it would not stop them
def set_protected(request, pk):
    """Turns a VM's protection against deletion and a restore over it on or off."""
    instance = get_instance(request.user, pk)
    protected = bool(request.POST.get("protected"))
    with audit_vm(request, instance, "protect" if protected else "unprotect") as entry, transaction.atomic():
        lock_ownership()  # not while the VM's protection is kept or given back (computes.utils.forget)
        entry.skip = moved = _moved_meanwhile(pk, instance)  # its host's list may have dropped it meanwhile
        if not moved:
            Instance.objects.filter(pk=instance.pk).update(protected=protected)
    return _moved(request, pk) if moved else _back(request, pk, "options")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_remote_restart(request, pk):
    """Whether the VM is started again on another host when it crashes or its host is lost."""
    instance, choice = get_instance(request.user, pk), request.POST.get("remote_restart")
    home = focus.named(instance.redundancy_group)[1] if choice == "keep" else None  # it is on a host outside its group, and stays in it
    if home and not instance.is_template:
        try:
            more = focus.own_answers({**request.POST.dict(), "failover_host": ""}, instance)
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        else:
            focus.pin(request, [instance], more.get("pinned", instance.pinned))
            Instance.objects.filter(pk=instance.pk).update(on_crash=more.get("on_crash", instance.on_crash))
    elif choice not in focus.CHOICES or instance.is_template:
        messages.error(request, _("Choose what happens to the VM when it crashes or its host is lost."))
    elif choice == "on" and not focus.beside(instance.compute):
        messages.error(request, _("Its host is in no redundancy group. Make one, or add the host to one, on the Availability page of its cluster."))
    else:
        try:
            focus.set_restart(request, [instance], focus.CHOICES[choice], **focus.own_answers(request.POST, instance))
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
    return _back(request, pk, "options")


@superuser_only
@require_POST
def set_power_group(request, pk):
    """The quiet time of the VM (computes.powersave)."""
    instance, key = get_instance(request.user, pk), request.POST.get("power_group", "")
    group = next((row for row in PowerGroup.objects.filter(cluster=Cluster.of(instance.compute), removed=False) if str(row.pk) == key), None)
    if key and str(instance.power_group_id) == key:
        pass  # as it was, also where it is of another cluster
    elif key and group is None or instance.is_template:
        messages.error(request, _("Choose a power saving group of the VM's cluster."))
    elif by_itself := next((row for row in (group, instance.power_group) if row and not row.removed and scope_of(row) != "instances" and not (row != group and group)), None):
        messages.error(request, _("The power saving group %(group)s chooses its VMs by itself (%(whom)s). Change that in the group.") % {"group": by_itself.name, "whom": told(by_itself)})
    elif instance.power_group_id != (group and group.pk):
        with audit_vm(request, instance, f"power saving group: {group.name if group else 'none'}"):
            Instance.objects.filter(pk=instance.pk).update(power_group=group)
        messages.success(request, _("Power saving group saved."))
    return _back(request, pk, "options")


# Public view names used by the URL router and REST API.
from .creation import (
    in_maintenance as in_maintenance,
    create_instance_select_type as create_instance_select_type,
    refused_lists as refused_lists,
    create_instance as create_instance,
    flavors as flavors,
    flavors_reply as flavors_reply,
    flavor_create as flavor_create,
    flavor_delete as flavor_delete,
)
from .devices import (
    _hostdevs_of as _hostdevs_of,
    host_devices as host_devices,
    add_usb_hostdev as add_usb_hostdev,
    add_pci_hostdev as add_pci_hostdev,
    delete_pci_hostdev as delete_pci_hostdev,
    delete_usb_hostdev as delete_usb_hostdev,
)
from .hardware import (
    resizevm_cpu as resizevm_cpu,
    resize_memory as resize_memory,
    fstrim as fstrim,
    set_vcpu as set_vcpu,
    processor_form as processor_form,
    set_cpu_type as set_cpu_type,
    set_vcpu_hotplug as set_vcpu_hotplug,
    set_autostart as set_autostart,
    unset_autostart as unset_autostart,
    set_bootmenu as set_bootmenu,
    unset_bootmenu as unset_bootmenu,
    set_bootorder as set_bootorder,
    change_xml as change_xml,
    set_guest_agent as set_guest_agent,
    set_rng as set_rng,
    set_tpm as set_tpm,
    set_on_crash as set_on_crash,
    set_switches as set_switches,
    set_video_model as set_video_model,
)
from ..guest_access import change_guest
from .bulk import (
    bulk_group as bulk_group,
    bulk_owner as bulk_owner,
    bulk_tag as bulk_tag,
    bulk_restart as bulk_restart,
    bulk_power as bulk_power,
    bulk_snapshot as bulk_snapshot,
)
from .inventory import (
    find_address as find_address,
    vm_report as vm_report,
)
from .power import (
    poweron as poweron,
    powercycle as powercycle,
    poweroff as poweroff,
    suspend as suspend,
    resume as resume,
    force_off as force_off,
)
from .storage import (
    resize_disk as resize_disk,
    add_new_vol as add_new_vol,
    add_existing_vol as add_existing_vol,
    _attach_volume as _attach_volume,
    edit_volume as edit_volume,
    delete_vol as delete_vol,
    detach_vol as detach_vol,
    add_cdrom as add_cdrom,
    cdrom_bus_choices as cdrom_bus_choices,
    detach_cdrom as detach_cdrom,
    unmount_iso as unmount_iso,
    mount_iso as mount_iso,
    console_media as console_media,
    set_console_media as set_console_media,
    refresh_iso as refresh_iso,
)
from .network import (
    change_network as change_network,
    add_network as add_network,
    delete_network as delete_network,
    set_link_state as set_link_state,
    set_qos as set_qos,
    unset_qos as unset_qos,
)
from .snapshots import (
    snapshot as snapshot,
    delete_snapshot as delete_snapshot,
    revert_snapshot as revert_snapshot,
    create_external_snapshot as create_external_snapshot,
    revert_external_snapshot as revert_external_snapshot,
    _snapshot_job as _snapshot_job,
    delete_external_snapshot as delete_external_snapshot,
)
from .cloning import _clone_source as _clone_source, clone as clone
from .migration import (
    migrate as migrate,
    move_disk as move_disk,
    migrate_targets as migrate_targets,
    migrate_plan as migrate_plan,
)
from .console import update_console as update_console, keyfile_value as keyfile_value, getvvfile as getvvfile
