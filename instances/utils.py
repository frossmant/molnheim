# Modified for Molnheim.
import os
import random
import re
from decimal import Decimal, InvalidOperation
import string
import threading
import weakref
import time
from collections import namedtuple
from copy import copy as shallow_copy
from contextlib import contextmanager

from accounts.models import GroupQuota, UserInstance, UserAttributes
from accounts.rights import Access, group_vms, sees_all, visible_vms, vm_rights
from appsettings.settings import app_settings
from computes.models import Compute
from computes.utils import lock_ownership, move_ownership
from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from libvirt import libvirtError
from logs.audit import reason, write
from operations.models import Operation
from operations.utils import migration_bandwidth
from vrtManager.connection import DomainStates, counted_thread, other_hosts, wvmConnect
from vrtManager.instance import wvmInstance, wvmInstances
from vrtManager.util import ConnectionFailed, HostBusy, message, vol_dev_type

from .models import Instance
from .states import state_reason


def can_open_console(user, instance):
    """
    The single rule for console access (noVNC page, novncd, the virt-viewer
    .vv file and the VDI URL): an active superuser or an active user with the
    console right on the VM. The global view_instances permission is read-only and does not grant
    an interactive console.
    """
    if not user.is_active or (os.getenv("MOLNHEIM_READ_ONLY_HOSTS") and instance.compute.read_only):
        return False
    return "console" in (vm_rights(user, instance) or ())


def get_clone_free_names(size=10):
    prefix = app_settings.CLONE_INSTANCE_DEFAULT_PREFIX
    if size <= 0:
        return []
    free_names = []
    existing_names = set(Instance.objects.filter(name__startswith=prefix).values_list("name", flat=True))
    index = 1
    while len(free_names) < size:
        new_name = prefix + str(index)
        if new_name not in existing_names:
            free_names.append(new_name)
        index += 1
    return free_names


# when each call to a compute that has not returned started (time.monotonic()). A compute
# with one older than USED_CHECK_WAIT does not answer: a new check does not ask it, so
# retried deletes do not pile up calls to it; a check beside another one still asks.
_ASKING = {}
_ASKING_LOCK = threading.Lock()


@contextmanager
def _asking(compute):
    started = time.monotonic()
    with _ASKING_LOCK:
        _ASKING.setdefault(compute.pk, []).append(started)
    try:
        yield
    finally:
        with _ASKING_LOCK:
            _ASKING[compute.pk].remove(started)
            if not _ASKING[compute.pk]:
                del _ASKING[compute.pk]


def _unanswered(computes):
    """The first of computes that a call has waited on for USED_CHECK_WAIT, or None."""
    now = time.monotonic()
    with _ASKING_LOCK:
        return next((c for c in computes if any(now - t >= USED_CHECK_WAIT for t in _ASKING.get(c.pk, ()))), None)


@other_hosts()
def paths_used_on_other_computes(compute, own, *, scanned=None):
    """The paths in own that the VMs and volumes of the panel's other computes
    use (paths_in_use): shared storage holds a file at the same path on every
    host that mounts it, as migration needs. ConnectionFailed naming a compute
    that cannot be read, or does not answer within USED_CHECK_WAIT (as in
    used_anywhere), which might use them: users who do not see hosts learn
    only that a host cannot be reached."""
    host = wvmConnect(compute.hostname, compute.login, compute.type).host_uuid()
    # A browser scan includes backing references from every volume. Deletion
    # callers instead exclude the volumes being removed together.
    others = list(Compute.objects.exclude(pk__in=scanned or [compute.pk]))
    skip_volumes = () if scanned else own
    if waiting := _unanswered(others):
        raise ConnectionFailed(gettext_noop("The disk files cannot be checked on %(host)s: it did not answer within "
                                            "%(seconds)s seconds"), host=waiting.name, seconds=USED_CHECK_WAIT)
    # the compute the check is at: the first one until the thread starts, so that a thread
    # started late still counts as one that did not answer
    used, failure, asking = set(), [], [other.name for other in others[:1]]

    def check():
        for other in others:
            asking[:] = [other.name]
            if _unanswered([other]):  # it stopped answering another check meanwhile
                return
            try:
                with _asking(other):
                    conn = wvmConnect(other.hostname, other.login, other.type)
                    if host and conn.host_uuid() == host:
                        continue  # the VM's own host under another record: its VM is the one going
                    used.update(conn.paths_in_use(own=skip_volumes))
            except libvirtError as err:
                failure.append(ConnectionFailed(gettext_noop("The disk files cannot be checked on %(host)s: %(err)s"),
                                                host=other.name, err=err))
                return
            except Exception as err:  # raised in the caller's thread, as before
                failure.append(err)
                return
        asking.clear()

    thread = threading.Thread(target=check, daemon=True)
    thread.start()
    thread.join(USED_CHECK_WAIT)
    if failure:
        raise failure[0]
    if asking:
        raise ConnectionFailed(gettext_noop("The disk files cannot be checked on %(host)s: it did not answer within "
                                            "%(seconds)s seconds"), host=asking[0], seconds=USED_CHECK_WAIT)
    return used & set(own)


# seconds a disk move, a migration or a VM delete waits for the computes to tell whether a file is used
USED_CHECK_WAIT = 60


def used_anywhere(path, skip=None):
    """Whether a VM or volume of any compute uses path (paths_in_use), as
    shared storage holds it for every host that mounts it; a compute that
    cannot be read might, and so might one that does not answer within
    USED_CHECK_WAIT: libvirt has no call timeout, and a stuck host would
    hold the job for as long as it is stuck. A compute an earlier check still
    has waited on for that long is not asked again (_ASKING). skip: a compute not asked."""
    computes = list(Compute.objects.exclude(pk=skip))
    if _unanswered(computes):
        return True
    answer = []

    def check():
        for c in computes:
            if _unanswered([c]):  # it stopped answering another check meanwhile
                answer.append(True)
                return
            try:
                with _asking(c):
                    if path in wvmConnect(c.hostname, c.login, c.type).paths_in_use():
                        answer.append(True)
                        return
            except libvirtError:
                answer.append(True)
                return
        answer.append(False)

    thread = threading.Thread(target=check, daemon=True)
    thread.start()
    thread.join(USED_CHECK_WAIT)
    return answer[0] if answer else True


def deletion_disks(disks):
    """Deduplicate live and saved files without exposing host paths to owners."""
    from django.utils.crypto import salted_hmac

    # keyed: an owner cannot try likely paths against it
    return {salted_hmac("instances.deletion_disks", d["path"], algorithm="sha256").hexdigest(): d
            for d in disks if d.get("path")}


def disk_gib(disks):
    """The size of the disks in whole GiB each, as the quota counts them."""
    return sum(int(disk["size"] or 0) >> 30 for disk in disks)


# check_user_quota could not read every VM of the user: an increase is refused
QUOTA_UNVERIFIED = "unverified"
QUOTA_UNVERIFIED_TEXT = gettext_noop(
    "The quota cannot be checked: a host of your virtual machines cannot be reached, or the size of one of "
    "their disks cannot be read. Nothing was changed.")

# The quota a change would exceed: instance, cpu, memory or disk, the total it
# would make, the limit, and the name of the group whose quota it is
QuotaExceeded = namedtuple("QuotaExceeded", "kind total limit group", defaults=[""])
QUOTA_REACHED = {
    "instance": gettext_noop("The quota of virtual machines is reached"),
    "cpu": gettext_noop("The vCPU quota is reached"),
    "memory": gettext_noop("The memory quota is reached"),
    "disk": gettext_noop("The disk quota is reached"),
}


def quota_message(exceeded):
    """The quota check's result as messages, with the numbers when QUOTA_DEBUG is on."""
    reached = message(QUOTA_REACHED[exceeded.kind])
    if exceeded.group:
        reached = message(gettext_noop("%(quota)s for the group %(group)s"), quota=[reached], group=exceeded.group)
    if app_settings.QUOTA_DEBUG != "True":
        return [reached]
    return [message(gettext_noop("%(quota)s (%(total)s > %(limit)s)"),
                    quota=[reached], total=exceeded.total, limit=exceeded.limit)]


# the jobs that make a VM of their user's: each counts from its admission until its VM is recorded
MAKING = ("instance.clone", "backup.restore", "instance.create")


def _making(**users):
    """The jobs in MAKING of these users whose VM is not recorded yet, with what each adds (intent["quota"])."""
    return [op for op in Operation.objects.filter(kind__in=MAKING, state__in=Operation.ACTIVE + (Operation.UNCERTAIN,), **users)
            if "quota" in op.intent and not Instance.objects.filter(uuid=op.intent["uuid"]).exists()]


def _exceeded(limits, vms, making, instance, cpu, memory, disk_size, sizes, group=""):
    """The limit that vms and the jobs making more go over with these amounts added: a QuotaExceeded,
    QUOTA_UNVERIFIED or "". sizes: the VMs read already, by pk."""
    instance += len(vms) + len(making)
    if 0 <= limits.max_instances < instance:
        return QuotaExceeded("instance", instance, limits.max_instances, group)
    if limits.max_cpus < 0 and limits.max_memory < 0 and limits.max_disk_size < 0:
        return ""
    for op in making:
        cpu += op.intent["quota"]["cpus"]
        memory += op.intent["quota"]["memory"]
        disk_size += op.intent["quota"]["disk"]
    for vm in vms:
        if vm.pk not in sizes:
            sizes[vm.pk] = _size_of(vm, sizes.setdefault("computes", {}))
        if sizes[vm.pk] is None:
            return QUOTA_UNVERIFIED
        vm_cpu, vm_memory, vm_disk = sizes[vm.pk]
        if vm_disk is None and limits.max_disk_size >= 0:
            return QUOTA_UNVERIFIED  # not 0 GiB
        cpu, memory, disk_size = cpu + vm_cpu, memory + vm_memory, disk_size + (vm_disk or 0)
    msg = ""
    if 0 <= limits.max_cpus < cpu:
        msg = QuotaExceeded("cpu", cpu, limits.max_cpus, group)
    if 0 <= limits.max_memory < memory:
        msg = QuotaExceeded("memory", memory, limits.max_memory, group)
    if 0 <= limits.max_disk_size < disk_size:
        msg = QuotaExceeded("disk", disk_size, limits.max_disk_size, group)
    return msg


def _size_of(vm, computes):
    """(vCPUs, memory MiB, disk GiB or None when a disk's size is unknown) of the VM, or None when it
    cannot be read. computes: status is cached per object, so each host is checked once."""
    compute = computes.setdefault(vm.compute_id, vm.compute)
    if compute.status is not True:
        return None
    try:
        conn = wvmInstance(
            compute.hostname,
            compute.login,
            compute.type,
            vm.name,
            uuid=vm.uuid,
        )
        # a running VM counts what it has, or what it gets at its next start if that is more
        with conn.cached_reads():
            cpu = max(conn.get_vcpu(), conn.get_vcpu(config=True))
            memory = max(conn.get_memory(), conn.get_memory(config=True))
            disks = conn.get_disk_devices(), conn.get_disk_devices(config=True)
        unknown = any(disk["size"] is None for devices in disks for disk in devices)
        return cpu, memory, None if unknown else max(map(disk_gib, disks))
    except libvirtError:
        return None


@other_hosts()
def quota_used(vms, sized=True):
    """(VMs, vCPUs, memory MiB, disk GiB) that vms count for in a quota; None for what a host cannot tell, or is not asked (sized)."""
    if not sized:
        return len(vms), None, None, None
    computes = {}
    found = [_size_of(vm, computes) or (None, None, None) for vm in vms]
    return len(vms), *(None if None in amounts else sum(amounts) for amounts in (tuple(size[n] for size in found) for n in range(3)))


def check_user_quota(user, instance, cpu, memory, disk_size, vm=None, place=None):
    """
    The quota the user would exceed by adding these amounts (instances,
    vCPUs, memory MiB, disk GiB) to their VMs, a QuotaExceeded, or "". A quota of -1 has no
    limit; 0 allows none. vm is the VM they are added to: one the user has through a role, not
    given to them, is none of theirs, so nothing is counted in the user's own quota. A new VM is
    place, an Instance not saved, with its host and VM group. Then the quota of each group of the
    user whose VMs (accounts.rights.group_vms) it is one of. QUOTA_UNVERIFIED if a
    VM that counts cannot be read (its host is down, the VM is gone, a disk's
    size is unknown): the usage is unknown, so an increase is refused.
    """
    if user.is_superuser:
        return ""
    # adding nothing (a shrink) cannot exceed a quota
    if instance <= 0 and cpu <= 0 and memory <= 0 and disk_size <= 0:
        return ""
    sizes = {}
    if vm is None or UserInstance.objects.filter(user=user, instance=vm).exists():
        limits, _created = UserAttributes.objects.get_or_create(user=user)
        own = [row.instance for row in UserInstance.objects.filter(
            user=user, instance__is_template=False).select_related("instance__compute")]
        if exceeded := _exceeded(limits, own, _making(user=user), instance, cpu, memory, disk_size, sizes):
            return exceeded
    for quota in GroupQuota.objects.filter(group__user=user).select_related("group__inventory"):
        vms = group_vms(quota.group)
        making = _making(user__groups=quota.group)
        if hasattr(quota.group, "inventory"):
            access = Access(quota.group, list(Compute.objects.prefetch_related("tags")))
            computes = Compute.objects.in_bulk()
            making = [op for op in _making() if op.intent["compute"] in computes and access.covers(
                Instance(compute=computes[op.intent["compute"]], vm_group=op.params.get("vm_group") or ""))]
            if not access.covers(vm or place or Instance(compute_id=0)):
                continue
        elif vm is not None and instance <= 0 and vm.pk not in {v.pk for v in vms}:
            continue
        if exceeded := _exceeded(quota, vms, making, instance, cpu, memory, disk_size, sizes, quota.group.name):
            return exceeded
    return ""


def started(action, slots):
    """A start's words for its log row, with the PCIe slots start() gave the VM: a change of its settings."""
    return f"{action}, {slots} PCIe slots added" if isinstance(slots, int) and slots else action


def get_new_disk_dev(media, disks, bus):
    existing_disk_devs = []
    existing_media_devs = []
    dev_base = vol_dev_type(bus) or "sd"

    if disks:
        existing_disk_devs = [disk["dev"] for disk in disks]

    # cd-rom bus could be virtio/sata, because of that we should check it also
    if media:
        existing_media_devs = [m["dev"] for m in media]

    for al in string.ascii_lowercase:
        dev = dev_base + al
        if dev not in existing_disk_devs and dev not in existing_media_devs:
            return dev
    raise Exception(_("None available device name"))


def get_network_tuple(network_source_str):
    network_source_pack = network_source_str.split(":", 1)
    if len(network_source_pack) > 1:
        return network_source_pack[1], network_source_pack[0]
    else:
        return network_source_pack[0], "net"


def migrate_instance(
    new_compute,
    instance,
    user,
    live=False,
    unsafe=False,
    offline=False,
    autoconverge=False,
    compress=False,
    delete_source=False,
    running_only=False,
    disk_pools=None,
    ip=None,
    on_moved=None,
    on_copy=None,
):
    """Migrates instance to new_compute and logs the outcome (the mode
    used, or the error), then each later step that failed in a row of its
    own; on_moved is called once the outcome's row is written. disk_pools:
    {target: pool} of the disks copied into pools of new_compute (moveto's
    pools), on_copy as moveto's; their source files go with delete_source unless a VM or volume
    of any compute may use them (used_anywhere), and are named in the log
    otherwise. Returns the mode."""
    source, target = instance.compute, migration_target(new_compute)
    if live:
        source.require_live_peer(new_compute)

    def log(action, error=None):
        message = f"VM {instance.name}: {action}" + (f": {reason(error, user)}" if error is not None else "")
        write(user.username, source.name, instance.name, message, error is None, ip, instance.uuid)

    try:
        conn_migrate = wvmInstances(
            new_compute.hostname,
            new_compute.login,
            new_compute.type,
        )

        autostart = instance.proxy.get_autostart()
        nvram = instance.proxy.get_nvram()
        mode, copied = conn_migrate.moveto(
            instance.proxy,
            instance.name,
            live,
            unsafe,
            offline,
            autoconverge,
            compress,
            uri=new_compute.migration_uri,
            tls=source.migration_tls and new_compute.migration_tls,
            bandwidth=migration_bandwidth(),
            pools=disk_pools,
            on_copy=on_copy,
            running_only=running_only,
        )
    except Exception as error:
        log(f"migrate to {target}", error)
        raise

    # The VM runs on new_compute now: what follows must not stop it
    # from being recorded there.
    log(f"migrate ({mode}) to {target}")
    if on_moved is not None:  # its row is written: a later step that raises does not undo it
        on_moved()
    if autostart:
        try:
            conn_new = wvmInstance(
                new_compute.hostname,
                new_compute.login,
                new_compute.type,
                instance.name,
                uuid=instance.uuid,
            )
            conn_new.set_autostart(1)
        except (libvirtError, OSError) as error:
            log(f"restore autostart on {target}", error)

    for path, copy in copied:
        # shared storage: a VM or volume of any compute may use it; the destination's
        # VM uses the copy, another file when it has the same path there
        used = delete_source and used_anywhere(path, skip=new_compute.pk if copy == path else None)
        if not delete_source or used:
            log(f"keep the source copy {path}" + (": a VM or volume of a compute may use it" if used else ""))
            continue
        try:
            instance.proxy.get_volume_by_path(path).delete(0)
        except libvirtError as error:
            log(f"delete the source copy {path}", error)
        else:
            log(f"delete the source copy {path}")

    # libvirt keeps the NVRAM file on the source; a VM created there
    # later with the same name would start with these variables.
    if nvram:
        try:
            conn_new = wvmInstances(
                new_compute.hostname, new_compute.login, new_compute.type
            )
            instance.proxy.remove_nvram(nvram, conn_new)
        except Exception as error:  # the migration stands and is recorded
            log(f"remove NVRAM file {nvram} on the source", error)

    try:
        record_migration(instance, new_compute)
    except Exception as error:
        log(f"record the move to {target}", error)
        raise
    return mode


def record_migration(instance, new_compute):
    """Moves instance to new_compute in the database. A record the list of
    new_compute made for it meanwhile takes its owners and template mark."""
    with transaction.atomic():
        # owners are moved here: not while a sync of a third compute moves them too
        lock_ownership()
        target_inst = Instance.objects.filter(compute=new_compute, uuid=instance.uuid).first()
        if target_inst and target_inst.id != instance.id:
            move_ownership(instance, target_inst)
            instance.delete()
            instance.id = target_inst.id
            instance.compute = new_compute
        else:
            instance.compute = new_compute
            instance.save()


def read_list_rows(instances, computes, *, totals=False):
    """Each VM's info and title for a VM list, read once a host
    (get_domain_rows), not three calls a VM; a VM whose host or whose
    domain cannot be read has no info: the list shows it unknown. The VMs
    take the list's computes, on which vm_states marked those that did not
    answer."""
    by_pk = {compute.pk: compute for compute in computes}
    rows, shown = {}, {}
    for inst in instances:
        if inst.compute_id in by_pk:
            inst.compute = by_pk[inst.compute_id]
        shown.setdefault(inst.compute_id, set()).add(inst.uuid)
    for compute in {inst.compute_id: inst.compute for inst in instances}.values():
        try:
            snapshot = vars(compute).pop("_domain_snapshot", None)
            if snapshot is not None:
                rows[compute.pk] = compute.proxy.get_domain_rows(shown[compute.pk], snapshot=snapshot, totals=totals, busy=compute.busy_vms)
            else:
                rows[compute.pk] = compute.proxy.get_domain_rows(shown[compute.pk], busy=compute.busy_vms) if compute.status is True else {}
        except libvirtError:
            rows[compute.pk] = {}
    for inst in instances:
        inst.info, inst.title, why = rows[inst.compute_id].get(inst.uuid, (None, "", None))
        inst.state_reason = state_reason(inst.info[0], why) if inst.info else None


# how long a VM list and its poll wait for a host's VMs, all hosts asked at once
LIST_HOST_WAIT = 10


# Keep only weak references so completed polls release their host immediately.
_stalled_polls = weakref.WeakValueDictionary()
_poll_lock = threading.Lock()


def host_domain_states(computes, *, resources=False):
    """{compute pk: get_domain_states(), or None when it cannot be read}, all
    hosts asked at once. One that fails, or does not answer within
    LIST_HOST_WAIT seconds, is None and is marked not answering for the rest
    of the request (its status and connection): a stuck host no longer holds
    every list."""
    answers = {}  # compute pk: its states, or the exception that ended the read

    def read(pk, compute):
        with counted_thread():
            try:
                if compute.status is not True:
                    raise compute.connection  # the error it connected with
                proxy = compute.proxy
                answers[pk] = proxy.get_domain_states(resources=True, busy=compute.busy_vms) if resources else proxy.get_domain_states()
            except Exception as error:
                answers[pk] = error

    # each thread a copy of its compute: one that answers late sets nothing on the request's;
    # daemon threads: one stuck on its host does not hold the process when it exits
    threads = {}
    if resources and computes:
        busy = computes[0].busy_vms  # read here, not in each thread
        for compute in computes:
            compute.busy_vms = busy
    for compute in computes:
        key = (compute.pk, compute.hostname)
        with _poll_lock:
            previous = _stalled_polls.get(key)
            if previous and previous.is_alive() and previous.retry_at > time.monotonic():
                continue
        thread = threading.Thread(target=read, args=(compute.pk, shallow_copy(compute)), daemon=True)
        threads[key] = thread
        thread.start()
    deadline = time.monotonic() + LIST_HOST_WAIT
    for key, thread in threads.items():
        thread.join(max(0, deadline - time.monotonic()))
        if thread.is_alive():
            with _poll_lock:
                thread.retry_at = time.monotonic() + 30
                _stalled_polls[key] = thread
    states = {}
    for compute in computes:
        answer = answers.get(compute.pk)
        vars(compute).pop("_domain_snapshot", None)
        if isinstance(answer, DomainStates):
            compute._domain_snapshot = answer
        states[compute.pk] = answer if isinstance(answer, dict) else None
        if isinstance(answer, dict):
            continue
        failure = answer or HostBusy(gettext_noop("Connection Failed: %(host)s did not answer within %(seconds)s seconds"),
                                     host=compute.hostname, seconds=LIST_HOST_WAIT)
        # what its cached properties then give for the rest of the request
        vars(compute).update(connection=failure, status=False)
    return states


def vm_states(user, computes, *, resources=False):
    """{compute pk: {"ok": True, "vms": {uuid: [name, state]}}, or {"ok": False}
    for a host that cannot be read}: what the VM lists poll, read from libvirt
    (host_domain_states); for a user who does not see hosts only their own
    VMs (a VM is its host and UUID: one UUID may be defined on two hosts)."""
    show_hosts = sees_all(user)
    own = None if show_hosts else set(
        visible_vms(user).values_list("compute_id", "uuid"))
    result = {}
    states = host_domain_states(computes, resources=True) if resources else host_domain_states(computes)
    for compute in computes:
        vms = states[compute.pk]
        # one that only answers late is told apart from one that is down
        result[str(compute.pk)] = {"ok": False, **({"off": compute.off_text} if compute.off_text else {"slow": True} if compute.slow else {})} if vms is None else {
            "ok": True, "vms": {u: s for u, s in vms.items() if own is None or (compute.pk, u) in own}}
        if resources and user.is_superuser and vms:
            result[str(compute.pk)]["sizes"] = {
                domain.UUIDString(): [stats.get("vcpu.current"), stats.get("balloon.current")]
                for domain, stats in getattr(vms, "records", ())
            }
    return result


def in_mib(data, name):
    """The memory in a form's field, as whole MiB in digits: its unit is in the field name_unit, MiB without one. What is no such amount comes back as it is, or
    empty, for the form's own check to refuse."""
    text, times = data.get(name, ""), {"GB": 1024, "TB": 1048576}.get(data.get(f"{name}_unit"))
    if not times:
        return text
    try:
        amount = Decimal(text) * times
    except InvalidOperation:
        return ""
    return str(int(amount)) if amount.is_finite() and amount == int(amount) else ""


def migration_target(compute):
    """The destination for the log: its host name, and the migration address
    when one is set and differs (else the migration goes to the host name)."""
    if compute.migration_address not in ("", compute.hostname):
        return _("%(hostname)s via %(address)s") % {"hostname": compute.hostname, "address": compute.migration_address}
    return compute.hostname


def dhcpd_conf():
    """Optional dhcpd.conf in the application directory; clone names and MAC
    addresses are taken from its host entries when it exists."""
    return os.path.join(str(settings.BASE_DIR), "dhcpd.conf")


def get_dhcp_mac_address(vname):
    dhcp_file = dhcpd_conf()
    mac = ""
    if os.path.isfile(dhcp_file):
        with open(dhcp_file, "r") as f:
            name_found = False
            for line in f:
                if "host %s." % vname in line:
                    name_found = True
                if name_found and "hardware ethernet" in line:
                    mac = line.split(" ")[-1].strip().strip(";")
                    break
    return mac


MAC_ADDRESS_RE = re.compile(r"^([0-9A-F]{2})(:?[0-9A-F]{2}){5}$", re.IGNORECASE)


def nic_macs(mac, networks):
    """The MAC addresses given for a new VM's NICs, in network order. NICs
    without one get theirs from libvirt."""
    macs = [m.strip() for m in mac.split(",")] if mac else []
    if not all(MAC_ADDRESS_RE.fullmatch(m) for m in macs):
        raise ValueError(_("Invalid MAC address"))
    if len(macs) > len(networks.split(",")):
        raise ValueError(_("More MAC addresses than networks"))
    return macs


def get_random_mac_address():
    mac = settings.MAC_OUI + ":%02x:%02x:%02x" % (
        random.randint(0x00, 0xFF),
        random.randint(0x00, 0xFF),
        random.randint(0x00, 0xFF),
    )
    return mac


def get_clone_disk_name(disk, prefix, clone_name):
    """A volume name for the clone's copy of disk: the clone's name in place of
    the source's (prefix), else before the disk's device and name, so two disks
    of one clone do not get the same name."""
    if not disk["image"]:
        return None
    if disk["image"].startswith(prefix):
        suffix = disk["image"][len(prefix) :]
        image = f"{clone_name}{suffix}"
    elif "." in disk["image"] and len(disk["image"].rsplit(".", 1)[1]) <= 7:
        name, suffix = disk["image"].rsplit(".", 1)
        image = f"{clone_name}-{disk['dev']}-{name}.{suffix}"
    else:
        image = f"{clone_name}-{disk['dev']}-{disk['image']}"
    # Derived names go into volume XML and paths: keep them to a safe charset.
    image = re.sub(r"[^A-Za-z0-9_.+-]+", "-", image).lstrip("_.+-")
    return image or None


def can_manage_console(user, instance):
    """
    Who may see and change a VM's console settings, including its VNC
    password: an active superuser, or an active user with the console settings
    right on the VM, which needs the console and change rights too. No one on
    a template: it is cloned, not run.
    """
    if not user.is_active or instance.is_template or (os.getenv('MOLNHEIM_READ_ONLY_HOSTS') and instance.compute.read_only):
        return False
    return "console_settings" in (vm_rights(user, instance) or ())
