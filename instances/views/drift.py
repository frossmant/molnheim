"""Saves chosen settings of a running VM that differ from its saved ones (vrtManager.instance.keep)."""
from django.contrib import messages
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from libvirt import libvirtError

from admin.decorators import superuser_only
from instances.models import SavedConfig
from logs.audit import audit_vm
from molnheim.middleware import error_text
from vrtManager.instance.keep import key_of

from . import _back, get_instance, serialize_instance_mutation


@require_POST
@superuser_only
@serialize_instance_mutation
def keep_running(request, pk):
    vm = get_instance(request.user, pk, perm_type="change")
    chosen = set(request.POST.getlist("keep"))
    if not chosen:
        messages.error(request, _("Choose at least one setting"))
        return _back(request, pk, "vm-notifications")
    rows = vm.drift_rows or []
    # only what the page showed: neither the running VM nor its saved settings changed since
    if vm.is_template or request.POST.get("seen") != vm.drift_seen or not chosen <= {key_of(row) for row in rows}:
        messages.error(request, _("The VM's settings changed meanwhile; review them again"))
        return _back(request, pk, "vm-notifications")
    names = ", ".join(f"{key_of(row).removesuffix(':')} {row[3] or '-'} -> {row[2] or '-'}" for row in rows if key_of(row) in chosen)
    try:
        SavedConfig.note(vm, vm.inst_xml)  # what is overwritten can be rolled back
        with audit_vm(request, vm, f"save the running settings: {names}"):
            vm.proxy.keep_running(sorted(chosen), vm.inst_xml)
    except libvirtError as err:
        messages.error(request, error_text(request, err))
        return _back(request, pk, "vm-notifications")
    messages.success(request, ngettext("%(count)s running setting saved.", "%(count)s running settings saved.",
                                       len(chosen)) % {"count": len(chosen)})
    return _back(request, pk, "vm-notifications")
