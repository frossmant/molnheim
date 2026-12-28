"""Jobs of the instances app (operations framework, spec section 5)."""

import math
import os
import re
import time
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Q
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.translation import gettext_noop
from django.utils.translation import gettext_noop as _
from libvirt import (VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE, VIR_DOMAIN_JOB_NONE, VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL,
                     VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTOFF, VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA, VIR_DOMAIN_UNDEFINE_KEEP_NVRAM, VIR_DOMAIN_UNDEFINE_MANAGED_SAVE,
                     VIR_DOMAIN_UNDEFINE_NVRAM, VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA, VIR_DOMAIN_XML_INACTIVE,
                     VIR_ERR_NO_DOMAIN, VIR_ERR_NO_STORAGE_VOL, libvirtError)
from lxml import etree
from vrtManager import util
from vrtManager.connection import NVRAM_DIR, wvmConnect
from vrtManager.create import cpu_choices, wvmCreate
from vrtManager.instance import HOST_DEVICES, check_snapshot_name, wvmInstance, wvmInstances
from vrtManager.nodedevs import check_hostdevs, creation_hostdevs
from vrtManager.storage import FILE_POOL_TYPES

from accounts.models import UserInstance, UserSSHKey
from appsettings.settings import app_settings
from computes import pool as resource_pool
from computes import apart, automation, bmc, drills, elsewhere, focus, frozen, lost, patch_rounds, plan_mail, ready, rescue, spare
from computes.models import Compute
from computes.reach import Reach
from instances import addresses, setup, snooze, summary, utils
from instances.activity import require_idle
from instances.cloudinit import chosen, user_data as cloud_data
from instances.chosen import scope_of
from instances.models import BinnedVM, Instance, VMProfile
from instances.monitoring import sample
from instances.schedules import run_schedules
from instances.states import state_reason
from logs.audit import write
from molnheim import sealed
from operations import alerts, claims, heartbeat
from operations.events import EVENTS
from operations.utils import REPORTED, safe_text, said, say
from operations.jobs import Cancelled, Kind, Outcome, Plan, register, register_periodic
from operations.models import Claim, Operation


def _authorized(user, pk):
    """The instance views' rule: the snapshot right."""
    from instances.views import get_instance

    if user is None or not user.is_active:
        raise PermissionDenied
    return get_instance(user, pk, perm_type="snapshot")


def _proxy(instance):
    c = instance.compute
    return wvmInstance(c.hostname, c.login, c.type, instance.name, uuid=instance.uuid)


def _instance(pk):
    return Instance.objects.select_related("compute").get(pk=pk)


def _vm_plan(params):
    """A job on one VM: the VM exclusive, its compute shared."""
    instance = _instance(params["instance"])
    return Plan(
        claims={claims.compute_key(instance.compute_id): Claim.SHARED,
                claims.instance_key(instance.uuid): Claim.EXCLUSIVE},
        resource=claims.instance_key(instance.uuid),
        label=f"{instance.compute.name}/{instance.name}",
        intent={"compute": instance.compute_id, "uuid": instance.uuid},
    )


MOVED = _("The VM moved to another host after the job was queued")


def unprotected(instance):
    """instance, unless it is protected: not deleted nor restored over."""
    if instance.protected:
        raise util.OperationError(_("%(vm)s is protected: a superuser turns its protection off on its Settings tab "
                                    "first"), vm=instance.name)
    return instance


def _checked_proxy(op):
    """In the worker: the user may still change the VM, and it did not move."""
    instance = _authorized(op.user, op.params["instance"])
    if instance.compute_id != op.intent["compute"]:
        raise util.OperationError(MOVED)
    return _proxy(instance)


def _recovery_proxy(op):
    """The VM for recovery; None when it left the compute the job ran on."""
    instance = Instance.objects.select_related("compute").filter(pk=op.params["instance"]).first()
    if instance is None or instance.compute_id != op.intent.get("compute"):
        return None
    try:
        return _proxy(instance)
    except libvirtError as err:
        if err.get_error_code() == VIR_ERR_NO_DOMAIN:
            return None
        raise  # unreachable: recovery waits and retries


def _libvirt_busy(dom):
    """libvirt still runs a job on the VM that the worker no longer waits for."""
    return dom.isActive() and dom.jobInfo()[0] != VIR_DOMAIN_JOB_NONE


def _active(op):
    """The job has not ended: a cancel hook still acts for it."""
    return Operation.objects.filter(pk=op.pk, state__in=Operation.ACTIVE).exists()


def _log(op, state, action, vm=None):
    """The job's row: "VM <name>: <action>", the end state added unless it succeeded."""
    compute, _sep, label_vm = op.resource_label.rpartition("/")  # a VM name has no "/"
    vm = vm or label_vm
    message = f"VM {vm}: {action}"
    return compute, vm, op.intent["uuid"], message if state == Operation.SUCCEEDED else f"{message} ({state})"


def _snapshot_free_space():
    """The free space each storage pool keeps for a snapshot, from the
    Settings page; an invalid value leaves the backend's default."""
    values = {}
    for key, argument in (("SNAPSHOT_FREE_SPACE_PERCENT", "free_percent"), ("SNAPSHOT_FREE_SPACE_MIN_GIB", "free_min_gib")):
        try:
            value = float(getattr(app_settings, key))
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(value) and value >= 0:
            values[argument] = value
    return values


CLONE_POST_KEY_RE = re.compile(r"^(clone-net-mac-\d+|disk-[a-z0-9]+|meta-[a-z0-9]+)$")
CLONE_FIELDS = ("name", "clone-title", "clone-description", "clone-vcpu", "clone-memory", "clone-start", "clone-disconnect", "redundant", "backup_policy", "vm_group", "vm_tags")


def clone_data(user, instance, fields):
    """The clone's settings from the form fields and the source as it is now,
    and what it adds to the user's quota; OperationError with the reason when
    it cannot be made."""
    from instances.views import VOLUME_NAME_RE

    data = dict()
    data["name"] = fields.get("name", "").strip()
    data["clone-title"] = fields.get("clone-title", "").strip()
    data["clone-description"] = fields.get("clone-description", "").strip()

    # the clone copies the persistent definition, with the size the form gives
    charged = {}
    for key, source, refusal in (("vcpu", instance.config_vcpu, _("Enter a whole number of vCPUs for the clone")),
                                 ("memory", instance.config_memory,
                                  _("Enter a whole number of memory (MiB) for the clone"))):
        value = fields.get(f"clone-{key}") or str(source)
        if not value.isdecimal() or int(value) < 1:
            raise util.OperationError(refusal)
        # None: as the VM, nothing to change after the copy
        data[key] = int(value) if int(value) != source else None
        # the larger: a resize that fails after the copy leaves the clone at the VM's size
        charged[key] = max(int(value), source)
    data["start"] = fields.get("clone-start") == "true"
    if fields.get("clone-disconnect") == "true":
        data["disconnect"] = True
    quota = {"cpus": charged["vcpu"], "memory": charged["memory"], "disk": utils.disk_gib(instance.config_disks)}
    quota_msg = utils.check_user_quota(user, 1, quota["cpus"], quota["memory"], quota["disk"],
                                       place=Instance(compute=instance.compute))

    data["disk_owner_uid"] = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_UID)
    data["disk_owner_gid"] = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_GID)

    # Only superusers may choose disk names and MAC addresses; the form only
    # shows those fields to them.
    if user.is_superuser:
        for key, value in fields.items():
            if CLONE_POST_KEY_RE.fullmatch(key):
                data[key] = value.strip()

    # A user who is not a superuser clones to a free name the form offers, or,
    # with automatic names, to the first one; a superuser to any name.
    free_names = utils.get_clone_free_names()
    auto_name = app_settings.CLONE_INSTANCE_AUTO_NAME == "True"
    if not user.is_superuser and not auto_name and data["name"] not in free_names:
        raise util.OperationError(_("Choose the clone's name from the list of free names"))
    if auto_name and (not data["name"] or not user.is_superuser):
        data["name"] = free_names[0]
        for disk in instance.config_disks:
            data[f"disk-{disk['dev']}"] = utils.get_clone_disk_name(disk, instance.name, data["name"])

    if not user.is_superuser:
        for disk in instance.config_disks:
            data[f"disk-{disk['dev']}"] = utils.get_clone_disk_name(disk, instance.name, data["name"])
        for num in range(len(instance.config_networks)):
            key = f"clone-net-mac-{num}"
            if not data.get(key):
                data[key] = (utils.get_dhcp_mac_address(data["name"]) if num == 0 else "") or utils.get_random_mac_address()

    check_instance = Instance.objects.filter(name=data["name"])
    invalid_macs = [
        value for key, value in data.items()
        if key.startswith("clone-net-mac-") and not utils.MAC_ADDRESS_RE.fullmatch(value)
    ]
    invalid_disks = [
        value for key, value in data.items()
        # None: a disk without a volume, which clone_instance does not copy.
        if key.startswith("disk-") and value is not None and not VOLUME_NAME_RE.fullmatch(value)
    ]

    if not user.is_superuser and quota_msg == utils.QUOTA_UNVERIFIED:
        raise util.OperationError(utils.QUOTA_UNVERIFIED_TEXT)
    if not user.is_superuser and quota_msg:
        raise util.OperationError(_("%(quota)s: cannot create '%(clone_name)s'."),
                                  quota=utils.quota_message(quota_msg), clone_name=data["name"])
    if check_instance:
        raise util.OperationError(_("A VM named '%(clone_name)s' already exists"), clone_name=data["name"])
    if len(data["name"]) > 64:  # as a new VM's: the panel's records hold 255
        raise util.OperationError(_("The VM name '%(clone_name)s' is longer than 64 characters"),
                                  clone_name=data["name"])
    if not re.match(r"^[a-zA-Z0-9-]+$", data["name"]):
        raise util.OperationError(_("The VM name '%(clone_name)s' contains invalid characters"),
                                  clone_name=data["name"])
    if invalid_macs:
        raise util.OperationError(_("The MAC address '%(clone_mac)s' is not valid"), clone_mac=", ".join(invalid_macs))
    # two NICs of one address on a network take each other's traffic
    taken = {net["mac"].lower() for net in instance.config_networks}
    for key, value in data.items():
        if key.startswith("clone-net-mac-"):
            mac = value.lower() if ":" in value else ":".join(value[i:i + 2] for i in range(0, 12, 2)).lower()
            if mac in taken:
                raise util.OperationError(_("MAC address %(mac)s is the VM's or another NIC's of the clone"), mac=mac)
            taken.add(mac)
    if invalid_disks:
        raise util.OperationError(_("Disk name '%(disk_name)s' contains invalid characters!"),
                                  disk_name=", ".join(str(v) for v in invalid_disks))
    return data, quota


def _finish_clone(op, clone, warning):
    """The clone, defined but not recorded yet (the quota counts the job, at the
    size it charged, until then): the size the form gave, and started if
    asked. It is made either way: a step that fails is a warning of the job."""
    c = Compute.objects.get(pk=op.intent["compute"])
    proxy = wvmInstance(c.hostname, c.login, c.type, op.intent["name"], uuid=op.intent["uuid"])
    notes = list(warning)
    try:
        if clone.get("vcpu"):
            proxy.resize_cpu(str(clone["vcpu"]), str(clone["vcpu"]))
        if clone.get("memory"):
            proxy.resize_mem(clone["memory"], clone["memory"])
        if clone.get("start"):
            c.refuse_start(proxy.instance)  # put in maintenance while the disks were copied: the clone stays off
            added = proxy.start()
            if utils.started("", added):
                write(op.username, c.name, op.intent["name"], f"VM {op.intent['name']}: {utils.started('start the clone', added)}",
                      True, op.client_ip, op.intent["uuid"])
    except libvirtError as err:
        notes += say(_("The clone is made, but not as asked: %(error)s"), error=err)
        write(op.username, c.name, op.intent["name"], f"VM {op.intent['name']}: resize or start the clone: "
              f"{safe_text(err)}", False, op.client_ip, op.intent["uuid"])
    return {"warning": notes} if notes else {}


def _recovered_clone(op):
    """A clone defined before the worker stopped: given the size asked and
    started if asked, unless it runs, as starting is the last step."""
    if _domain(op.intent["compute"], op.intent["uuid"]).state()[0] != VIR_DOMAIN_SHUTOFF:
        return {}
    return _finish_clone(op, op.intent["clone"], [])


def _remove_clone_nvram(op):
    """The copy of the VM's UEFI variables a shut-off clone made just before
    it defines the clone (define_clone), left by a worker that stopped
    between the two: the clone was not defined, and no VM has it."""
    if not (path := op.intent.get("nvram_copy")):
        return
    c = Compute.objects.get(pk=op.intent["compute"])
    host = wvmInstances(c.hostname, c.login, c.type)
    try:
        if os.path.dirname(path) == NVRAM_DIR:  # a volume only of a pool there, which may be none
            host.delete_nvram(os.path.basename(path))
        else:
            host.wvm.storageVolLookupByPath(path).delete(0)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
            raise  # unreachable: recovery waits and retries


def _clone_made(op, result):
    """Records the clone; the job's result, with the clone's page, which the
    job panel opens: the page the job ran from is the VM cloned."""
    record_vm(op, owner=True)
    return {**result, "open": _clone_page(op)}


def _clone_page(op):
    clone = Instance.objects.get(compute_id=op.intent["compute"], uuid=op.intent["uuid"])
    return reverse("instances:instance", args=[clone.pk])


def vm_claims(compute, name):
    """A job that adds a VM: other VMs stay usable; the VM list reconcile waits."""
    return {claims.compute_key(compute.pk): Claim.SHARED, claims.reconcile_key(compute.pk): Claim.EXCLUSIVE,
            claims.name_key(name): Claim.EXCLUSIVE}


def record_vm(op, owner):
    """The panel's records of the new VM, as the synchronous views wrote them;
    together, as the quota then counts the VM instead of its clone job."""
    with transaction.atomic():
        vm = Instance.objects.get_or_create(compute_id=op.intent["compute"], uuid=op.intent["uuid"],
                                            defaults={"name": op.intent["name"]})[0]
        boss = bool(op.user_id) and op.user.is_superuser
        asked = {**op.params.get("fields", {}), **op.params} if boss else op.params  # the fields are of a clone's form
        if asked.get("vm_group") and not vm.vm_group:
            vm.vm_group = asked["vm_group"]
            vm.save(update_fields=["vm_group"])
        join_rule(vm, op.params)
        if boss:
            focus.start_as(vm, asked.get("redundant"))
            setup.give(vm, asked)
        source = Instance.objects.filter(pk=op.params["instance"]).first() if op.kind == "instance.clone" else None
        if kept := setup.defaults(source) if source else {}:
            if not boss:  # who clones it did not see them
                setup.give(vm, {"vm_tags": ",".join(kept.get("tags", [])), "backup_policy": kept.get("backup_policy")})
            setup.give_more(vm, kept)
        if owner and op.user_id:
            UserInstance.objects.get_or_create(instance=vm, user_id=op.user_id,
                                               defaults={"is_delete": True, "is_change": True, "is_vnc": True})
        return vm


def vm_outcome(op, owner, volumes, pools=None):
    """The VM is defined last: if it exists, the job succeeded. If it does not and
    none of its planned volumes exists either, the job failed and changed nothing.
    The volumes are looked for in the pools named, else in every running pool."""
    c = Compute.objects.get(pk=op.intent["compute"])
    conn = wvmConnect(c.hostname, c.login, c.type).wvm
    try:
        conn.lookupByUUIDString(op.intent["uuid"])
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise  # unreachable: recovery waits and retries
        held = set()
        # a pool named that is not running cannot be listed: recovery waits for it
        for pool in (conn.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE) if pools is None
                     else [conn.storagePoolLookupByName(name) for name in pools]):
            held.update(pool.listVolumes())
        left = sorted(held & set(volumes))
        if not left:
            return Outcome(Operation.FAILED, error=say(_("The VM was not defined and no volume of it was left.")))
        return Outcome(Operation.UNCERTAIN, error=say(
            _("The VM was not defined; check these volumes, then resolve this job: %(volumes)s"), volumes=", ".join(left)))
    record_vm(op, owner)
    return Outcome(Operation.SUCCEEDED)


def _clonable(user, pk):
    from instances.views import _clone_source

    if user is None or not user.is_active:
        raise PermissionDenied
    try:
        return _clone_source(user, pk)
    except Http404 as err:  # their access was taken away
        raise PermissionDenied from err


def _merged(jobs):
    """(done, total) bytes of the snapshot's block jobs."""
    return sum(j["cur"] for j in jobs), sum(j["end"] for j in jobs)


@register
class DeleteExternalSnapshot(Kind):
    name = "snapshot.delete"
    label = gettext_noop("Delete snapshot")
    time_limit = 6 * 3600  # a merge cannot be stopped: over time is only noted
    progress_bytes = True  # libvirt block job cur/end

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "name": str(raw.get("name", ""))}

    def validate(self, user, params):
        instance = require_idle(_authorized(user, params["instance"]))
        if params["name"] not in _proxy(instance).instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
            raise util.OperationError(_("The VM has no external snapshot named %(name)s"), name=params["name"])

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        proxy = _checked_proxy(op)
        proxy._snapshot(op.params["name"], external=True)
        proxy._check_snapshot_state()

    def run(self, op, ctx):
        proxy = _proxy(_instance(op.params["instance"]))
        ctx.record_intent(before=proxy.snapshot_files_state())
        ctx.set_phase(gettext_noop("Merging the snapshot"))
        return {"left_behind": proxy.delete_external_snapshot(op.params["name"])}

    def progress(self, op):
        jobs = _proxy(_instance(op.params["instance"])).get_snapshot_jobs()
        return _merged(jobs) if jobs else None

    def reconcile(self, op):
        instance = Instance.objects.select_related("compute").filter(pk=op.params["instance"]).first()
        if instance is None or instance.compute_id != op.intent.get("compute"):
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        try:
            proxy = _proxy(instance)
            listed = op.params["name"] in proxy.instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL)
            jobs = proxy.get_snapshot_jobs()
        except util.ConnectionFailed:
            raise  # unreachable: recovery waits and retries
        except libvirtError as err:  # OperationError is a libvirtError too
            if err.get_error_code() == VIR_ERR_NO_DOMAIN:
                return Outcome(Operation.UNCERTAIN, error=say(_("The VM is no longer on its host")))
            raise
        if jobs:
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still merging the snapshot"),
                           stalled=all(j["cur"] == j["end"] for j in jobs),
                           progress=_merged(jobs))
        if not listed:
            before = op.intent.get("before")  # recorded with effects_started; absent only if run never began
            left = proxy.left_behind_since(before) if before else []
            return Outcome(Operation.SUCCEEDED, result={"left_behind": left})
        return Outcome(Operation.UNCERTAIN, error=say(_(
            "The snapshot is still listed and no merge runs. It cannot be told whether the disks changed; "
            "check the VM before deleting the snapshot again or reverting to it.")))

    def log_entry(self, op, state):
        return _log(op, state, f"delete external snapshot {op.params['name']}")


GONE = _("The VM is no longer on the host the job ran on")


@register
class CreateSnapshot(Kind):
    name = "snapshot.create"
    label = gettext_noop("Take snapshot")
    time_limit = 6 * 3600  # a snapshot cannot be stopped: over time is only noted

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "name": str(raw.get("name", "")),
                "description": str(raw.get("description", "")), "external": bool(raw.get("external")),
                "memory": bool(raw.get("memory")), "quiesce": bool(raw.get("quiesce"))}

    def validate(self, user, params):
        check_snapshot_name(params["name"])
        proxy = _proxy(require_idle(_authorized(user, params["instance"])))
        if params["external"]:  # what it reads before taking one, refused before it is queued
            proxy.check_external_snapshot(params["name"])
        # recovery counts a listed snapshot as taken by the job
        elif params["name"] in proxy.instance.snapshotListNames(0):
            raise util.OperationError(_("A snapshot named %(name)s already exists"), name=params["name"])

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        # a snapshot taken outside the panel since the job was queued may have
        # the name, and recovery would count it as this job's
        if op.params["name"] in _checked_proxy(op).instance.snapshotListNames(0):
            raise util.OperationError(_("A snapshot named %(name)s already exists"), name=op.params["name"])

    def run(self, op, ctx):
        p = op.params
        proxy = _proxy(_instance(p["instance"]))
        ctx.record_intent()
        ctx.set_phase(gettext_noop("Taking the snapshot"))
        if p["external"]:
            proxy.create_external_snapshot(p["name"], p["description"], p["memory"], p["quiesce"],
                                           **_snapshot_free_space())
        else:
            proxy.create_snapshot(p["name"], p["description"])
        return {}

    def reconcile(self, op):
        proxy = _recovery_proxy(op)
        if proxy is None:
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        if _libvirt_busy(proxy.instance):
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still taking the snapshot"))
        if op.params["name"] in proxy.instance.snapshotListNames(0):
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(_("The snapshot was not taken")))

    def log_entry(self, op, state):
        kind = "external snapshot" if op.params["external"] else "snapshot"
        return _log(op, state, f"take {kind} {op.params['name']}")


def _current(proxy):
    dom = proxy.instance
    return dom.snapshotCurrent(0).getName() if dom.hasCurrentSnapshot(0) else None


def _snapshot_definitions(proxy, params):
    """The VM's definitions in the snapshot a revert restores (as it runs,
    and as saved), and whether they give it host devices."""
    tree = etree.fromstring(proxy._snapshot(params["name"], params["external"]).getXMLDesc(0))
    definitions = tree.xpath("domain | inactiveDomain")
    return any(definition.xpath(HOST_DEVICES) for definition in definitions), definitions


def _revert_quota(user, instance, proxy, params):
    """A revert gives the VM the vCPUs and memory it had then: what that adds
    to what it has now (running or at its next start) must fit the user's
    quota, as a resize must."""
    if user.is_superuser or instance.is_template:
        return
    sizes = [(d.findtext("vcpu"), d.findtext("memory")) for d in _snapshot_definitions(proxy, params)[1]]
    if not sizes or any(None in size for size in sizes):  # an old snapshot may record only the VM's UUID
        raise util.OperationError(_("Snapshot %(name)s does not record the VM's vCPUs and memory: "
                                    "the quota cannot be checked."), name=params["name"])
    with proxy.cached_reads():
        cpus = max(int(vcpu) for vcpu, _memory in sizes) - max(proxy.get_vcpu(), proxy.get_vcpu(config=True))
        memory = (max(int(memory) // 1024 for _vcpu, memory in sizes)
                  - max(proxy.get_memory(), proxy.get_memory(config=True)))
    quota = utils.check_user_quota(user, 0, cpus, memory, 0, vm=instance)
    if quota == utils.QUOTA_UNVERIFIED:
        raise util.OperationError(utils.QUOTA_UNVERIFIED_TEXT)
    if quota:
        raise util.OperationError(_("%(quota)s: cannot revert to snapshot %(name)s."),
                                  quota=utils.quota_message(quota), name=params["name"])


def _revert_start(instance, proxy, params):
    """A revert to a snapshot of the VM running or paused (with its memory)
    starts a shut-off VM, and one of it running resumes a paused VM: not on
    a host in maintenance (Compute.refuse_start). A disk-only one
    ("disk-snapshot") keeps the VM as it is."""
    snapshot = proxy._snapshot(params["name"], params["external"])
    state = util.get_xml_path(snapshot.getXMLDesc(0), "/domainsnapshot/state")
    status = proxy.get_status()
    if status == 5 and state in ("running", "paused") or status == 3 and state == "running":
        instance.compute.refuse_start(proxy.instance)


@register
class RevertSnapshot(Kind):
    name = "snapshot.revert"
    label = gettext_noop("Revert snapshot")
    time_limit = 6 * 3600  # a revert cannot be stopped: over time is only noted

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "name": str(raw.get("name", "")),
                "external": bool(raw.get("external"))}

    def validate(self, user, params):
        instance = require_idle(_authorized(user, params["instance"]))
        proxy = _proxy(instance)
        _revert_start(instance, proxy, params)
        _revert_quota(user, instance, proxy, params)

    def plan(self, user, params):
        plan = _vm_plan(params)
        instance = _instance(params["instance"])
        # a revert that gives the VM host devices holds the whole compute: no other VM takes them meanwhile
        if _snapshot_definitions(_proxy(instance), params)[0]:
            plan.claims[claims.compute_key(plan.intent["compute"])] = Claim.EXCLUSIVE
        # the user's quota until it ends: the worker's check and the revert are one step to other
        # increases (a resize, another revert), as a resize's check and change are
        if not user.is_superuser and not instance.is_template:
            plan.claims.update(dict.fromkeys(claims.quota_keys(user), Claim.EXCLUSIVE))
        return plan

    def precheck(self, op, ctx):
        proxy = _checked_proxy(op)
        if op.params["external"]:
            proxy.check_external_revert(op.params["name"])
        else:
            proxy.check_internal_revert()
        instance = _instance(op.params["instance"])
        _revert_start(instance, proxy, op.params)  # put in maintenance meanwhile, or the VM shut off
        # again: a resize while it was queued may have used the quota
        _revert_quota(op.user, instance, proxy, op.params)
        # a revert gives the VM the host devices it had then: not one given since to another VM
        has_hostdevs, definitions = _snapshot_definitions(proxy, op.params)
        if has_hostdevs:
            check_hostdevs(proxy, proxy.instance.name(), definitions, restore=True)

    def run(self, op, ctx):
        proxy = _proxy(_instance(op.params["instance"]))
        ctx.record_intent(was_current=_current(proxy))
        ctx.set_phase(gettext_noop("Reverting the VM"))
        if op.params["external"]:
            return {"left_behind": proxy.revert_external_snapshot(op.params["name"])}
        proxy.snapshot_revert(op.params["name"])
        return {}

    def reconcile(self, op):
        proxy = _recovery_proxy(op)
        if proxy is None:
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        if _libvirt_busy(proxy.instance):
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still reverting the VM"))
        if _current(proxy) == op.params["name"] != op.intent.get("was_current"):
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.UNCERTAIN, error=say(_(
            "It cannot be told whether the VM was reverted; check it, then revert again or resolve this job.")))

    def log_entry(self, op, state):
        kind = "external snapshot" if op.params["external"] else "snapshot"
        return _log(op, state, f"revert to {kind} {op.params['name']}")


def _delete_created(proxy, op):
    """The volumes this job made; nothing else."""
    for entry in op.intent.get("created", []):
        try:
            proxy.get_volume_by_path(entry["path"]).delete(0)
        except libvirtError as err:
            if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                raise


CLONE_STATE_REFUSED = _("The VM must be running, paused or shut off to be cloned")
THAW_FAILED = _("The guest's file systems could not be thawed (%(error)s); thaw them with: virsh domfsthaw %(vm)s")
PAUSED_FROZEN = _("%(vm)s is paused and its file systems may still be frozen: resume it, then thaw them with: "
                  "virsh domfsthaw %(vm)s")


def _check_clone_state(proxy, data):
    """A shut-off VM is copied as it is, into names its pools do not have; a
    running or paused one only when a live clone can work; other states are
    refused."""
    status = proxy.get_status()
    if status in (1, 3):
        proxy.live_clone_targets(data, **_snapshot_free_space())
    elif status == 5:
        proxy.check_clone_volumes(data)
    else:
        raise util.OperationError(CLONE_STATE_REFUSED)


@register
class CloneInstance(Kind):
    """A shut-off VM is copied volume by volume; a running or paused one with
    libvirt's push backup, which copies its disks from one instant."""

    name = "instance.clone"
    label = gettext_noop("Clone VM")
    cancellable = True  # libvirt aborts a live copy; a shut-off copy runs to its end
    progress_bytes = True  # libvirt backup job disk_processed/disk_total

    def normalize(self, raw):
        fields = {k: str(v) for k, v in raw.items() if k in CLONE_FIELDS or CLONE_POST_KEY_RE.fullmatch(k)}
        return {"instance": int(raw["instance"]), "fields": fields}

    def plan(self, user, params):
        instance = require_idle(_clonable(user, params["instance"]))
        instance.compute.refuse_new_vms()  # the clone is made on the VM's host
        if user.is_superuser and params["fields"].get("vm_group") and params["fields"]["vm_group"] not in setup.paths(instance.compute):
            raise util.OperationError(_("The VM group is no longer available on this host."))
        # the source once a request: a running VM's NICs read its guest agent, which may take its whole timeout
        with instance.proxy.cached_reads():
            data, quota = clone_data(user, instance, params["fields"])
            memory, vcpus = data.get("memory") or instance.proxy.get_memory(config=True), data.get("vcpu") or instance.proxy.get_vcpu(config=True)
            spare.refuse_new(instance.compute, memory, params["fields"].get("redundant") if user.is_superuser else None, vcpus, group=params["fields"].get("vm_group", ""))
            asked = {}
            for disk in instance.config_disks:
                if data.get(f"disk-{disk['dev']}"):
                    asked.setdefault(disk["storage"], {})[data[f"disk-{disk['dev']}"]] = int(disk.get("size") or 0)
            resource_pool.refuse_disks(instance.compute, {pool: sum(disks.values()) for pool, disks in asked.items()})
        keys = vm_claims(instance.compute, data["name"])
        # the VM's definition is read again when the clone is defined
        keys[claims.instance_key(instance.uuid)] = Claim.EXCLUSIVE
        for disk in instance.config_disks:
            if name := data.get(f"disk-{disk['dev']}"):
                keys[claims.volume_key(instance.compute_id, disk["storage"], name)] = Claim.EXCLUSIVE
        _check_clone_state(instance.proxy, data)
        return Plan(claims=keys, resource=claims.instance_key(instance.uuid),
                    label=f"{instance.compute.name}/{instance.name}",
                    intent={"compute": instance.compute_id, "uuid": str(uuid4()), "name": data["name"],
                            "clone": data, "quota": quota, "takes": [int(memory) << 10, int(vcpus)], "disks": asked})

    def precheck(self, op, ctx):
        instance = _clonable(op.user, op.params["instance"])
        if instance.compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)
        instance.compute.refuse_new_vms()
        # a VM found on a host since the job was queued may have taken the name
        if Instance.objects.filter(name=op.intent["name"]).exists():
            raise util.OperationError(_("A VM named '%(clone_name)s' already exists"), clone_name=op.intent["name"])
        if takes := op.intent.get("takes"):
            with resource_pool.of_job(op):
                spare.refuse_new(instance.compute, takes[0] >> 10, op.params["fields"].get("redundant") if op.user.is_superuser else None, takes[1], group=op.params["fields"].get("vm_group", ""))
                resource_pool.refuse_disks(instance.compute, {pool: sum(disks.values()) for pool, disks in op.intent.get("disks", {}).items()})
        _check_clone_state(instance.proxy, op.intent["clone"])

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        proxy = instance.proxy
        clone, uuid = op.intent["clone"], op.intent["uuid"]
        status = proxy.get_status()
        if status == 5:
            ctx.record_intent(live=False)
            ctx.set_phase(gettext_noop("Copying disks"))
            proxy.clone_instance(clone, uuid, on_nvram=lambda path: ctx.record_intent(nvram_copy=path))
            return _clone_made(op, _finish_clone(op, clone, ""))
        if status not in (1, 3):
            raise util.OperationError(CLONE_STATE_REFUSED)
        targets = proxy.live_clone_targets(clone, **_snapshot_free_space())
        ctx.record_intent(live=True, targets=targets)
        ctx.set_phase(gettext_noop("Copying disks"))

        copies = []  # the targets at the paths libvirt gave their volumes
        for t in targets:
            ctx.record_intent(planned=[*op.intent.get("planned", []), {"dev": t["dev"], "path": t["path"]}])
            path = proxy.create_clone_target(t, clone["disk_owner_uid"], clone["disk_owner_gid"])
            ctx.record_intent(created=[*op.intent.get("created", []), {"dev": t["dev"], "path": path}])
            copies.append({**t, "path": path})

        # a completed result libvirt still holds is of an earlier job; after
        # copy_started, one can only be of this job's backup
        proxy.discard_backup_result()
        ctx.record_intent(copy_started=True)
        op.refresh_from_db(fields=["cancel_requested"])
        if op.cancel_requested:
            _delete_created(proxy, op)
            raise Cancelled

        freeze = status == 1 and proxy.is_agent_ready()
        thaw_error = None
        try:
            try:
                if freeze:
                    ctx.record_intent(frozen=True)
                    proxy.fs_freeze()
                proxy.begin_clone_backup(copies)
            finally:
                if freeze:
                    try:
                        proxy.fs_thaw()
                    except libvirtError as err:  # frozen stays recorded: recovery thaws again
                        thaw_error = err
                    else:
                        ctx.record_intent(frozen=False)
        except libvirtError as err:
            # no backup of ours runs: the copy failed (if this read fails, recovery decides)
            if proxy.backup_targets() != {c["path"] for c in copies}:
                ctx.record_intent(copy_result=[False, safe_text(err)])
            raise
        op.refresh_from_db(fields=["cancel_requested"])
        if op.cancel_requested:  # the cancel hook may have run before the backup began
            try:
                self.cancel(op)
            except libvirtError:
                pass  # the hook aborted it, or it ended: its result tells

        while proxy.backup_progress() is not None:
            time.sleep(2)
        result = proxy.backup_result()
        # libvirt's error text, like every stored text, without secrets
        ctx.record_intent(copy_result=[result[0], safe_text(result[1] or "")] if result else None)
        if result is None:
            raise util.OperationError(_("libvirt has no result of the copy"))  # recovery decides
        success, errmsg = result
        if success:
            proxy.define_clone(clone, uuid, {c["dev"]: c["path"] for c in copies})
            thawed = say(THAW_FAILED, error=thaw_error, vm=instance.name) if thaw_error else []
            return _clone_made(op, _finish_clone(op, clone, thawed))
        _delete_created(proxy, op)
        op.refresh_from_db(fields=["cancel_requested"])
        if op.cancel_requested:
            raise Cancelled
        if thaw_error:
            raise util.OperationError(_("The copy failed: %(error)s. The guest's file systems could not be thawed "
                                        "(%(thaw)s); thaw them with: virsh domfsthaw %(vm)s"),
                                      error=errmsg or "", thaw=thaw_error, vm=instance.name)
        raise util.OperationError(errmsg or _("The copy failed"))

    def progress(self, op):
        return _proxy(_instance(op.params["instance"])).backup_progress() if op.intent.get("live") else None

    def cancel(self, op):
        # a shut-off copy, or a live one not started yet (run checks the request first)
        if not op.intent.get("live"):
            return
        proxy = _proxy(_instance(op.params["instance"]))
        created = {c["path"] for c in op.intent.get("created", [])}
        if created and proxy.backup_targets() == created:
            proxy.abort_backup()

    def reconcile(self, op):
        if not op.intent.get("live"):
            disks = [v for k, v in op.intent["clone"].items() if k.startswith("disk-") and v]
            outcome = vm_outcome(op, owner=True, volumes=disks)
            if outcome.state == Operation.SUCCEEDED:
                outcome.result = {**outcome.result, **_recovered_clone(op), "open": _clone_page(op)}
            else:
                _remove_clone_nvram(op)
            return outcome
        proxy = _recovery_proxy(op)
        if proxy is None:
            created = ", ".join(c["path"] for c in op.intent.get("created", []))
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "The VM is no longer on the host the job ran on; check these volumes, then resolve this job: "
                "%(volumes)s"), volumes=created))
        thawed, vm = [], op.resource_label.rpartition("/")[2]
        status = proxy.get_status()
        if op.intent.get("frozen") and status == 1:
            try:
                proxy.fs_thaw()
            except libvirtError as err:
                thawed = say(THAW_FAILED, error=err, vm=vm)
        elif op.intent.get("frozen") and status == 3:  # libvirt thaws no paused guest
            thawed = say(PAUSED_FROZEN, vm=vm)
        outcome = self._live_outcome(proxy, op)
        if thawed and outcome.state == Operation.SUCCEEDED:  # a warning of the clone, as when the job made it
            outcome.result["warning"] = [*outcome.result.get("warning", []), *thawed]
        else:
            outcome.error += thawed
        return outcome

    def _live_outcome(self, proxy, op):
        """The spec's recovery table: a defined clone first, then a volume
        still being created, since it comes before the copy."""
        if _domain(op.intent["compute"], op.intent["uuid"]) is not None:
            return Outcome(Operation.SUCCEEDED, result=_clone_made(op, _recovered_clone(op)))
        created = op.intent.get("created", [])
        paths = [c["path"] for c in created]
        ended = Operation.CANCELLED if op.cancel_requested else Operation.FAILED
        done = {c["dev"] for c in created}
        planned = {p["dev"] for p in op.intent.get("planned", [])}
        for t in op.intent.get("targets", []):
            if t["dev"] not in planned or t["dev"] in done:
                continue
            try:
                proxy.wvm.storagePoolLookupByName(t["pool"]).storageVolLookupByName(t["name"])
            except libvirtError as err:
                if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                    raise
            else:
                paths.append(t["path"])
        volumes = ", ".join(paths)
        if len(paths) > len(created):
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "A volume of the clone was being created; check these volumes, then resolve this job: %(volumes)s"),
                volumes=volumes))
        if not op.intent.get("copy_started"):
            _delete_created(proxy, op)
            return Outcome(ended, error=say(_("The job stopped before the copy started")))
        # recorded only once this job's backup ended or never started
        result = op.intent.get("copy_result")
        if result is None:
            targets = proxy.backup_targets()
            if targets is not None:
                if targets == set(paths):
                    return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still copying the disks"),
                                   progress=proxy.backup_progress())
                return Outcome(Operation.UNCERTAIN, error=say(_(
                    "Another backup runs on the VM; check these volumes, then resolve this job: %(volumes)s"),
                    volumes=volumes))
            result = proxy.backup_result()
        if result is None:
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "libvirt has no result of the copy; check these volumes, then resolve this job: %(volumes)s"),
                volumes=volumes))
        success, errmsg = result
        if not success:
            _delete_created(proxy, op)
            return Outcome(ended, error=say(errmsg or _("The copy failed")))
        try:
            proxy.define_clone(op.intent["clone"], op.intent["uuid"], {c["dev"]: c["path"] for c in created})
        except util.ConnectionFailed:
            raise  # unreachable: recovery waits and retries
        except libvirtError as err:  # it would fail the same way at every retry
            return Outcome(Operation.UNCERTAIN, error=say(_(
                "The disks were copied, but the clone could not be defined: %(error)s; check these volumes, "
                "then resolve this job: %(volumes)s"), error=err, volumes=volumes))
        return Outcome(Operation.SUCCEEDED, result=_clone_made(op, _finish_clone(op, op.intent["clone"], [])))

    def log_entry(self, op, state):
        source = op.resource_label.rpartition("/")[2]
        return _log(op, state, f"clone from {source}", vm=op.intent["name"])



def _cloud_keys(user, data):
    hostname = data.get("cloud_hostname")
    if hostname and not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", hostname):
        raise util.OperationError(_("Use a hostname of up to 63 letters, digits or internal hyphens."))
    choice = data.get("cloud_identity_id")
    if choice == "none":
        return []
    keys = UserSSHKey.objects.filter(user=user).order_by("pk")
    if choice:
        if not re.fullmatch(r"[0-9]{1,18}", choice):
            raise util.OperationError(_("Choose one of your saved SSH keys."))
        keys = keys.filter(pk=int(choice))
    values = list(keys.values_list("keypublic", flat=True))
    if choice and not values:
        raise util.OperationError(_("The selected SSH key is no longer available."))
    return values


def _import_names(data):
    return [data["name"] if i == 0 else f'{data["name"]}-disk{i + 1}'
            for i in range(len(data["devices"]))] if data.get("import_pool") else []


def _check_import(compute, data):
    from storages.models import managed_pool

    dest = data.get("import_pool")
    if not data["images"] and not dest:
        return
    images = data["images"].split(",")
    if not data["images"] or len(images) != len(data["devices"]) or len(set(images)) != len(images):
        raise util.OperationError(_("Select each import volume once and specify its device and bus."))
    if dest and (managed_pool(compute, dest) or any(device != "disk" for device, bus in data["devices"])):
        raise util.OperationError(_("Copy disks only into a VM storage pool."))
    for image, (device, bus) in zip(images, data["devices"]):
        pool, sep, name = image.partition("/")
        if not pool or not sep or not name or not bus or not device:
            raise util.OperationError(_("Choose a pool, volume, device and bus for each imported disk."))
        if device != "cdrom" and (managed_pool(compute, pool) or name.lower().endswith(".iso")):
            raise util.OperationError(_("Backup and installation media cannot be imported as writable disks."))


def _import_paths(conn, compute, data):
    """Resolve the whole selection before making the first copy."""
    paths, writable = [], set()
    for image, (device, bus) in zip(data["images"].split(","), data["devices"], strict=True):
        pool, _sep, name = image.partition("/")
        path = conn.get_volume_path(name, pool)
        if not path or path in paths:
            raise util.OperationError(_("An import volume is missing or selected twice."))
        paths.append(path)
        if device != "cdrom":
            writable.add(path)
    if writable:
        used = writable.intersection(conn.paths_in_use())
        if not used and Compute.objects.exclude(pk=compute.pk).exists():
            used = utils.paths_used_on_other_computes(compute, writable, scanned=[compute.pk])
        if used:
            raise util.OperationError(_("These disks are already in use. Clone the VM instead. %(paths)s"),
                                      paths=", ".join(sorted(used)))
    return paths


def _seed_pool(data):
    """The pool of a new VM's cloud-init seed: the one of its disk."""
    return data.get("import_pool") or data["storage"] or data.get("template_pool") or data["images"].split(",")[0].partition("/")[0]


def _disk_names(data):
    """The new disk's pool and the names the disk may have there: on a block
    pool its VM's name, on a file pool with the suffix of its format."""
    if data.get("import_pool"):
        return data["import_pool"], [base + ext for base in _import_names(data) for ext in ("", ".img", ".qcow", ".qcow2")]
    if not (data["hdd_size"] or data["template"]):
        return None, []  # existing volumes only
    bases = [data["name"], *(name for name, _ in _extra_disks(data))]
    return data["storage"] or data["template_pool"], [base + ext for base in bases for ext in ("", ".img", ".qcow", ".qcow2")]


def _extra_disks(data):
    sizes = data.get("extra_disks", [])
    if sizes and (not data["hdd_size"] or len(sizes) > 15):
        raise util.OperationError(_("Choose up to 15 additional new disks."))
    for number, size in enumerate(sizes, 2):
        if isinstance(size, float) and 0 < size <= 99999999 and (size * 1024).is_integer():
            yield f'{data["name"]}-disk{number}', size
            continue
        if not str(size).isdecimal() or len(str(size)) > 8 or int(size) < 1:
            raise util.OperationError(_("Enter a positive disk size in GiB."))
        yield f'{data["name"]}-disk{number}', int(size)


def _installation_media(conn, data, compute):
    from storages.models import storage_for
    settings = storage_for(compute)
    pool, _sep, name = data["iso"].partition("/")
    if not settings or not settings.media or pool != settings.media:
        raise util.OperationError(_("Choose an ISO from this cluster’s media pool."))
    if (data["add_cdrom"] == "None" or pool not in conn.get_storages(only_actives=True)
            or not name.lower().endswith(".iso") or "/" in name):
        raise util.OperationError(_("Select an ISO image and a CD-ROM bus."))
    storage = conn.get_storage(pool)
    if name not in storage.listVolumes() or util.get_xml_path(storage.XMLDesc(0), "/pool/@type") not in FILE_POOL_TYPES:
        raise util.OperationError(_("Choose an ISO from an active file pool."))
    return conn.get_volume_path(name, pool)


def _check_disk_name(conn, data):
    """A volume already in the pool is not the new disk's, whatever recovery finds."""
    pool, names = _disk_names(data)
    if names:
        storage = conn.get_storage(pool)
        storage.refresh(0)
        if set(names) & set(storage.listVolumes()):
            raise util.OperationError(_("A disk image of that name already exists: check the volumes or choose another VM name"))


def _check_networks(conn, data):
    """Each NIC's network and the filter must be the host's: the VM would
    not start."""
    networks = data["networks"].split(",")
    if "" in networks:
        raise util.OperationError(_("Each network card needs a network"))
    for network in sorted(set(networks) - set(conn.get_networks())):
        raise util.OperationError(_("This host has no network %(name)s"), name=network)
    for name in data.get("nwfilter_list", []):
        if name and name not in conn.get_nwfilters():
            raise util.OperationError(_("This host has no network filter %(name)s"), name=name)
    if data["nwfilter"] and data["nwfilter"] not in conn.get_nwfilters():
        raise util.OperationError(_("This host has no network filter %(name)s"), name=data["nwfilter"])


def _check_macs(conn, data):
    """Two NICs of one MAC on a network reach neither reliably."""
    try:
        macs = {addresses.parse_mac(mac) for mac in utils.nic_macs(data["mac"], data["networks"])}
    except ValueError as err:
        raise util.OperationError(str(err))
    if macs:
        used = set()
        for dom in conn.wvm.listAllDomains():
            used |= addresses.nic_macs(dom.XMLDesc(0))
            if dom.isPersistent():  # a NIC added for the next boot only
                used |= addresses.nic_macs(dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE))
        if used & macs:
            raise util.OperationError(_("MAC address %(mac)s is a NIC's of another VM on this host"),
                                      mac=", ".join(sorted(used & macs)))


def _disk_io(params):
    """The disk I/O of Settings for the new VM's disks, refused with a cache
    libvirt does not take with it, before any disk is made."""
    io_mode = app_settings.INSTANCE_VOLUME_DEFAULT_IO
    if io_mode == "native" and params["cache_mode"] not in ("none", "directsync"):
        raise util.OperationError(_("Disk cache %(cache)s does not go with disk I/O native, which Settings set: "
                                    "choose none or directsync"), cache=params["cache_mode"])
    return io_mode


def _new_disks(params):
    """{storage pool: {name of the disk, without its suffix: bytes}} of the disks that a new VM gets: empty ones, or those of an export."""
    if params.get("source_sizes"):  # those that an export is converted to
        return {params["import_pool"]: dict(zip(_import_names(params), params["source_sizes"]))}
    if not params.get("hdd_size"):
        return {}
    return {params["storage"]: {params["name"]: int(float(params["hdd_size"]) * 2**30), **{name: int(float(size) * 2**30) for name, size in _extra_disks(params)}}}


def refuse_place(compute, params):
    """Refuses a new VM on a host whose redundancy group has no room for it, or that the rule it joins does not let it run on."""
    from computes.models import ApartRule

    spare.refuse_new(compute, params.get("max_memory") or params["memory"], params.get("redundant"), params.get("vcpu") or 0, group=params.get("vm_group") or "")
    if params.get("hdd_size"):
        resource_pool.refuse_disks(compute, {pool: sum(disks.values()) for pool, disks in _new_disks(params).items()})
    rule = ApartRule.objects.filter(pk=params["apart"]).first() if params.get("apart") else None
    if rule and not rule.allows(compute):
        raise util.OperationError(gettext_noop("The rule %(rule)s does not let the VM run on %(host)s"), rule=rule.name, host=compute.name)


def join_rule(vm, params):
    """The new VM is in the rule chosen with its host, if the rule is still its cluster's."""
    from computes.models import ApartRule

    if params.get("apart"):
        rule = ApartRule.objects.select_related("cluster").filter(pk=params["apart"]).first()
        if rule and rule.cluster.contains(vm.compute) and scope_of(rule) == "instances":
            rule.instances.add(vm)


def check_vm_folder(compute, params):
    from computes.models import Cluster

    group = params.get("vm_group")
    if not group:
        return
    cluster = Cluster.objects.filter(datacenter=compute.site_name, customer=compute.customer, name=compute.cluster).first()
    if cluster and str(cluster.pk) == str(params.get("cluster_id")):
        if group in cluster.vm_groups:
            return
        members = [h.pk for h in Compute.objects.prefetch_related("tags") if cluster.contains(h)]
        if Instance.objects.filter(compute_id__in=members, vm_group=group, is_template=False).exists():
            return
    raise util.OperationError(_("The VM group is no longer available on this host."))


@register
class CreateInstance(Kind):
    name = "instance.create"
    label = gettext_noop("Create VM")
    time_limit = 12 * 3600  # a copy cannot be stopped: over time is only noted

    def normalize(self, raw):
        # what the API leaves out means what create_instance did by default
        params = {"template": "", "template_pool": "", "images": "", "firmware": "", "net_model": "virtio", "add_cdrom": "sata",
                  "add_input": "default", "meta_prealloc": False, "hdd_size": 0, "cloud_init": False, "tpm": False,
                  "mac": "", "nwfilter": ""}
        params.update({k: v for k, v in raw.items() if k not in ("submission_key", "create", "csrfmiddlewaretoken")})
        params.update(compute=int(raw["compute"]), devices=[list(d) for d in raw.get("devices", [])])
        if params["firmware"] == "UEFI Secure Boot" and "q35" not in params["machine"]:
            params["machine"] = "q35"  # Secure Boot needs SMM, on q35 only
        return params

    def validate(self, user, params):
        from instances.views import CDROM_BUSES

        if not user.is_superuser:
            from .own_vm import check

            check(user, params)
        data = params
        c = get_object_or_404(Compute, pk=data["compute"])
        c.refuse_new_vms()
        refuse_place(c, params)
        check_vm_folder(c, params)
        conn = wvmCreate(c.hostname, c.login, c.type)
        cdrom_buses = [bus for bus in conn.get_disk_bus_types(data["arch"], data["machine"]) if bus in CDROM_BUSES]
        if data["name"] in conn.get_instances():
            raise util.OperationError(_("A virtual machine with this name already exists"))
        if Instance.objects.filter(name__exact=data["name"]):
            raise util.OperationError(_("There is already a VM of that name"))
        sources = [source for source in ("hdd_size", "template", "images") if data[source]]
        if not sources:
            raise util.OperationError(_("First you need to create or select an image"))
        if len(sources) > 1:
            raise util.OperationError(_("Choose one disk source: a new disk, existing volumes or a template"))
        if data.get("iso"):
            _installation_media(conn, data, c)
        _check_import(c, data)
        creation_hostdevs(conn, data["name"], data.get("host_devices"))
        _check_disk_name(conn, data)
        if data["cache_mode"] not in conn.get_cache_modes():
            raise util.OperationError(_("Invalid cache mode"))
        _disk_io(data)
        caches = data.get("extra_cache_list", [])
        if caches and len(caches) != len(data.get("extra_disks", [])):
            raise util.OperationError(_("Invalid cache mode"))
        image_caches = data.get("image_cache_list", [])
        if image_caches and (not data["images"] or len(image_caches) != len(data["images"].split(","))):
            raise util.OperationError(_("Invalid cache mode"))
        for cache in caches + image_caches:
            if cache not in conn.get_cache_modes():
                raise util.OperationError(_("Invalid cache mode"))
            _disk_io({"cache_mode": cache})
        for field in ("net_model_list", "nwfilter_list"):
            if field in data and len(data[field]) != len(data["networks"].split(",")):
                raise util.OperationError(_("Each network card needs a network"))
        for model in data.get("net_model_list", []):
            if model not in conn.get_network_models(data["arch"]):
                raise util.OperationError(_("A %(arch)s VM cannot have a %(model)s network card"),
                                          arch=data["arch"], model=model)
        if data["vcpu_mode"] not in cpu_choices(conn.get_dom_capabilities(data["arch"], data["machine"])):
            raise util.OperationError(_("This host offers no CPU mode or model %(mode)s"), mode=data["vcpu_mode"])
        if data["net_model"] and data["net_model"] not in conn.get_network_models(data["arch"]):
            raise util.OperationError(_("A %(arch)s VM cannot have a %(model)s network card"), arch=data["arch"], model=data["net_model"])
        if data["add_cdrom"] != "None" and data["add_cdrom"] not in cdrom_buses:
            raise util.OperationError(_("A CD-ROM cannot use the %(bus)s bus"), bus=data["add_cdrom"])
        if data["cloud_init"]:
            _cloud_keys(user, data)
            chosen(data)
            if data["add_cdrom"] == "None":
                raise util.OperationError(_("The cloud-init seed is read from a CD-ROM: choose its bus"))
            pool = conn.get_storage(_seed_pool(data))
            if util.get_xml_path(pool.XMLDesc(0), "/pool/@type") not in FILE_POOL_TYPES:
                raise util.OperationError(_("The cloud-init seed needs a directory storage pool for the disk"))
        _check_macs(conn, data)
        _check_networks(conn, data)
        if data["firmware"] and data["firmware"] not in conn.get_firmwares(data["arch"], data["machine"]):
            raise util.OperationError(_("This host offers no firmware %(firmware)s"), firmware=data["firmware"])
        if data["tpm"] and not conn.get_tpm_model(data["arch"], data["machine"]):
            raise util.OperationError(_("This host offers no TPM 2.0: install swtpm on it"))

    def plan(self, user, params):
        compute = Compute.objects.get(pk=params["compute"])
        keys = vm_claims(compute, params["name"])
        if params.get("iso"):
            pool, _, name = params["iso"].partition("/")
            keys[claims.volume_key(compute.pk, pool, name)] = Claim.SHARED
        for base in _import_names(params)[1:]:
            keys[claims.name_key(base)] = Claim.EXCLUSIVE
        for base, _ in _extra_disks(params):
            keys[claims.name_key(base)] = Claim.EXCLUSIVE
        # the volumes it is made from: not while a download writes them; a writable one
        # exclusive, as an attach holds it, a template or an image in a CD-ROM shared
        if params["template"]:
            keys[claims.volume_key(compute.pk, params["template_pool"], params["template"])] = Claim.SHARED
        for image, (device, _bus) in zip(filter(None, params["images"].split(",")), params["devices"]):
            pool, _sep, name = image.partition("/")
            key = claims.volume_key(compute.pk, pool, name)
            if keys.get(key) != Claim.EXCLUSIVE:  # one given twice keeps its writable claim
                keys[key] = Claim.SHARED if device == "cdrom" else Claim.EXCLUSIVE
        intent = {"compute": compute.pk, "uuid": str(uuid4()), "name": params["name"], "takes": [int(params.get("max_memory") or params["memory"]) << 10, int(params.get("vcpu") or 0)], "disks": _new_disks(params)}
        if not user.is_superuser:  # it counts in the quotas until its VM is recorded; no other increase is let in meanwhile
            from .own_vm import quota_of

            intent["quota"] = quota_of(params)
            keys.update(dict.fromkeys(claims.quota_keys(user), Claim.EXCLUSIVE))
        return Plan(claims=keys, resource=claims.compute_key(compute.pk),
                    label=f"{compute.name}/{params['name']}", intent=intent)

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active:
            raise PermissionDenied
        if not op.user.is_superuser:  # their access again; the quota was taken when the job was admitted
            from .own_vm import check

            check(op.user, op.params, quota=False)
        # a VM found on a host since the job was queued may have taken the name
        if Instance.objects.filter(name__exact=op.params["name"]).exists():
            raise util.OperationError(_("There is already a VM of that name"))
        c = Compute.objects.get(pk=op.params["compute"])
        check_vm_folder(c, op.params)
        c.refuse_new_vms()  # put in maintenance since the job was queued
        with resource_pool.of_job(op):
            refuse_place(c, op.params)
        conn = wvmCreate(c.hostname, c.login, c.type)
        if op.params["name"] in conn.get_instances():
            raise util.OperationError(_("A virtual machine with this name already exists"))
        if op.params.get("iso"):
            _installation_media(conn, op.params, c)
        _check_import(c, op.params)
        _check_disk_name(conn, op.params)
        _check_macs(conn, op.params)
        _check_networks(conn, op.params)  # one deleted since the job was queued

    def run(self, op, ctx):
        data = op.params
        io_mode = _disk_io(data)  # Settings may have changed since the job was asked for
        for cache in data.get("extra_cache_list", []) + data.get("image_cache_list", []):
            _disk_io({"cache_mode": cache})
        c = Compute.objects.get(pk=data["compute"])
        conn = wvmCreate(c.hostname, c.login, c.type)
        meta_prealloc = bool(data["meta_prealloc"])
        default_bus = app_settings.INSTANCE_VOLUME_DEFAULT_BUS
        default_disk_format = app_settings.INSTANCE_VOLUME_DEFAULT_FORMAT
        default_disk_owner_uid = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_UID)
        default_disk_owner_gid = int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_GID)

        def volume(path, device="disk", bus=default_bus):
            return {
                "path": path,
                "type": conn.get_volume_format_type(path),
                "device": device,
                "bus": bus,
                "scsi_model": app_settings.INSTANCE_VOLUME_DEFAULT_SCSI_CONTROLLER if bus == "scsi" else None,
                "cache_mode": data["cache_mode"],
                "discard_mode": app_settings.INSTANCE_VOLUME_DEFAULT_DISCARD,
                "detect_zeroes_mode": app_settings.INSTANCE_VOLUME_DEFAULT_DETECT_ZEROES,
                "io_mode": io_mode,
            }

        ctx.record_intent()
        ctx.set_phase(gettext_noop("Copying disks"))
        created = []  # volumes this job allocated
        volume_list = []
        try:
            if data["hdd_size"]:
                path = conn.create_volume(data["storage"], data["name"], data["hdd_size"], default_disk_format,
                                          meta_prealloc, default_disk_owner_uid, default_disk_owner_gid)
                created.append(path)
                volume_list.append(volume(path))
                for base, size in _extra_disks(data):
                    path = conn.create_volume(data["storage"], base, size, default_disk_format,
                                              meta_prealloc, default_disk_owner_uid, default_disk_owner_gid)
                    created.append(path)
                    disk = volume(path)
                    if data.get("extra_cache_list"):
                        disk["cache_mode"] = data["extra_cache_list"][len(volume_list) - 1]
                    volume_list.append(disk)
            elif data["template"]:
                path = conn.clone_from_template(data["name"], conn.get_volume_path(data["template"], data["template_pool"]), data["storage"],
                                                meta_prealloc, default_disk_owner_uid, default_disk_owner_gid)
                created.append(path)
                volume_list.append(volume(path))
            else:
                paths = _import_paths(conn, c, data)
                names = _import_names(data)
                for index, (path, (device, bus)) in enumerate(zip(paths, data["devices"])):
                    if names:
                        path = conn.clone_from_template(names[index], path, data["import_pool"], False,
                                                        default_disk_owner_uid, default_disk_owner_gid)
                        created.append(path)
                    disk = volume(path, device, bus)
                    if data.get("image_cache_list"):
                        disk["cache_mode"] = data["image_cache_list"][len(volume_list)]
                    volume_list.append(disk)

            if data.get("iso"):
                volume_list.append(volume(_installation_media(conn, data, c), "cdrom", data["add_cdrom"]))
            if data["cloud_init"]:
                ctx.set_phase(gettext_noop("Writing the cloud-init seed"))
                keys = _cloud_keys(op.user, data)
                hostname = data.get("cloud_hostname") or data["name"]
                if recipe := chosen(data):
                    user_data = cloud_data(recipe, keys, data["name"], hostname)
                    ctx.record_intent(cloud_template=recipe.name)
                else:
                    user_data = render_to_string("user_data", {"instance_keys": keys})
                seed = conn.create_seed(_seed_pool(data), op.intent["uuid"], hostname, user_data)
                created.append(seed)
                volume_list.append(volume(seed, "cdrom", data["add_cdrom"]))

            ctx.set_phase(gettext_noop("Defining the VM"))
            conn.create_instance(
                name=data["name"],
                memory=data["memory"],
                max_memory=data.get("max_memory"),
                guest_profile=data.get("guest_profile", ""),
                vcpu=data["vcpu"],
                vcpu_mode=data["vcpu_mode"],
                uuid=op.intent["uuid"],
                arch=data["arch"],
                machine=data["machine"],
                firmware=data["firmware"],
                volumes=volume_list,
                networks=data["networks"],
                virtio=data["virtio"],
                listener_addr=data["listener_addr"],
                nwfilter=data.get("nwfilter_list", data["nwfilter"]),
                net_model=data.get("net_model_list", "virtio" if data["net_model"] == "default" else data["net_model"]),
                video=data["video"],
                console_pass="random",  # without one, anyone reaching the VNC port is in
                mac=data["mac"],
                qemu_ga=data["qemu_ga"],
                hostdevs=creation_hostdevs(conn, data["name"], data.get("host_devices")),
                add_cdrom=data["add_cdrom"],
                add_input=data["add_input"],
                tpm_model=conn.get_tpm_model(data["arch"], data["machine"]) if data["tpm"] else None,
                panic_model=conn.get_panic_model(data["arch"], data["machine"]),
            )
        except Exception as err:
            # a definition whose answer was lost may have gone through: then, or
            # when the host cannot tell, the volumes stay and recovery decides
            try:
                conn.wvm.lookupByUUIDString(op.intent["uuid"])
                defined = True
            except libvirtError as lookup:
                defined = lookup.get_error_code() != VIR_ERR_NO_DOMAIN
            if defined:
                raise
            # the VM is not defined: its new volumes go
            leftovers = []
            for path in created:
                try:
                    conn.delete_volume(path)
                except libvirtError:
                    leftovers.append(path)
            if leftovers and not isinstance(err, REPORTED):  # a fault of the panel is not shown as it is
                raise util.OperationError(_("The panel failed unexpectedly; its log has the details. "
                                            "Remove these volumes by hand: %(volumes)s"),
                                          volumes=", ".join(leftovers)) from err
            if leftovers:
                raise util.OperationError(_("%(error)s. Remove these volumes by hand: %(volumes)s"),
                                          error=err, volumes=", ".join(leftovers)) from err
            raise
        vm = record_vm(op, owner="quota" in op.intent)
        if op.intent.get("cloud_template"):  # what it was set up with, in its settings
            VMProfile.objects.update_or_create(instance=vm, defaults={"cloud": user_data})
        return {}

    def reconcile(self, op):
        data = op.params
        pool, names = _disk_names(data)
        pools = {pool} if names else set()
        if data.get("cloud_init"):
            names.append(f"cidata-{op.intent['uuid']}.iso")
            pools.add(_seed_pool(data))
        return vm_outcome(op, owner="quota" in op.intent, volumes=names, pools=sorted(pools))

    def log_entry(self, op, state):
        group = op.params.get("vm_group")
        return _log(op, state, f"create in {group}" if group else "create")


MIGRATE_OPTIONS = ("live", "unsafe", "offline", "autoconverge", "compress", "delete_source", "running_only")


def migration_target(instance, target_pk):
    """The destination; refused when the VM is already there, also under
    another record of its host, it is in maintenance, or it cannot be
    reached."""
    target = Compute.objects.get(pk=target_pk)
    if target.pk == instance.compute_id:
        raise util.OperationError(_("The VM is already on %(compute)s"), compute=target.name)
    target.refuse_new_vms()
    if not target.status:
        raise util.OperationError(_("%(compute)s is not reachable"), compute=target.name)
    if target.proxy.host_uuid() == instance.proxy.host_uuid():
        raise util.OperationError(_("%(compute)s is the VM's own host under another name"), compute=target.name)
    return target


def _connect(compute_pk):
    c = Compute.objects.get(pk=compute_pk)
    return wvmConnect(c.hostname, c.login, c.type)


def _domain(compute_pk, uuid):
    """The VM on the compute, or None when it has none there."""
    try:
        return _connect(compute_pk).wvm.lookupByUUIDString(uuid)
    except libvirtError as err:
        if err.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise  # unreachable: recovery waits and retries
        return None


def _shut_off_again(op, dom):
    """A shut-off VM the migration started paused, left running by a job that stopped."""
    if op.intent.get("shut_off") and dom.isActive():
        dom.destroy()


def _remove_copies(op):
    """The disk copies a migration that stopped made on the destination,
    which has no VM of it: they would take the space and refuse the next
    try (a copy never replaces a file). One that cannot go is logged."""
    if not op.intent.get("copies"):
        return
    target = Compute.objects.get(pk=op.params["target"])
    dest = wvmInstances(target.hostname, target.login, target.type)
    try:
        copies = [{"pool": dest.wvm.storagePoolLookupByName(c["pool"]), "dest": c["dest"]} for c in op.intent["copies"]]
        dest.remove_partial_copies(op.intent["uuid"], copies, util.OperationError("the migration stopped"))
    except (libvirtError, util.OperationError) as err:
        source, _sep, name = op.resource_label.rpartition("/")
        write(op.username, source, name, f"VM {name}: remove the partial disk copies on {target.name}: "
              f"{safe_text(err)}", False, op.client_ip, op.intent["uuid"])


def _moved(op, dest):
    """What migrate_instance does once libvirt moved the VM, for a job that
    stopped before it: autostart is per host, and the source keeps the
    NVRAM file. The job's result, with a warning for a step that failed."""
    notes = []
    source, _sep, name = op.resource_label.rpartition("/")
    target = Compute.objects.get(pk=op.params["target"]).name

    def failed(action, err):  # as migrate_instance logs its later steps
        write(op.username, source, name, f"VM {name}: {action}: {safe_text(err)}", False, op.client_ip, op.intent["uuid"])

    if op.intent.get("autostart"):
        try:
            dest.setAutostart(1)
        except libvirtError as err:
            notes += say(_("The VM migrated, but autostart could not be set on the destination: %(error)s"),
                         error=err)
            failed(f"restore autostart on {target}", err)
    if nvram := op.intent.get("nvram"):
        try:
            _connect(op.intent["compute"]).remove_nvram(nvram, _connect(op.params["target"]))
        except libvirtError as err:
            notes += say(_("The VM migrated, but its NVRAM file stays on the source: %(error)s"), error=err)
            failed(f"remove NVRAM file {nvram} on the source", err)
    return {"warning": notes} if notes else {}


@register
class MigrateInstance(Kind):
    name = "instance.migrate"
    label = gettext_noop("Migrate VM")
    cancellable = True  # libvirt aborts a migration; the VM keeps running on the source
    progress_bytes = True  # libvirt job data processed/total

    def normalize(self, raw):
        # disk_pools: {target: pool of the destination} of the disks to copy there
        # source: the host a bulk migration takes the VM from; one that left it since is refused
        return {"instance": int(raw["instance"]), "target": int(raw["target"]),
                "source": int(raw["source"]) if raw.get("source") else None,
                "disk_pools": {str(k): str(v) for k, v in (raw.get("disk_pools") or {}).items() if v},
                **{k: bool(raw.get(k)) for k in MIGRATE_OPTIONS}}

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        instance = require_idle(_instance(params["instance"]))
        target = migration_target(instance, params["target"])
        if params["live"]:
            instance.compute.require_live_peer(target)
        spare.refuse_move(instance, target)

    def plan(self, user, params):
        instance = _instance(params["instance"])
        if params["source"] not in (None, instance.compute_id):
            raise util.OperationError(MOVED)
        target = Compute.objects.get(pk=params["target"])
        keys = vm_claims(target, instance.name)
        # migrations share the hosts' VM sets, so a host's VMs migrate several at once;
        # creates, clones, deletes and the VM list reconcile still wait for them
        keys.update({claims.reconcile_key(params["target"]): Claim.SHARED,
                     claims.compute_key(instance.compute_id): Claim.SHARED,
                     claims.reconcile_key(instance.compute_id): Claim.SHARED,
                     claims.instance_key(instance.uuid): Claim.EXCLUSIVE})
        if params["disk_pools"]:
            # a copy takes its file's name in the chosen pool; the source file may go
            for disk in instance.proxy.get_disk_devices():
                if pool := params["disk_pools"].get(disk["dev"]):
                    keys[claims.volume_key(params["target"], pool, os.path.basename(disk["path"]))] = Claim.EXCLUSIVE
                    if disk["storage"]:
                        keys[claims.volume_key(instance.compute_id, disk["storage"], disk["image"])] = Claim.EXCLUSIVE
        return Plan(claims=keys, resource=claims.instance_key(instance.uuid),
                    label=f"{instance.compute.name}/{instance.name}",
                    # the hosts' names as they were: one may be renamed or deleted later (operations.views.migration_route)
                    intent={"compute": instance.compute_id, "uuid": instance.uuid,
                            "source_name": instance.compute.name, "target_name": target.name})

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active or not op.user.is_superuser:
            raise PermissionDenied
        instance = _instance(op.params["instance"])
        if instance.compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)
        target = migration_target(instance, op.params["target"])
        if op.params["live"]:
            instance.compute.require_live_peer(target)
        spare.refuse_move(instance, target)

    def run(self, op, ctx):
        p = op.params
        instance = _instance(p["instance"])
        # a shut-off VM may migrate started paused (migrate_running): recovery shuts it off again;
        # it also does what migrate_instance does after the move (_moved)
        proxy = instance.proxy
        ctx.record_intent(shut_off=proxy.get_status() == 5, autostart=proxy.get_autostart(), nvram=proxy.get_nvram())
        ctx.set_phase(gettext_noop("Migrating the VM"))
        try:
            utils.migrate_instance(Compute.objects.get(pk=p["target"]), instance, op.user,
                                   disk_pools=p["disk_pools"], ip=op.client_ip,
                                   on_moved=lambda: ctx.record_intent(outcome_logged=True),
                                   on_copy=lambda copies: ctx.record_intent(copies=copies),
                                   **{k: p[k] for k in MIGRATE_OPTIONS})
        except Exception as err:
            # migrate_instance wrote the error's Logs row; recovery reads where the VM is,
            # also after a cancel: a migration may end with an error and the VM moved
            ctx.record_intent(failure_logged=True)
            if not isinstance(err, libvirtError):
                raise
            # a superuser's job: libvirt's words, which a host the source cannot
            # reach for the migration would hide behind "cannot be reached";
            # ours keep their text and values
            if isinstance(err, util.OperationError):
                raise
            raise util.OperationError(str(err)) from err
        return {}

    def log_entry(self, op, state):
        """A row for an end migrate_instance did not log: refused before it
        ran, cancelled while queued, or ended by recovery other than the
        failure migrate_instance logged."""
        if op.intent.get("outcome_logged") or (op.intent.get("failure_logged") and state == Operation.FAILED):
            return None
        target = Compute.objects.filter(pk=op.params["target"]).values_list("name", flat=True).first()
        return _log(op, state, f"migrate to {target}")

    def progress(self, op):
        info = _proxy(_instance(op.params["instance"])).instance.jobInfo()
        return (info[4], info[3]) if info[3] else None

    def cancel(self, op):
        dom = _proxy(_instance(op.params["instance"])).instance
        # the worker sends a cancel once: one that comes before libvirt began
        # the migration waits for it, or for the job to end without it. The job is
        # asked for last: once it ended, a migration libvirt runs is another job's
        while _active(op) and not _libvirt_busy(dom):
            time.sleep(1)
        if _active(op):
            # an error (the migration ended meanwhile) goes to the worker log
            dom.abortJob()

    def reconcile(self, op):
        source = _domain(op.intent["compute"], op.intent["uuid"])
        dest = _domain(op.params["target"], op.intent["uuid"])
        if source is not None and _libvirt_busy(source):
            return Outcome(Operation.RUNNING, phase=gettext_noop("libvirt is still migrating the VM"))
        if source is None and dest is not None:
            instance = Instance.objects.filter(pk=op.params["instance"], compute_id=op.intent["compute"]).first()
            if instance is not None:  # the job stopped before it moved the record
                utils.record_migration(instance, Compute.objects.get(pk=op.params["target"]))
            _shut_off_again(op, dest)
            return Outcome(Operation.SUCCEEDED, result=_moved(op, dest))
        if source is not None and dest is None:
            _shut_off_again(op, source)
            _remove_copies(op)
            if op.cancel_requested:
                return Outcome(Operation.CANCELLED)
            return Outcome(Operation.FAILED, error=say(_("The VM stayed on the source host")))
        return Outcome(Operation.UNCERTAIN, error=say(_(
            "The VM is on both hosts or on neither; check them, then resolve this job.")))


DISK_DEV = re.compile(r"[a-z][a-z0-9]*")


def _movable(user, params, *, submitting=False):
    """The disk move's VM, for a superuser, and its plan (disk_move_plan)."""
    if user is None or not user.is_active or not user.is_superuser:
        raise PermissionDenied
    instance = _instance(params["instance"])
    if submitting:
        require_idle(instance)
    return instance, _proxy(instance).disk_move_plan(params["dev"], params["pool"])


@register
class MoveDisk(Kind):
    """A disk of a VM to another storage pool of its host (disk_move_plan)."""

    name = "disk.move"
    label = gettext_noop("Move disk")
    cancellable = True  # a block copy is aborted; a shut-off VM's volume copy runs to its end
    progress_bytes = True  # libvirt block job cur/end

    def normalize(self, raw):
        dev = str(raw.get("dev", ""))
        if not DISK_DEV.fullmatch(dev):
            raise util.OperationError(_("Choose a disk of the VM"))
        return {"instance": int(raw["instance"]), "dev": dev, "pool": str(raw.get("pool", ""))}

    def validate(self, user, params):
        _movable(user, params, submitting=True)

    def plan(self, user, params):
        instance, move = _movable(user, params, submitting=True)
        plan = _vm_plan(params)
        held = [(params["pool"], os.path.basename(move["dest"]))]
        if move["volume"] is not None:
            held.append((move["volume"].storagePoolLookupByVolume().name(), os.path.basename(move["path"])))
        for pool, name in held:
            plan.claims[claims.volume_key(instance.compute_id, pool, name)] = Claim.EXCLUSIVE
        return plan

    def precheck(self, op, ctx):
        instance, _move = _movable(op.user, op.params)
        if instance.compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        instance, move = _movable(op.user, op.params)
        proxy = _proxy(instance)
        ctx.record_intent(path=move["path"], named=move["named"], dest=move["dest"])
        ctx.set_phase(gettext_noop("Copying the disk"))
        try:
            proxy.move_disk(move)
        except libvirtError:
            op.refresh_from_db(fields=["cancel_requested"])
            # cancelled only when the copy stopped and the VM kept its file
            if op.cancel_requested and proxy.disk_named(move["dev"]) == {move["named"]} \
                    and not (move["running"] and proxy.instance.blockJobInfo(move["dev"], 0)):
                raise Cancelled from None
            raise
        # the move stands: a source file that cannot go is only left behind
        try:
            if move["volume"] is not None and not utils.used_anywhere(move["path"]):
                move["volume"].delete(0)
                return {"left_behind": []}
        except libvirtError:
            pass
        return {"left_behind": [move["path"]]}

    def progress(self, op):
        info = _proxy(_instance(op.params["instance"])).instance.blockJobInfo(op.params["dev"], 0)
        return (info["cur"], info["end"]) if info else None

    def cancel(self, op):
        dom = _proxy(_instance(op.params["instance"])).instance
        # the worker sends a cancel once: one before the copy began waits for it.
        # The job is asked for last: once it ended, a copy libvirt runs is another job's
        while _active(op) and dom.isActive() and not dom.blockJobInfo(op.params["dev"], 0):
            time.sleep(1)
        if _active(op) and dom.isActive():
            dom.blockJobAbort(op.params["dev"], 0)

    def reconcile(self, op):
        proxy = _recovery_proxy(op)
        if proxy is None:
            return Outcome(Operation.UNCERTAIN, error=say(GONE))
        dev, path, dest = op.params["dev"], op.intent.get("path"), op.intent.get("dest")
        dom = proxy.instance
        # a copy no worker waits for mirrors forever: it ends here
        if dest and dom.isActive() and dom.blockJobInfo(dev, 0):
            mirror = etree.fromstring(dom.XMLDesc(0)).xpath(f"devices/disk[target/@dev='{dev}']/mirror/source/@file")
            if mirror != [dest]:
                return Outcome(Operation.UNCERTAIN, error=say(_("Another block job runs on %(dev)s; check the VM"), dev=dev))
            dom.blockJobAbort(dev, 0)
        named = proxy.disk_named(dev)
        if named == {dest}:
            return Outcome(Operation.SUCCEEDED, result={"left_behind": [path]})
        if named == {op.intent.get("named", path)}:
            return Outcome(Operation.FAILED, error=say(_("The disk stayed in %(path)s; remove %(dest)s if it is there"),
                                                       path=path, dest=dest))
        return Outcome(Operation.UNCERTAIN, error=say(_("The definitions of %(dev)s name %(paths)s; check the VM"),
                                                      dev=dev, paths=", ".join(sorted(map(str, named)))))

    def log_entry(self, op, state):
        return _log(op, state, f"move disk {op.params['dev']} to pool {op.params['pool']}")


DISK_KEPT_BELOW = _("Disk %(path)s was kept: a disk file that stays needs it")
DISK_NOT_DELETED = _("The VM is removed, but disk %(path)s was not deleted: %(err)s")
DISK_SHARED = _("Disk %(path)s is used by another VM and was kept")


def _deletable(user, pk):
    """The delete view's rule: the VM's delete right."""
    from instances.views import get_instance

    if user is None or not user.is_active:
        raise PermissionDenied
    return get_instance(user, pk, perm_type="delete")


def _removed(op, recovering=False):
    """What follows the undefine: the VM's record, then the disk files the job
    chose before it stopped the VM; the job's result. Each disk has its own
    Logs row; a file that stays keeps the files below it, which it needs. In
    recovery a file already gone was deleted before the worker stopped."""
    Instance.objects.filter(compute_id=op.intent["compute"], uuid=op.intent["uuid"]).delete()
    compute = Compute.objects.get(pk=op.intent["compute"])
    conn = wvmConnect(compute.hostname, compute.login, compute.type)
    notes, kept = [], set()
    for path in op.intent["to_delete"]:
        if path in kept:
            notes += say(DISK_KEPT_BELOW, path=path)
            continue
        try:
            conn.get_volume_by_path(path).delete(0)
        except util.ConnectionFailed:
            raise  # unreachable: recovery waits and retries
        except libvirtError as err:
            if recovering and err.get_error_code() == VIR_ERR_NO_STORAGE_VOL:
                continue
            notes += say(DISK_NOT_DELETED, path=path, err=err)
            write(op.username, compute.name, op.intent["name"], f"VM {op.intent['name']}: delete volume {path}: "
                  f"{safe_text(err)}", False, op.client_ip, op.intent["uuid"])
            try:
                while (path := conn.backing_path(path)) and path not in kept:
                    kept.add(path)
            except libvirtError:
                kept.update(op.intent["to_delete"])  # the files it needs are unknown: none of the rest goes
        else:
            write(op.username, compute.name, op.intent["name"], f"VM {op.intent['name']}: delete volume {path}",
                  True, op.client_ip, op.intent["uuid"])
    for path in op.intent["shared"]:
        notes += say(DISK_SHARED, path=path)
    return {"open": reverse("instances:index"), **({"warning": notes} if notes else {})}


@register
class RenameInstance(Kind):
    name = "instance.rename"
    label = gettext_noop("Rename VM")

    def normalize(self, raw):
        name = raw.get("name", "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,63}", name):
            raise util.OperationError(_("Choose a valid VM name of up to 64 characters."))
        return {"instance": int(raw["instance"]), "name": name}

    def validate(self, user, params):
        from instances.views import get_instance

        if not user or not user.is_active or not user.is_superuser:
            raise PermissionDenied
        vm = unprotected(get_instance(user, params["instance"], perm_type="change"))
        if vm.is_template or not vm.uuid:
            raise PermissionDenied
        if Instance.objects.filter(name=params["name"]).exists():
            raise util.OperationError(_("A virtual machine with this name already exists"))
        return vm

    def plan(self, user, params):
        vm = _instance(params["instance"])
        plan = _vm_plan(params)
        plan.claims.update(vm_claims(vm.compute, params["name"]))
        plan.claims[claims.name_key(vm.name)] = Claim.EXCLUSIVE
        plan.intent["name"] = vm.name
        return plan

    def precheck(self, op, ctx):
        vm = self.validate(op.user, op.params)
        if (vm.compute_id, vm.uuid, vm.name) != tuple(op.intent[k] for k in ("compute", "uuid", "name")):
            raise util.OperationError(_("The VM changed after the rename was queued."))

    def run(self, op, ctx):
        dom = _domain(op.intent["compute"], op.intent["uuid"])
        if not dom or dom.name() != op.intent["name"] or dom.isActive() or dom.hasManagedSaveImage(0):
            raise util.OperationError(_("Rename requires a powered-off VM without a saved state."))
        ctx.set_phase(_("Renaming VM"))
        dom.rename(op.params["name"], 0)
        return self.record(op)

    def record(self, op):
        Instance.objects.filter(pk=op.params["instance"], compute_id=op.intent["compute"],
                                uuid=op.intent["uuid"]).update(name=op.params["name"])
        return {"name": op.params["name"]}

    def reconcile(self, op):
        dom = _domain(op.intent["compute"], op.intent["uuid"])
        if dom and dom.name() == op.params["name"]:
            return Outcome(Operation.SUCCEEDED, result=self.record(op))
        return Outcome(Operation.FAILED, error=say(_("The new VM name could not be confirmed.")))

    def log_entry(self, op, state):
        return _log(op, state, f"rename to {op.params['name']}")


@register
class DeleteInstance(Kind):
    """Undefine the VM, then remove its record and the disk files chosen
    before it was stopped. Recovery finishes a delete libvirt has done."""

    name = "instance.delete"
    label = gettext_noop("Delete VM")

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "delete_disk": bool(raw.get("delete_disk")),
                "delete_nvram": bool(raw.get("delete_nvram")),
                **({"keep_days": min(max(int(raw["keep_days"]), 1), 30)} if raw.get("keep_days") else {}),
                **({key: raw[key] for key in ("disk_review", "selected_disk")} if "disk_review" in raw else {})}

    def validate(self, user, params):
        unprotected(_deletable(user, params["instance"]))

    def plan(self, user, params):
        instance = _instance(params["instance"])
        # the whole compute: a file to delete must not be attached by another VM meanwhile
        return Plan(claims={claims.compute_key(instance.compute_id): Claim.EXCLUSIVE,
                            claims.instance_key(instance.uuid): Claim.EXCLUSIVE},
                    resource=claims.instance_key(instance.uuid), label=f"{instance.compute.name}/{instance.name}",
                    intent={"compute": instance.compute_id, "uuid": instance.uuid, "name": instance.name})

    def precheck(self, op, ctx):
        if unprotected(_deletable(op.user, op.params["instance"])).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        proxy = _proxy(instance)
        to_delete, shared = [], []
        if op.params["delete_disk"]:
            # known before the VM is stopped: a host that cannot be checked stops nothing
            def keep_unchecked(disks, files):
                choices = utils.deletion_disks(disks)
                selected = set(op.params["selected_disk"])
                if sorted(choices) != op.params["disk_review"] or not selected.issubset(choices):
                    raise util.OperationError(gettext_noop("The VM disks changed. Review the disk list again."))
                if selected == choices.keys():
                    return set()
                # Partial removal keeps snapshot files, seeds and all unselected chains.
                return set(files) - {choices[key]["path"] for key in selected}

            to_delete, shared = proxy.split_disk_paths_by_use(
                lambda own: utils.paths_used_on_other_computes(instance.compute, own),
                **({"retain": keep_unchecked} if "disk_review" in op.params else {}))
        ctx.record_intent(to_delete=to_delete, shared=shared)
        ctx.set_phase(gettext_noop("Deleting the VM"))
        # paused and other active states stop too, or the VM runs on as a transient domain
        if proxy.instance.isActive():
            proxy.force_shutdown()
        binned = "keep_days" in op.params and wastebasket.put(op, instance, proxy, to_delete)
        # snapshot metadata goes with the domain; internal snapshot data stays in kept disk images
        flags = (VIR_DOMAIN_UNDEFINE_MANAGED_SAVE | VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA
                 | VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA)  # backup checkpoints go with the VM
        if "keep_days" in op.params:
            proxy.delete(flags | VIR_DOMAIN_UNDEFINE_KEEP_NVRAM | binned)
            return wastebasket.went(op)
        flags |= VIR_DOMAIN_UNDEFINE_NVRAM if op.params["delete_nvram"] else VIR_DOMAIN_UNDEFINE_KEEP_NVRAM
        proxy.delete(flags)
        return _removed(op)

    def reconcile(self, op):
        if _domain(op.intent["compute"], op.intent["uuid"]) is not None:
            BinnedVM.objects.filter(compute=op.intent["compute"], uuid=op.intent["uuid"], ready=False).delete()
            return Outcome(Operation.FAILED, error=say(_("The VM was not deleted; it may have been shut off")))
        if "keep_days" in op.params:
            return Outcome(Operation.SUCCEEDED, result=wastebasket.went(op))
        return Outcome(Operation.SUCCEEDED, result=_removed(op, recovering=True))

    def log_entry(self, op, state):
        return _log(op, state, f"delete, kept for {op.params['keep_days']} days" if "keep_days" in op.params else "delete")


# the power actions the VM list's chosen VMs take, by the name its form sends: their job kind
POWER = {"start": "instance.start", "shutdown": "instance.shutdown", "force_off": "instance.force_off"}


def _powerable(user, pk):
    """The page's rule (_power_instance): an owner or a superuser, and not a VM an administrator paused."""
    from instances.views import _power_instance

    if user is None or not user.is_active:
        raise PermissionDenied
    try:
        return _power_instance(user, pk)
    except Http404:  # gone, or no longer the user's
        raise PermissionDenied from None


class _Power(Kind):
    """Starts, shuts down or forces off one VM chosen on the VM list: a job of
    its own, so each VM is held, checked when it runs, scheduled and recovered
    on its own, and has its own log row. A kind for each action, which its
    label names on the Jobs page."""

    action = ""  # its log row's words

    def normalize(self, raw):
        return {"instance": int(raw["instance"])}

    def validate(self, user, params):
        # the owner only: whether an administrator paused it is read by the worker, not in the request
        from instances.views import get_instance

        get_instance(user, params["instance"], perm_type="power")

    def plan(self, user, params):
        return _vm_plan(params)

    asks = gettext_noop("Waiting for the host to do it")  # the step that is the host's own

    def precheck(self, op, ctx):
        if _powerable(op.user, op.params["instance"]).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def check(self, instance):
        """Refuses, before anything changes, a VM the action does not apply to."""
        raise NotImplementedError

    def power(self, proxy):
        raise NotImplementedError

    def done(self, dom):
        """Whether the VM, its domain or None when its host has none, is as the action leaves it, for recovery."""
        raise NotImplementedError

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        ctx.set_phase(gettext_noop("Checking the VM and its host"))
        self.check(instance)
        ctx.record_intent(powering=True)  # libvirt is asked from here: recovery reads what it did
        ctx.set_phase(self.asks)
        slots = self.power(instance.proxy)
        if slots is not None:  # a start's
            instance.runs_as_saved()
        if utils.started("", slots):
            ctx.record_intent(pcie_slots=slots)
        return {}

    # recovery's word when the VM is not as the action leaves it
    not_done = gettext_noop("The VM was not powered")

    def reconcile(self, op):
        if not op.intent.get("powering"):
            return Outcome(Operation.FAILED, error=say(self.not_done))
        if self.done(_domain(op.intent["compute"], op.intent["uuid"])):
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(self.not_done))

    def log_entry(self, op, state):
        return _log(op, state, utils.started(self.action, op.intent.get("pcie_slots")))


@register
class StartVM(_Power):
    name = "instance.start"
    label = gettext_noop("Start")
    action = "power on"
    asks = gettext_noop("The host starts the VM")
    counted = True  # refused where high availability would lose its room; not a VM that ran a moment ago

    def plan(self, user, params):
        """In a cluster for high availability one after another: each start counts the VMs the others started."""
        from computes.models import Cluster

        plan, host = _vm_plan(params), _instance(params["instance"]).compute
        if not self.counted or not (spare.kept(host) or spare.strict(host)):
            return plan
        key = f"room:{Cluster.of(host).pk}"
        return replace(plan, claims={**plan.claims, key: Claim.EXCLUSIVE}, queue_on=frozenset({key}))

    def check(self, instance):  # the start button's checks
        if instance.is_template:
            raise util.OperationError(gettext_noop("Templates cannot be started."))
        if instance.proxy.get_status() != 5:
            raise util.OperationError(gettext_noop("The VM is not shut off"))
        instance.proxy.check_start_hostdevs()
        instance.compute.refuse_start(instance.proxy.instance if self.counted else None)

    def power(self, proxy):
        return proxy.start()

    def done(self, dom):  # running: not a guest that crashed while starting
        return dom is not None and dom.state()[0] == VIR_DOMAIN_RUNNING


@register
class ShutdownVM(_Power):
    name = "instance.shutdown"
    label = gettext_noop("Shut down")
    action = "power off"

    def check(self, instance):
        if instance.proxy.get_status() != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))

    not_done = gettext_noop("The VM was still running when the job was checked: its guest may still shut it down")

    def power(self, proxy):
        proxy.shutdown()

    def done(self, dom):  # shut off, or gone: a transient VM is removed as it stops
        return dom is None or not dom.isActive()



@register
class RebootVM(ShutdownVM):
    name = "instance.reboot"
    label = "Reboot"
    action = "reboot requested"

    def check(self, instance):
        super().check(instance)
        instance.compute.refuse_start()
        if instance.is_template:
            raise PermissionDenied

    def power(self, proxy):
        proxy.instance.reboot(0)

    def reconcile(self, op):
        if not op.intent.get("powering"):
            return Outcome(Operation.FAILED, error=say(self.not_done))
        return Outcome(Operation.UNCERTAIN, error=say("Check guest uptime before retrying a reboot"))


@register
class RestartVM(ShutdownVM):
    """Shuts the guest down and starts the VM again, so that it runs with its saved settings: a reboot
    keeps the ones it has. Nothing is forced: a guest that does not shut down in time keeps running."""

    name = "instance.restart"
    label = gettext_noop("Restart with the saved settings")
    action = "restart with the saved settings"
    cancellable = True
    wait = 600

    def check(self, instance):
        super().check(instance)
        if instance.is_template:
            raise PermissionDenied
        if not instance.persistent:
            raise util.OperationError(gettext_noop("A VM that exists only while it runs has no settings to change."))
        instance.compute.refuse_start(instance.proxy.instance)
        instance.proxy.check_start_hostdevs(restore=False)  # before it stops: it would not start again

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        self.check(instance)
        ctx.record_intent(powering=True)
        ctx.set_phase(gettext_noop("Waiting for the guest to shut down"))
        proxy = instance.proxy
        proxy.shutdown()
        until = time.monotonic() + self.wait
        while proxy.instance.isActive():
            op.refresh_from_db(fields=["cancel_requested"])
            if op.cancel_requested:
                raise Cancelled
            if time.monotonic() > until:
                raise util.OperationError(gettext_noop(
                    "The guest did not shut down within %(minutes)s minutes. Nothing was forced; if it still does, start the VM."),
                    minutes=self.wait // 60)
            time.sleep(1)
        instance.compute.refuse_start()
        ctx.record_intent(starting=True)
        ctx.set_phase(gettext_noop("Starting the VM"))
        slots = proxy.start()
        instance.runs_as_saved()
        if utils.started("", slots):
            ctx.record_intent(pcie_slots=slots)
        return {}

    def cancel(self, op):
        """run sees the cancel; the guest may still shut down."""

    not_done = gettext_noop("The restart was not finished: check whether the VM runs")

    def reconcile(self, op):
        dom = _domain(op.intent["compute"], op.intent["uuid"])
        if op.intent.get("starting") and dom is not None and dom.isActive():
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(self.not_done))


register_periodic(run_schedules)
register_periodic(sample)


@register
class ForceOffVM(_Power):
    name = "instance.force_off"
    label = gettext_noop("Force off")
    action = "force off"

    def check(self, instance):
        if instance.proxy.get_status() == 5:
            raise util.OperationError(gettext_noop("The VM is already shut off"))

    def power(self, proxy):
        proxy.force_shutdown()

    def done(self, dom):  # shut off, or gone: a transient VM is removed as it stops
        return dom is None or not dom.isActive()


@register
class TrimVM(Kind):
    """Has a running VM's guest agent trim the free space of its file systems (guest-fstrim): a disk whose
    discard mode is unmap passes it on, and its image file shrinks. Trimming again is harmless."""

    name = "instance.fstrim"
    label = gettext_noop("Free unused space")
    time_limit = 1800  # the agent's wait (FSTRIM_TIMEOUT): over time is only noted

    def normalize(self, raw):
        return {"instance": int(raw["instance"])}

    def validate(self, user, params):
        if not user.is_superuser:  # as the Disks tab's other superuser controls
            raise PermissionDenied

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        if op.user is None or not (op.user.is_active and op.user.is_superuser):  # still, when it runs
            raise PermissionDenied
        if _instance(op.params["instance"]).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        proxy = instance.proxy
        if proxy.get_status() != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))
        if not proxy.is_agent_ready():
            raise util.OperationError(gettext_noop("The guest agent is not connected"))
        ctx.record_intent(trimming=True)  # the guest is asked from here
        trimmed = proxy.fstrim()
        if trimmed and all(fs["error"] for fs in trimmed):  # the guest refused every file system
            raise util.OperationError(gettext_noop("No file system was trimmed: %(errors)s"),
                                      errors="; ".join(f"{fs['path']}: {fs['error']}" for fs in trimmed))
        result = {"trimmed": trimmed}
        if not instance.discard_unmap:
            result["warning"] = say(NO_DISCARD)
        return result

    def reconcile(self, op):
        return Outcome(Operation.FAILED, error=say(gettext_noop(
            "The job stopped before the guest answered; trimming again is harmless")))

    def log_entry(self, op, state):
        return _log(op, state, "free unused space")


NO_DISCARD = _("No disk of the running VM has the discard mode unmap: its image files keep their size. Set it in "
               "a disk's device details; it takes effect at the VM's next start.")

VM_FAULT = _("VM fault: %(vm)s")
VM_FAULT_TEXT = _("%(vm)s on %(host)s: %(reason)s")


RUNS = (1, 2, 3, 4, 7)  # the states of a VM that is on


def watch_faults():
    """Tells once when a fault stops or pauses a VM (instances.states.REASONS) and when it is over, and when a VM was
    started or stopped outside the panel, while a target wants to know: each host's VMs read in one call, all hosts at
    once (utils.host_domain_states); a host that does not answer is read again at the next pass. With nobody to tell
    nothing is read, nor kept as told."""
    faults, power = alerts.wanted("vm.fault"), alerts.wanted("vm.started", "vm.stopped")
    if not faults:
        Instance.objects.exclude(fault="").update(fault="")
    if not power:
        Instance.objects.exclude(seen_on=None).update(seen_on=None)
    if not (faults or power):
        return
    computes = list(Compute.objects.all())
    states = utils.host_domain_states(computes)
    for compute in computes:
        domains = states[compute.pk]
        if domains is None:
            continue
        for vm in Instance.objects.filter(compute=compute):
            _name, state, reason = domains.get(vm.uuid, (None, None, None))
            if faults:
                _tell_fault(vm, compute, state, reason)
            if power and state is not None:
                _tell_power(vm, compute, state in RUNS, state_reason(state, reason))


def _tell_fault(vm, compute, state, reason):
    why = state_reason(state, reason)
    fault = f"{state}:{reason}" if why else ""
    if fault == vm.fault:
        return
    vm.compute = compute
    if why:
        alerts.alert(say(VM_FAULT, vm=vm.name), say(VM_FAULT_TEXT, vm=vm.name, host=compute.name, reason=str(why)), event="vm.fault", vm=vm,
                     path=f"/instances/{vm.pk}/")
    elif state in (1, 2):
        alerts.alert(say(VM_FAULT, vm=vm.name), say(gettext_noop("%(vm)s runs again on %(host)s."), vm=vm.name, host=compute.name), event="vm.fault",
                     resolved=True, vm=vm, path=f"/instances/{vm.pk}/")
    Instance.objects.filter(pk=vm.pk).update(fault=fault)


def _tell_power(vm, compute, on, fault):
    """A VM found on or off since the last pass that no job of the panel worked on: what starts or stops it there is
    an event of its own."""
    if vm.seen_on is on:
        return
    if vm.seen_on is not None and not fault and not Operation.objects.filter(
            Q(resource=claims.instance_key(vm.uuid)) | Q(claims__resource=claims.instance_key(vm.uuid))).filter(
            Q(finished_at=None) | Q(finished_at__gt=timezone.now() - timedelta(minutes=3))).exists():
        event = "vm.started" if on else "vm.stopped"
        vm.compute = compute
        alerts.alert(say("%(event)s: %(resource)s", event=say(EVENTS[event].name), resource=vm.name),
                     say(gettext_noop("%(vm)s was started on %(host)s outside the panel.") if on else
                         gettext_noop("%(vm)s stopped on %(host)s: its guest shut down, or it was stopped outside the panel."), vm=vm.name, host=compute.name),
                     event=event, vm=vm, path=f"/instances/{vm.pk}/")
    Instance.objects.filter(pk=vm.pk).update(seen_on=on)


register_periodic(watch_faults)


class Automated:
    def normalize(self, raw):
        return {**super().normalize(raw), "policy": int(raw["policy"])}

    def precheck(self, op, ctx):
        from computes.models import Cluster

        super().precheck(op, ctx)
        cluster = Cluster.objects.get(pk=op.params["policy"])
        vm = _instance(op.params["instance"])
        policy = cluster.automation
        if (not policy.get(self.mode) or policy["owner"] != op.user_id or not op.user.is_superuser
                or policy["changed"] > op.created_at.timestamp() or not cluster.contains(vm.compute)
                or time.time() - op.created_at.timestamp() > 300 or vm.is_template or vm.protected
                or vm.compute.maintenance or vm.compute.read_only):
            raise util.OperationError(_("Cluster automation no longer permits this action."))


@register
class RecoverCrash(Automated, StartVM):
    name = "instance.recover_crash"
    label = gettext_noop("Restart crashed VM")
    mode = "recover"
    counted = False

    def check(self, instance):
        from libvirt import VIR_DOMAIN_SHUTOFF_CRASHED

        super().check(instance)
        if instance.state_and_reason != (5, VIR_DOMAIN_SHUTOFF_CRASHED):
            raise util.OperationError(_("The VM is no longer stopped by a crash."))


@register
class AutoBalance(Automated, MigrateInstance):
    name = "instance.auto_balance"
    label = gettext_noop("Automated live migration")
    mode = "balance"

    def precheck(self, op, ctx):
        from computes.automation import safe_destination
        from computes.reach import Reach

        super().precheck(op, ctx)
        target = Compute.objects.get(pk=op.params["target"])
        vm = _instance(op.params["instance"])
        capacity = target.capacity
        if (target.maintenance or target.read_only or not capacity or not vm.info or vm.info[0] != 1
                or capacity["memory"] - capacity["assigned"]["running"] - vm.info[1] * 1024 < capacity["memory"] // 10
                or not safe_destination(vm, target, Reach(None))):
            raise util.OperationError(_("The destination no longer meets the automatic migration checks."))


@register
class RestartHere(StartVM):
    """A VM that crashed, which its cluster's policy starts again (computes.rescue), where it was."""

    name = "instance.restart_here"
    label = gettext_noop("Restart after a crash")
    action = "start again after a crash"
    counted = False

    def check(self, instance):
        rescue.refuse_stale(instance)
        super().check(instance)


@register
class RestartElsewhere(MigrateInstance):
    """The same on another host of the cluster: it moves there shut off, and starts."""

    name = "instance.restart_elsewhere"
    label = gettext_noop("Restart on another host after a crash")
    cancellable = False

    def refuse(self, instance):
        rescue.refuse_stale(instance)

    def precheck(self, op, ctx):
        super().precheck(op, ctx)
        self.refuse(_instance(op.params["instance"]))

    def run(self, op, ctx):
        super().run(op, ctx)
        ctx.record_intent(starting=True)
        ctx.set_phase(gettext_noop("Starting the VM"))
        instance = _instance(op.params["instance"])
        ctx.record_intent(pcie_slots=instance.proxy.start())
        instance.runs_as_saved()
        return {}

    def reconcile(self, op):
        outcome = super().reconcile(op)
        if outcome.state != Operation.SUCCEEDED or (dom := _domain(op.params["target"], op.intent["uuid"])) is not None and dom.isActive():
            return outcome
        return Outcome(Operation.FAILED, error=say(gettext_noop("The VM moved, but it was not started")))

    def log_entry(self, op, state):
        return _log(op, state, f"start again on {op.intent['target_name']} after a crash")


@register
class RestartFrozen(StartVM):
    """A VM whose guest is frozen, which its cluster forces off and starts again (computes.frozen)."""

    name = "instance.restart_frozen"
    label = gettext_noop("Restart a frozen VM")
    action = "force off and start again, as its guest was frozen"
    counted = False

    def check(self, instance):
        if instance.proxy.get_status() != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))
        frozen.refuse_alive(instance)
        instance.proxy.check_start_hostdevs(restore=False)
        instance.compute.refuse_start()

    def power(self, proxy):
        proxy.force_shutdown()
        return proxy.start()


@register
class TryElsewhere(RestartElsewhere):
    """A failover tried with one VM, as an administrator asked: it is forced off, as a crash would, and starts on another host."""

    name = "instance.try_elsewhere"
    label = gettext_noop("Try a failover")

    def refuse(self, instance):
        if instance.proxy.get_status() != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))

    def validate(self, user, params):
        super().validate(user, params)
        self.refuse(_instance(params["instance"]))

    def run(self, op, ctx):
        instance = _instance(op.params["instance"])
        # all that a move of a shut-off VM is refused for, before it stops
        target = Compute.objects.get(pk=op.params["target"])
        if why := Reach(None).refusal(instance, target) or elsewhere.ask([instance], target)[instance.pk]:
            raise util.OperationError(gettext_noop("It could not start there, so it was left running: %(reason)s"), reason=why if isinstance(why, list) else str(why))
        ctx.set_phase(gettext_noop("Forcing the VM off"))
        began = time.time()
        instance.proxy.force_shutdown()
        try:
            result = super().run(op, ctx)
        except Exception as error:
            self.remember(op, instance.name, False, why=said(error) if isinstance(error, libvirtError) else [])
            # it stays where it was, and running
            there = _instance(op.params["instance"])
            if there.compute_id == op.intent["compute"] and there.proxy.get_status() == 5:
                there.proxy.start()
            raise
        self.remember(op, instance.name, True, round(time.time() - began))
        return result

    def log_entry(self, op, state):
        return _log(op, state, f"try a failover to {op.intent['target_name']}")

    @staticmethod
    def remember(op, name, good, seconds=None, why=()):
        """Kept with the host the VM was forced off on, for its page and the readiness of its cluster."""
        if host := Compute.objects.filter(pk=op.intent["compute"]).first():
            drills.keep(host, good, name, op.intent["target_name"], seconds, list(why))


register_periodic(automation.run)
register_periodic(rescue.run)
register_periodic(apart.sync)
register_periodic(elsewhere.run)
register_periodic(bmc.run)
register_periodic(heartbeat.run)
register_periodic(patch_rounds.run)
register_periodic(lost.run)
register_periodic(resource_pool.run)
register_periodic(plan_mail.run)
register_periodic(ready.run)
register_periodic(summary.run)
register_periodic(sealed.reseal)
register_periodic(snooze.run)


from . import expiry, grow, restart_copy, services, usage_report, wastebasket  # noqa: E402,F401
from . import remediation  # noqa: E402,F401  its kinds; it uses the names above

register_periodic(wastebasket.run)
register_periodic(expiry.run)
register_periodic(usage_report.run)
register_periodic(services.run)
register_periodic(restart_copy.run)
