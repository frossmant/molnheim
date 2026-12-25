# Modified for Molnheim.
from admin.decorators import superuser_only
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from libvirt import VIR_DOMAIN_START_FORCE_BOOT
from logs.audit import audit_vm
from ..api.serializers import PowerOnSerializer
from ..utils import started
from . import _power_instance, get_instance, get_safe_redirect, serialize_instance_mutation


@require_POST
@serialize_instance_mutation
def poweron(request, pk):
    instance = _power_instance(request.user, pk)
    # the API passes its parsed body (data), the page its form
    options = PowerOnSerializer(data=getattr(request, "data", request.POST))
    if not options.is_valid(raise_exception=hasattr(request, "data")):  # the API answers 400
        messages.error(request, _("Invalid options: %(options)s") % {"options": ", ".join(options.errors)})
        return redirect(reverse("instances:instance", args=[instance.id]))
    if instance.is_template:
        messages.warning(request, _("Templates cannot be started."))
    elif options.validated_data["fresh"]:  # the saved state is discarded: the VM boots anew
        with audit_vm(request, instance, "power on without the saved state") as entry:
            instance.proxy.check_start_hostdevs(restore=False)
            instance.compute.refuse_start(instance.proxy.instance)  # right before the start: maintenance may begin while devices are checked
            entry.action = started(entry.action, instance.proxy.start(VIR_DOMAIN_START_FORCE_BOOT))
            instance.runs_as_saved()
    else:
        with audit_vm(request, instance, "power on") as entry:
            instance.proxy.check_start_hostdevs()
            instance.compute.refuse_start(instance.proxy.instance)
            entry.action = started(entry.action, instance.proxy.start())
            instance.runs_as_saved()

    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id])
    )


@require_POST
@serialize_instance_mutation
def powercycle(request, pk):
    instance = _power_instance(request.user, pk)
    if instance.is_template:
        messages.warning(request, _("Templates cannot be started."))
    else:
        with audit_vm(request, instance, "power cycle") as entry:
            instance.compute.refuse_start(instance.proxy.instance)  # before it stops: it would not start again
            instance.proxy.check_start_hostdevs(restore=False)  # before it stops
            instance.proxy.force_shutdown()
            try:
                entry.action = started(entry.action, instance.proxy.start())
                instance.runs_as_saved()
            except Exception:
                entry.action = "power cycle: forced off, the start failed"
                messages.warning(request, _("The VM was forced off but did not start again: it stays off."))
                raise
    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id])
    )


@require_POST
@serialize_instance_mutation
def poweroff(request, pk):
    instance = _power_instance(request.user, pk)
    with audit_vm(request, instance, "power off"):
        instance.proxy.shutdown()

    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id])
    )


@require_POST
@superuser_only
@serialize_instance_mutation
def suspend(request, pk):
    instance = get_instance(request.user, pk)
    with audit_vm(request, instance, "suspend"):
        instance.proxy.suspend()
    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id])
    )


@require_POST
@superuser_only
@serialize_instance_mutation
def resume(request, pk):
    instance = get_instance(request.user, pk)
    with audit_vm(request, instance, "resume"):
        instance.compute.refuse_start()
        instance.proxy.resume()
    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id])
    )


@require_POST
@serialize_instance_mutation
def force_off(request, pk):
    instance = _power_instance(request.user, pk)
    with audit_vm(request, instance, "force off"):
        instance.proxy.force_shutdown()
    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id])
    )
