# Modified for Molnheim.
import os
from admin.decorators import superuser_only
from appsettings.settings import app_settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from molnheim.common_tags import binary_size
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
from libvirt import VIR_ERR_NO_SUPPORT, libvirtError
from logs.audit import audit_vm, failed_vm
from operations import claims, jobs
from operations.utils import busy_message
from operations.models import Claim
from molnheim.middleware import error_text, same_origin_referer
from vrtManager import util
from vrtManager.create import wvmCreate
from vrtManager.storage import rbd_source_children, wvmStorage
from instances.templatetags.vm_states import disk_seen
from vmbackups.utils import refuse_backup_volume
from computes import pool as resource_pool

from .. import utils
from . import (
    DISK_NO_PCI_SLOT,
    SCSI_NO_PCI_SLOT,
    VOLUME_NAME_RE,
    _back,
    _disk_changed,
    _is_int,
    get_instance,
    invalid_disk_options,
    no_pci_slot,
    quota_refused,
    reject_disk_options,
    serialize_compute_mutation,
    serialize_instance_mutation,
    serialize_user_quota,
)


def grow_in_guest(request, pk, place):
    """Queues the enlargement of the file system mounted at place in the guest."""
    try:
        op = jobs.submit("instance.grow_filesystem", request.user, {"instance": pk, "place": place}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (libvirtError, jobs.SubmissionConflict) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)


@require_POST
def grow_filesystem(request, pk):
    get_instance(request.user, pk, perm_type="change")
    grow_in_guest(request, pk, request.POST.get("place", ""))
    return redirect(reverse("instances:instance", args=[pk]) + "#resizevm_disk")


@require_POST
def resize_disk(request, pk):
    """Enlarges disks, and then a file system in the guest when the form names one: a job, once this request has let go of the VM."""
    request.disks_grown = False
    answer = _resize_disk(request, pk)
    if request.disks_grown and request.POST.get("place"):
        grow_in_guest(request, pk, request.POST["place"])
    return answer


@serialize_user_quota
@serialize_instance_mutation
def _resize_disk(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    disks = instance.proxy.get_disk_devices()

    disks_new = list()
    for disk in disks:
        # an empty field leaves the disk as it is; a disk outside a pool has no size and no field
        size = request.POST.get("disk_size_" + disk["dev"], "")
        if not size or disk["size"] is None:
            continue
        if not _is_int(size):
            messages.error(request, _("Enter disk sizes as whole GiB"))
            return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_disk")
        # the form names the disk by its device: another disk there now is not grown in its place
        if request.POST.get("disk_seen_" + disk["dev"]) != disk_seen(disk):
            messages.error(request, _("Disk %(dev)s was changed meanwhile; reload the page") % {"dev": disk["dev"]})
            return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_disk")
        # a disk does not shrink: one smaller size refuses them all
        if int(size) << 30 < disk["size"]:
            messages.error(request, _("%(dev)s is %(size)s: a disk cannot shrink") % {
                "dev": disk["dev"], "size": binary_size(disk["size"])})
            return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_disk")
        if int(size) << 30 > disk["size"]:
            disk["size_new"] = int(size) << 30
            disks_new.append(disk)

    if not disks_new:
        messages.warning(request, _("No disks were selected or valid for resizing."))
        return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_disk")

    disk_sum = sum([disk["size"] >> 30 for disk in disks_new])
    disk_new_sum = sum([disk["size_new"] >> 30 for disk in disks_new])
    quota_msg = utils.check_user_quota(
        request.user, 0, 0, 0, disk_new_sum - disk_sum, vm=instance
    )
    if not request.user.is_superuser and quota_msg:
        msg = quota_refused(quota_msg, gettext_noop("%(quota)s: cannot resize the disks of '%(instance_name)s'."),
                            instance_name=instance.name)
        messages.error(request, msg)
    else:
        grown = {}
        for disk in disks_new:
            if disk.get("storage"):
                grown[disk["storage"]] = grown.get(disk["storage"], 0) + disk["size_new"] - disk["size"]
        resource_pool.refuse_disks(instance.compute, grown)
        for disk in disks_new:
            try:
                with audit_vm(request, instance, f"resize disk {disk['dev']} to {disk['size_new'] >> 30} GiB"):
                    instance.proxy.resize_disk([disk])
            except libvirtError as err:
                # an LVM pool, for one, cannot resize its volumes
                if err.get_error_code() != VIR_ERR_NO_SUPPORT:
                    raise
                messages.error(request, _("The storage pool of %(dev)s cannot resize its volumes") % {"dev": disk["dev"]})
                continue
            request.disks_grown = True
            messages.success(request, _("Disk is resized: %(dev)s") % {"dev": disk["dev"]})

    return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_disk")


def add_new_vol_action(request, pk, tab):
    instance = get_instance(request.user, pk, perm_type="change")
    storage = request.POST.get("storage", "")
    name = request.POST.get("name", "")
    format = request.POST.get("format", app_settings.INSTANCE_VOLUME_DEFAULT_FORMAT)
    size = request.POST.get("size", 0)
    meta_prealloc = True if request.POST.get("meta_prealloc", False) else False
    bus = request.POST.get("bus", app_settings.INSTANCE_VOLUME_DEFAULT_BUS)
    cache = request.POST.get("cache", app_settings.INSTANCE_VOLUME_DEFAULT_CACHE)

    invalid = invalid_disk_options(instance, bus=bus, cache=cache, format=format)
    if not VOLUME_NAME_RE.fullmatch(name):
        invalid.append("name")
    if invalid:
        return reject_disk_options(request, pk, invalid)

    try:
        resource_pool.refuse_disks(instance.compute, {storage: int(size) << 30})
        with audit_vm(request, instance, f"attach new disk {storage}/{name}"):
            conn_create = wvmCreate(
                instance.compute.hostname,
                instance.compute.login,
                instance.compute.type,
            )
            # a name either definition uses is taken: on an active VM a disk can be
            # pending in the persistent one only
            target_dev = utils.get_new_disk_dev(
                instance.media + instance.config_media, instance.disks + instance.config_disks, bus
            )

            source = conn_create.create_volume(
                storage,
                name,
                size,
                format,
                meta_prealloc,
                int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_UID),
                int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_GID),
            )

            conn_pool = wvmStorage(
                instance.compute.hostname,
                instance.compute.login,
                instance.compute.type,
                storage,
            )

            pool_type = conn_pool.get_type()
            disk_type = conn_pool.get_volume_type(os.path.basename(source))
            # the pool decides: a file pool keeps the asked format, the others create raw
            format = util.vol_driver_type(conn_pool.get_volume_format_type(os.path.basename(source)), pool_type)

            if pool_type == "rbd":
                source_info = rbd_source_children(conn_pool.pool)
            else:  # add more disk types to handle different pool and disk types
                source_info = None

            instance.proxy.attach_disk(
                target_dev,
                source,
                source_info=source_info,
                pool_type=pool_type,
                disk_type=disk_type,
                target_bus=bus,
                format_type=format,
                cache_mode=cache,
            )
    except libvirtError as err:
        # the new volume stays in the pool, to attach from Existing volume: it is never deleted unasked
        if not no_pci_slot(request, err, SCSI_NO_PCI_SLOT if bus == "scsi" else DISK_NO_PCI_SLOT):
            raise
    return _back(request, pk, tab)


@require_POST
@superuser_only
@serialize_instance_mutation
def add_new_vol(request, pk):
    return add_new_vol_action(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation
def add_existing_vol(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    storage = request.POST.get("selected_storage", "")
    name = request.POST.get("vols", "")
    # the volume exclusive from its first read to the attach: not while a download writes it
    # or a copy reads it (Busy names the job)
    with claims.hold({claims.volume_key(instance.compute_id, storage, name): Claim.EXCLUSIVE}):
        return _attach_volume(request, instance, storage, name)


def _attach_volume(request, instance, storage, name):
    pk = instance.pk
    bus = request.POST.get("bus", app_settings.INSTANCE_VOLUME_DEFAULT_BUS)
    cache = request.POST.get("cache", app_settings.INSTANCE_VOLUME_DEFAULT_CACHE)

    invalid = invalid_disk_options(instance, bus=bus, cache=cache)
    if invalid:
        return reject_disk_options(request, pk, invalid)

    conn_create = wvmStorage(
        instance.compute.hostname,
        instance.compute.login,
        instance.compute.type,
        storage,
    )

    # Only volumes that really exist in the selected pool; this also rules
    # out path traversal through the volume name.
    if name not in conn_create.get_volumes():
        return reject_disk_options(request, pk, ["vols"])
    try:  # the VM would write into the backup, and the backup's deletion would remove its disk
        refuse_backup_volume(instance.compute, storage, name)
    except util.OperationError as err:
        messages.error(request, str(err))
        return _back(request, pk, "disks")

    pool_type = conn_create.get_type()
    format_type = util.vol_driver_type(conn_create.get_volume_format_type(name), pool_type)
    disk_type = conn_create.get_volume_type(name)
    if pool_type == "rbd":
        source_info = rbd_source_children(conn_create.pool)
        path = conn_create.get_source_name()
        source = f"{path}/{name}"
    else:
        source_info = None
        # an iSCSI volume's path is not the pool target plus its name
        source = conn_create.get_volume(name).path()

    # a form sent twice would attach the file twice, and the VM would not start again
    if source in {disk["path"] for disk in instance.disks + instance.config_disks}:
        messages.error(request, _("%(volume)s is already a disk of this VM") % {"volume": name})
        return _back(request, pk, "disks")

    target_dev = utils.get_new_disk_dev(
        instance.media + instance.config_media, instance.disks + instance.config_disks, bus
    )

    try:
        with audit_vm(request, instance, f"attach disk {storage}/{name} as {target_dev}"):
            instance.proxy.attach_disk(
                target_dev,
                source,
                source_info=source_info,
                pool_type=pool_type,
                disk_type=disk_type,
                target_bus=bus,
                format_type=format_type,
                cache_mode=cache,
            )
    except libvirtError as err:
        if not no_pci_slot(request, err, SCSI_NO_PCI_SLOT if bus == "scsi" else DISK_NO_PCI_SLOT):
            raise
    return _back(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation
def edit_volume(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    if "edit_volume" in request.POST:
        target_dev = request.POST.get("dev", "")

        new_path = request.POST.get("vol_path", "")
        shareable = bool(request.POST.get("vol_shareable", False))
        readonly = bool(request.POST.get("vol_readonly", False))
        disks = instance.proxy.get_disk_devices(config=True)
        if _disk_changed(request, disks):
            return _back(request, pk, "disks")
        current = next((disk for disk in disks if disk["dev"] == target_dev), {})
        new_bus = request.POST.get("vol_bus", current.get("bus"))
        serial = request.POST.get("vol_serial", "")
        format = request.POST.get("vol_format", "")
        cache = request.POST.get(
            "vol_cache", app_settings.INSTANCE_VOLUME_DEFAULT_CACHE
        )
        io = request.POST.get("vol_io_mode", app_settings.INSTANCE_VOLUME_DEFAULT_IO)
        discard = request.POST.get(
            "vol_discard_mode", app_settings.INSTANCE_VOLUME_DEFAULT_DISCARD
        )
        zeroes = request.POST.get(
            "vol_detect_zeroes", app_settings.INSTANCE_VOLUME_DEFAULT_DETECT_ZEROES
        )
        # The form shows "None" (or nothing) for a disk without driver type.
        if format in ("", "None"):
            format = current.get("format") or ""

        invalid = invalid_disk_options(
            instance,
            bus=new_bus,
            cache=cache,
            io=io,
            discard=discard,
            zeroes=zeroes,
            # "": the disk has no driver type and keeps having none.
            format=format or None,
            serial=serial,
        )
        if invalid:
            return reject_disk_options(request, pk, invalid)

        with audit_vm(request, instance, f"edit disk {target_dev}"):
            instance.proxy.edit_disk(
                target_dev,
                new_path,
                readonly,
                shareable,
                new_bus,
                serial,
                format,
                cache,
                io,
                discard,
                zeroes,
            )

        if not instance.proxy.get_status() == 5:
            messages.success(
                request,
                _(
                    "Volume changes are applied. "
                    + "But it will be activated after shutdown"
                ),
            )
        else:
            messages.success(request, _("Volume is changed successfully."))

    return _back(request, pk, "disks")


def delete_vol_action(request, pk, tab):
    instance = get_instance(request.user, pk, perm_type="change")
    dev = request.POST.get("dev", "")

    # Resolve the volume from the VM's own XML; never trust the posted
    # storage/name, which could point at any volume on the compute.
    if _disk_changed(request, instance.config_disks):
        return _back(request, pk, tab)
    disk = next((d for d in instance.disks if d["dev"] == dev), None)
    if disk is None or not disk["storage"] or not disk["image"]:
        messages.error(
            request,
            _("Disk %(dev)s is not a storage volume of this VM") % {"dev": dev},
        )
        return _back(request, pk, tab)
    # its saved state starts with the disk: the volume must stay until then
    if instance.proxy.get_managed_save_image():
        messages.error(request, _("The VM has a saved state; start it or remove the saved state first"))
        return _back(request, pk, tab)
    # the page lists the persistent disks: delete only a volume both definitions use there
    if not any(d["dev"] == dev and d["path"] == disk["path"] for d in instance.config_disks):
        messages.error(
            request,
            _("Disk %(dev)s has a pending change; delete it once the VM is shut down") % {"dev": dev},
        )
        return _back(request, pk, tab)

    conn_delete = wvmStorage(
        instance.compute.hostname,
        instance.compute.login,
        instance.compute.type,
        disk["storage"],
    )

    if disk["path"] in instance.proxy.paths_used_by_other_domains():
        messages.error(
            request,
            _("Volume %(vol)s is used by another VM; detach it instead") % {"vol": disk["image"]},
        )
        return _back(request, pk, tab)
    try:  # before the disk is detached
        conn_delete.check_unused_elsewhere(
            disk["image"], lambda paths: utils.paths_used_on_other_computes(instance.compute, paths))
    except util.OperationError as err:
        messages.error(request, str(err))
        return _back(request, pk, tab)

    volume = f"{disk['storage']}/{disk['image']}"
    with audit_vm(request, instance, f"detach disk {dev}"):
        instance.proxy.detach_disk(dev)
    # Never delete a volume the guest may still be writing to.
    if not instance.proxy.wait_disk_detached(dev):
        failed_vm(request, instance, f"delete volume {volume}", "the guest has not released the disk")
        messages.warning(
            request,
            _("The guest has not released disk %(dev)s yet; volume %(vol)s was kept. "
              "Delete it from the storage pool once the VM is shut down.")
            % {"dev": dev, "vol": disk["image"]},
        )
        return _back(request, pk, tab)
    try:
        with audit_vm(request, instance, f"delete volume {volume}"):
            conn_delete.del_volume(disk["image"])
    except util.OperationError as err:  # a file of the VM's own snapshots
        messages.warning(
            request,
            _("Disk %(dev)s was detached, but its volume was kept: %(err)s") % {"dev": dev, "err": err},
        )
    return _back(request, pk, tab)


@require_POST
@superuser_only
@serialize_compute_mutation
def delete_vol(request, pk):
    return delete_vol_action(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation
def detach_vol(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    dev = request.POST.get("dev", "")
    if _disk_changed(request, instance.config_disks):
        return _back(request, pk, "disks")
    with audit_vm(request, instance, f"detach disk {dev}"):
        instance.proxy.detach_disk(dev)

    return _back(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation
def add_cdrom(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    buses = cdrom_bus_choices(instance)
    bus = request.POST.get("bus", buses[0] if buses else "")
    image = request.POST.get("media", "")
    if bus not in buses:
        messages.error(request, _("This VM cannot take a CD-ROM on the %(bus)s bus now") % {"bus": bus})
        return _back(request, pk, "disks")
    if bus == "usb" and not image:
        messages.error(request, _("A USB CD-ROM needs an ISO image: libvirt has no empty USB drive"))
        return _back(request, pk, "disks")
    pool, path = instance.proxy.iso_location(image) if image else ("", "")
    # a form sent twice (a double click) adds the drive once
    if path and path in {media["path"] for media in instance.media + instance.config_media}:
        messages.error(request, _("%(image)s is already in a CD-ROM of this VM") % {"image": image})
        return _back(request, pk, "disks")

    target = utils.get_new_disk_dev(
        instance.media + instance.config_media, instance.disks + instance.config_disks, bus
    )
    try:
        # the image shared: not inserted while a download writes it (Busy names the job)
        with claims.hold({claims.volume_key(instance.compute_id, pool, image): Claim.SHARED} if image else {}), \
                audit_vm(request, instance, f"add CD-ROM {target}" + (f" with {image}" if image else "")):
            path = instance.proxy.iso_path_in(image, pool) if image else ""  # read again under the claim
            instance.proxy.attach_disk(
                target,
                path,
                disk_device="cdrom",
                cache_mode="none",
                target_bus=bus,
                readonly=True,
            )
    except (libvirtError, util.OperationError) as err:
        messages.error(request, err)

    return _back(request, pk, "disks")


def cdrom_bus_choices(instance):
    """The buses a CD-ROM can be added on now, the default first. A running VM
    takes USB and SCSI drives only; Windows sees USB, SATA and IDE ones
    without a driver."""
    if instance.status != 5:
        order = ("usb", "scsi")
    elif instance.machine == "pc":
        order = ("ide", "sata", "scsi", "usb")
    else:
        order = ("sata", "scsi", "usb")
    offered = instance.proxy.get_disk_bus_types(instance.arch, instance.machine)
    return [bus for bus in order if bus in offered]


@require_POST
@superuser_only
@serialize_instance_mutation
def detach_cdrom(request, pk, dev):
    instance = get_instance(request.user, pk, perm_type="change")
    with audit_vm(request, instance, f"remove CD-ROM {dev}"):
        next_start = instance.proxy.detach_cdrom(dev)
    if next_start:
        messages.info(request, _("CD-ROM drive %(dev)s is removed when the VM is shut down and started again") % {"dev": dev})
    return _back(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation
def unmount_iso(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    dev = request.POST.get("umount_iso", "")
    try:
        with audit_vm(request, instance, f"eject media from {dev}"):
            instance.proxy.umount_iso(dev)
    except libvirtError as err:
        messages.error(request, err)
    return redirect(same_origin_referer(request, reverse("instances:instance", args=[pk])) + "#disks")


def _insert_iso(request, instance, dev, image):
    pool, _path = instance.proxy.iso_location(image)
    # the image shared: not inserted while a download writes it (Busy names the job)
    with claims.hold({claims.volume_key(instance.compute_id, pool, image): Claim.SHARED}), \
            audit_vm(request, instance, f"insert media {image} into {dev}"):
        instance.proxy.mount_iso(dev, image, pool)


@require_POST
@superuser_only
@serialize_instance_mutation
def mount_iso(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    image = request.POST.get("media", "")
    dev = request.POST.get("mount_iso", "")
    try:
        _insert_iso(request, instance, dev, image)
    except libvirtError as err:
        messages.error(request, err)
    return redirect(same_origin_referer(request, reverse("instances:instance", args=[pk])) + "#disks")


def _console_media(request, instance):
    """The VM's CD-ROM drives and the ISO images to choose from, for the console's CD-ROM menu. A cloud-init
    seed holds its VM's user data: only a superuser is shown those."""
    isos = [name for name in instance.media_iso if request.user.is_superuser or not name.lower().startswith("cidata-")]
    drives = [{"dev": cd["dev"], "image": cd["image"] or (cd["path"] or "").rpartition("/")[2]}
              for cd in instance.media if cd["bus"] != "usb" and not cd["leaving"]]  # an empty USB drive libvirt has not
    return JsonResponse({"drives": drives, "images": isos})


def console_media(request, pk):
    instance = get_instance(request.user, pk, perm_type="media")
    try:
        response = _console_media(request, instance)
    except libvirtError as err:
        response = JsonResponse({"detail": error_text(request, err)}, status=409)
    response["Cache-Control"] = "private, no-store"
    return response


@require_POST
@serialize_instance_mutation
def set_console_media(request, pk):
    """Insert the ISO image named media into the CD-ROM drive dev, or eject what it has when media is empty."""
    instance = get_instance(request.user, pk, perm_type="media")
    dev, image = request.POST.get("dev", ""), request.POST.get("media", "")
    if image.lower().startswith("cidata-") and not request.user.is_superuser:
        raise PermissionDenied
    try:
        if image:
            _insert_iso(request, instance, dev, image)
        else:
            with audit_vm(request, instance, f"eject media from {dev}"):
                instance.proxy.umount_iso(dev)
        return _console_media(request, instance)
    except libvirtError as err:
        return JsonResponse({"detail": error_text(request, err)}, status=409)


@require_POST
@superuser_only
def refresh_iso(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    for pool, err in instance.proxy.refresh_iso_pools().items():
        messages.error(request, _("Pool %(pool)s was not read again: %(err)s") % {"pool": pool, "err": err})
    return _back(request, pk, "disks")
