# Modified for Molnheim.
from accounts.rights import vm_rights
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters
from logs.audit import audit_vm
from vrtManager import util
from vrtManager.util import randomPasswd
from .. import utils
from ..forms import ConsoleForm
from . import get_instance, get_safe_redirect, serialize_instance_mutation


@sensitive_post_parameters()
@require_POST
@serialize_instance_mutation
def update_console(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")

    if not utils.can_manage_console(request.user, instance):
        raise PermissionDenied
    form = ConsoleForm(request.POST, instance=instance, is_superuser=request.user.is_superuser)
    if not form.is_valid():
        messages.error(request, _("Console settings were not saved: %(errors)s") % {"errors": " ".join(e for errors in form.errors.values() for e in errors)})
        return get_safe_redirect(request, default=reverse("instances:instance", args=[instance.id]) + "#vncsettings")
    console_type = form.cleaned_data["console_type"]
    if console_type not in ("", instance.config_console_type):
        with audit_vm(request, instance, f"set console type {console_type}"):
            instance.proxy.set_console_type(console_type)
    # the VNC settings, if the form takes them
    if "keymap" in form.fields:
        action = form.cleaned_data["password_action"]
        if action != "keep":
            if action == "generate":
                password = randomPasswd(8)  # the length VNC allows
            elif action == "set":
                password = form.cleaned_data["password"]
            else:
                password = ""
            try:
                with audit_vm(request, instance, "set console password" if password else "remove console password"):
                    if not instance.proxy.set_console_passwd(password):
                        raise util.OperationError("The VM has no graphics device")
            except util.OperationError:
                msg = _(
                    "Error setting console password. "
                    + "You should check that your instance have an graphic device."
                )
                messages.error(request, msg)

        if "keymap" in form.changed_data:
            # "auto" removes the keymap: the client's keys go through as they are
            keymap = form.cleaned_data["keymap"]
            # False: no graphics device, nothing changed
            with audit_vm(request, instance, "remove console keymap" if keymap == "auto" else f"set console keymap {keymap}") as entry:
                entry.skip = instance.proxy.set_console_keymap(keymap) is False

        if "listen_on" in form.changed_data:
            with audit_vm(request, instance, f"set console listen address {form.cleaned_data['listen_on']}") as entry:
                entry.skip = instance.proxy.set_console_listener_addr(form.cleaned_data["listen_on"]) is False

    return get_safe_redirect(
        request, default=reverse("instances:instance", args=[instance.id]) + "#vncsettings"
    )


def keyfile_value(value):
    """value as a GLib key file (the .vv file) reads it back: a backslash,
    a line break or a leading space would change it."""
    value = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return "\\s" + value[1:] if value.startswith(" ") else value


def getvvfile(request, pk):
    instance = get_instance(request.user, pk)
    # The .vv file contains the VNC password: same rule as the console.
    if not utils.can_open_console(request.user, instance):
        raise PermissionDenied
    response = HttpResponse(
        content="",
        content_type="application/x-virt-viewer",
        status=200,
        reason=None,
        charset="utf-8",
    )
    # the VM found by its UUID; the stored name may be stale
    with audit_vm(request, instance, "download console file"), instance.proxy.cached_reads() as proxy:
        listen = proxy.get_console_listener_addr()
        response.writelines("[virt-viewer]\n")
        response.writelines(f"type={proxy.get_console_type()}\n")
        # a console on all IPv4 or IPv6 addresses is reached through the host
        response.writelines(f"host={proxy.host if listen in ('0.0.0.0', '::') else listen}\n")
        response.writelines(f"port={proxy.get_console_port()}\n")
        response.writelines(f"title={keyfile_value(proxy.instance.name())}\n")
        # as the console page: without the permission the viewer asks for the password
        if "passwordless" in vm_rights(request.user, instance):
            response.writelines(f"password={keyfile_value(proxy.get_console_passwd() or '')}\n")
    response.writelines("enable-usbredir=1\n")
    response.writelines("disable-effects=all\n")
    response.writelines("secure-attention=ctrl+alt+ins\n")
    response.writelines("release-cursor=ctrl+alt\n")
    response.writelines("fullscreen=1\n")
    response.writelines("delete-this-file=1\n")
    response["Content-Disposition"] = 'attachment; filename="console.vv"'
    return response
