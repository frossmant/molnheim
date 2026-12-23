# Modified for Molnheim.
import difflib
from admin.decorators import superuser_only
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
from libvirt import libvirtError
from logs.audit import audit_vm
from lxml import etree
from operations import claims, jobs
from operations.utils import busy_message
from molnheim.middleware import error_text
from vrtManager import util
from vrtManager.nodedevs import check_hostdevs
from .. import utils
from . import _back, _hostdevs_of, _is_int, get_instance, quota_refused, serialize_compute_mutation, serialize_instance_mutation, serialize_user_quota


@require_POST
@serialize_user_quota
@serialize_instance_mutation
def resizevm_cpu(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    vcpu = instance.proxy.get_vcpu()

    new_vcpu = request.POST.get("vcpu", "")
    new_cur_vcpu = request.POST.get("cur_vcpu", "")
    if not _is_int(new_vcpu) or not _is_int(new_cur_vcpu) or int(new_cur_vcpu) < 1:
        messages.error(request, _("Enter a whole number of vCPUs"))
        return redirect(reverse("instances:instance", args=[instance.id]) + "#resize")
    # a running VM would get them only at its next start, past the quota counted now
    if instance.proxy.instance.isActive():
        messages.error(request, _("Shut off the VM to change its vCPUs"))
        return redirect(reverse("instances:instance", args=[instance.id]) + "#resize")
    if int(new_cur_vcpu) > int(new_vcpu):
        messages.error(request, _("The current vCPUs cannot be more than the maximum"))
        return redirect(reverse("instances:instance", args=[instance.id]) + "#resize")

    quota_msg = utils.check_user_quota(
        request.user, 0, int(new_vcpu) - vcpu, 0, 0
    )
    if not request.user.is_superuser and quota_msg:
        msg = quota_refused(quota_msg, gettext_noop("%(quota)s: cannot resize the CPU of '%(instance_name)s'."),
                            instance_name=instance.name)
        messages.error(request, msg)
    else:
        cur_vcpu = new_cur_vcpu
        vcpu = new_vcpu
        with audit_vm(request, instance, f"set vCPUs to {cur_vcpu} (maximum {vcpu})"):
            instance.proxy.resize_cpu(cur_vcpu, vcpu)
        messages.success(request, _("vCPUs set to %(cur)s (maximum %(max)s)") % {"cur": cur_vcpu, "max": vcpu})
    return redirect(reverse("instances:instance", args=[instance.id]) + "#resize")


@require_POST
@serialize_user_quota
@serialize_instance_mutation
def resize_memory(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    memory = instance.proxy.get_memory()

    new_memory = request.POST.get("memory", "")
    new_cur_memory = request.POST.get("cur_memory", "")
    # The quota charges the maximum. An active VM keeps it (resize_mem changes
    # only the current memory there); pass the current maximum, so a VM that
    # shuts down meanwhile does not get an unchecked one.
    if instance.proxy.instance.isActive():
        new_memory = memory
    if not _is_int(new_memory) or not _is_int(new_cur_memory) or int(new_cur_memory) < 1:
        messages.error(request, _("Enter a whole number for memory"))
        return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_mem")
    if int(new_cur_memory) > int(new_memory):
        messages.error(request, _("The current memory cannot be more than the maximum"))
        return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_mem")
    quota_msg = utils.check_user_quota(request.user, 0, 0, int(new_memory) - memory, 0)
    if not request.user.is_superuser and quota_msg:
        msg = quota_refused(quota_msg, gettext_noop("%(quota)s: cannot resize the memory of '%(instance_name)s'."),
                            instance_name=instance.name)
        messages.error(request, msg)
    else:
        with audit_vm(request, instance, f"set memory to {new_cur_memory} MiB (maximum {new_memory} MiB)"):
            instance.proxy.resize_mem(new_cur_memory, new_memory)
        messages.success(request, _("Memory set to %(cur)s MiB (maximum %(max)s MiB)") % {
            "cur": new_cur_memory, "max": new_memory})

    return redirect(reverse("instances:instance", args=[instance.id]) + "#resizevm_mem")


# the PCIe slots the Add slots button adds at a time
PCIE_SLOTS_ADDED = 4


@require_POST
@superuser_only
@serialize_instance_mutation
def add_pcie_slots(request, pk):
    """Free PCIe slots for devices added later: a running VM gets them at its next start."""
    instance = get_instance(request.user, pk, perm_type="change")
    if instance.pcie_slots is None:
        messages.error(request, _("The VM's machine has no PCIe slots to add"))
        return _back(request, pk, "disks")
    with audit_vm(request, instance, f"add {PCIE_SLOTS_ADDED} PCIe slots"):
        instance.proxy.add_pcie_slots(PCIE_SLOTS_ADDED)
    if instance.proxy.get_status() == 5:
        messages.success(request, _("%(count)s PCIe slots added") % {"count": PCIE_SLOTS_ADDED})
    else:
        messages.success(request, _("%(count)s PCIe slots added: the VM gets them at its next start")
                         % {"count": PCIE_SLOTS_ADDED})
    return _back(request, pk, "disks")


@require_POST
@superuser_only
def rename_vm(request, pk):
    try:
        op = jobs.submit("instance.rename", request.user, {"instance": pk, "name": request.POST.get("name", "")},
                         request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except jobs.SubmissionConflict as err:
        messages.error(request, str(err))
    except libvirtError as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return _back(request, pk, "settings")


@require_POST
@superuser_only
def fstrim(request, pk):
    """Queue a trim of the running VM's file systems (instance.fstrim): the job panel shows it."""
    get_instance(request.user, pk)
    try:
        op = jobs.submit("instance.fstrim", request.user, {"instance": pk}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except jobs.SubmissionConflict as err:
        messages.error(request, str(err))
    except libvirtError as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return _back(request, pk, "disks")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_vcpu(request, pk):
    instance = get_instance(request.user, pk)
    id = request.POST.get("id", "")
    enabled = request.POST.get("set_vcpu", "") == "True"
    with audit_vm(request, instance, f"{'enable' if enabled else 'disable'} vCPU {id}"):
        instance.proxy.set_vcpu(id, 1 if enabled else 0)
    return _back(request, pk, "resize")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_vcpu_hotplug(request, pk):
    instance = get_instance(request.user, pk)
    status = True if request.POST.get("vcpu_hotplug", "False") == "True" else False
    with audit_vm(request, instance, f"{'enable' if status else 'disable'} vCPU hot-plug"):
        instance.proxy.set_vcpu_hotplug(status)
    return _back(request, pk, "resize")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_autostart(request, pk):
    instance = get_instance(request.user, pk)
    if instance.is_template:
        messages.error(request, _("Templates cannot be started."))
        return _back(request, pk, "boot_opt")
    with audit_vm(request, instance, "enable autostart"):
        instance.compute.refuse_start()  # it would start there when the host boots
        instance.proxy.set_autostart(1)
    return _back(request, pk, "boot_opt")


@require_POST
@superuser_only
@serialize_instance_mutation
def unset_autostart(request, pk):
    instance = get_instance(request.user, pk)
    with audit_vm(request, instance, "disable autostart"):
        instance.proxy.set_autostart(0)
    return _back(request, pk, "boot_opt")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_bootmenu(request, pk):
    instance = get_instance(request.user, pk)
    with audit_vm(request, instance, "enable boot menu"):
        instance.proxy.set_bootmenu(1)
    return _back(request, pk, "boot_opt")


@require_POST
@superuser_only
@serialize_instance_mutation
def unset_bootmenu(request, pk):
    instance = get_instance(request.user, pk)
    with audit_vm(request, instance, "disable boot menu"):
        instance.proxy.set_bootmenu(0)
    return _back(request, pk, "boot_opt")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_bootorder(request, pk):
    instance = get_instance(request.user, pk)
    bootorder = request.POST.get("bootorder", "")
    if not bootorder:
        messages.error(request, _("Add at least one device to the boot order."))
        return _back(request, pk, "boot_opt")
    order_list = {}
    for idx, val in enumerate(bootorder.split(",")):
        dev_type, _sep, dev = val.partition(":")
        if not dev:
            messages.error(request, _("Invalid Device Type for boot order"))
            return _back(request, pk, "boot_opt")
        order_list[idx] = {"type": dev_type, "dev": dev}
    try:
        with audit_vm(request, instance, "change boot order"):
            instance.proxy.set_bootorder(order_list)
    except util.OperationError as err:
        messages.error(request, err)
        return _back(request, pk, "boot_opt")

    if instance.proxy.get_status() != 5:
        messages.success(request, _("Boot order changed. It applies at the next start."))
    else:
        messages.success(request, _("Boot order changed successfully."))
    return _back(request, pk, "boot_opt")


@require_POST
@superuser_only
@serialize_compute_mutation  # the whole compute: the XML may give the VM a host device
def change_xml(request, pk):
    """
    The XML editor's dialog: without confirm, the lines the edited XML changes
    in the persistent definition, to review; with confirm, the edited XML is
    defined. A running VM uses it at its next start.
    Only over the definition the editor was opened with (base), so a change
    made since is not overwritten, and only with the VM's UUID, by which
    libvirt finds the VM to define. A form posts its line breaks as CRLF. A
    refusal comes back to the dialog and the edited XML stays in the editor.
    """
    instance = get_instance(request.user, pk)
    new_xml = request.POST.get("inst_xml", "").replace("\r\n", "\n")
    if not new_xml.strip():
        return JsonResponse({"error": _("The XML is empty")}, status=400)
    try:
        uuid = util.get_xml_path(new_xml, "/domain/uuid")
    except util.etree.Error as err:
        return JsonResponse({"error": _("The XML is not well-formed: %(error)s") % {"error": err}}, status=400)
    if (uuid or "").strip().lower() != instance.uuid:
        return JsonResponse({"error": _("The XML must keep the VM's UUID %(uuid)s.") % {"uuid": instance.uuid}},
                            status=400)
    current = instance.inst_xml
    if request.POST.get("base", "").replace("\r\n", "\n") != current:
        return JsonResponse({"error": _("The definition has changed since the editor was opened. "
                                         "Reload the page to edit the current one.")}, status=409)
    if "confirm" not in request.POST:
        diff = difflib.unified_diff(current.splitlines(), new_xml.splitlines(), "current", "new", lineterm="")
        return JsonResponse({"diff": list(diff)})
    shut_off = instance.proxy.get_status() == 5
    new_tree = util.xml_tree(new_xml)
    try:
        with audit_vm(request, instance, "change XML"):
            # host devices given or changed are checked as the Host devices tab checks them
            if _hostdevs_of(new_tree) != _hostdevs_of(etree.fromstring(current)):
                check_hostdevs(instance.proxy, instance.name, [new_tree])
            instance.proxy._defineXML(new_xml)
    except libvirtError as err:
        return JsonResponse({"error": error_text(request, err)}, status=400)
    if shut_off:
        messages.success(request, _("The XML definition was saved."))
    else:
        messages.success(request, _("The XML definition was saved; the VM uses it from its next start."))
    return JsonResponse({"saved": True})

@require_POST
@superuser_only
@serialize_instance_mutation
def set_guest_agent(request, pk):
    instance = get_instance(request.user, pk)
    status = request.POST.get("guest_agent")
    if status == "True":
        with audit_vm(request, instance, "add guest agent channel"):
            instance.proxy.add_guest_agent()
    if status == "False":
        with audit_vm(request, instance, "remove guest agent channel"):
            instance.proxy.remove_guest_agent()
    return _back(request, pk, "options")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_rng(request, pk):
    instance = get_instance(request.user, pk)
    enabled = bool(request.POST.get("rng"))
    try:
        with audit_vm(request, instance, "add RNG device" if enabled else "remove RNG device"):
            instance.proxy.set_rng(enabled)
    except util.OperationError as err:
        messages.error(request, err)
    return _back(request, pk, "options")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_tpm(request, pk):
    instance = get_instance(request.user, pk)
    enabled = bool(request.POST.get("tpm"))
    try:
        with audit_vm(request, instance, "add TPM" if enabled else "remove TPM"):
            instance.proxy.set_tpm(enabled)
    except util.OperationError as err:
        messages.error(request, err)
    return _back(request, pk, "options")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_on_crash(request, pk):
    instance = get_instance(request.user, pk)
    action = request.POST.get("on_crash", "")
    try:
        with audit_vm(request, instance, f"set crash action {action}"):
            instance.proxy.set_on_crash(action)
    except util.OperationError as err:
        messages.error(request, err)
    return _back(request, pk, "options")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_video_model(request, pk):
    instance = get_instance(request.user, pk)
    video_model = request.POST.get("video_model", "vga")
    with audit_vm(request, instance, f"set video model {video_model}"):
        instance.proxy.set_video_model(video_model)
    return _back(request, pk, "options")
