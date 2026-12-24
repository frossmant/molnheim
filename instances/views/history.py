"""The saved settings of a VM as they were (models.SavedConfig): what changed since, and rolling settings back."""
import difflib

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from libvirt import libvirtError

from admin.decorators import superuser_only
from instances.drift import seen, told
from instances.models import SavedConfig
from logs.audit import audit_vm
from molnheim.middleware import error_text, panel_page
from vrtManager.instance.drift import drift
from vrtManager.instance.keep import key_of, restorable

from . import get_instance, serialize_instance_mutation


def _rows(older, saved):
    """(the differences of the two definitions, whether those of disks may be rolled back)."""
    return drift(older, saved, exact=True), restorable(older, saved)


@panel_page
@never_cache
@superuser_only
@require_GET
def history(request, pk):
    vm = get_instance(request.user, pk)
    context = {"vm": vm, "error": ""}
    try:
        saved = vm.inst_xml
        SavedConfig.note(vm, saved)
    except libvirtError as err:
        saved, context["error"] = None, error_text(request, err)
    versions = list(vm.saved_configs.all())
    for number, version in enumerate(versions):
        before = versions[number + 1] if number + 1 < len(versions) else None
        # what the version changed: a change drift does not compare is in the XML alone
        version.changes = told(drift(version.xml, before.xml, exact=True)) if before else []
        version.current, version.first = number == 0, before is None
    context["versions"] = versions
    if request.GET.get("version") and saved is not None:
        chosen = get_object_or_404(SavedConfig, instance=vm, pk=request.GET["version"] if request.GET["version"].isdecimal() else 0)
        rows, disks = _rows(chosen.xml, saved)
        shown = told(rows)
        for row in shown:
            row["fixed"] = row["key"].startswith("disk:") and not disks
        context.update(chosen=chosen, rows=shown, seen=seen(rows), kept_disks=any(row["fixed"] for row in shown),
                       may_restore=not vm.compute.read_only and any(not row["fixed"] for row in shown),
                       xml="\n".join(difflib.unified_diff(chosen.xml.splitlines(), SavedConfig.clean_xml(saved).splitlines(),
                                                          _("This version"), _("Saved now"), lineterm="")))
    return render(request, "instances/history.html", context)


@require_POST
@superuser_only
@serialize_instance_mutation
def restore_settings(request, pk, kept):
    vm = get_instance(request.user, pk, perm_type="change")
    chosen = get_object_or_404(SavedConfig, instance=vm, pk=kept)
    keys = set(request.POST.getlist("keep"))
    back = redirect("instances:history", pk)
    if not keys:
        messages.error(request, _("Choose at least one setting"))
        return back
    saved = vm.inst_xml
    rows, _disks = _rows(chosen.xml, saved)
    if request.POST.get("seen") != seen(rows) or not keys <= {key_of(row) for row in rows}:
        messages.error(request, _("The VM's settings changed meanwhile; review them again"))
        return back
    if any(key.startswith("disk:") for key in keys):  # one file under two names, else
        keys |= {key_of(row) for row in rows if row[0] == "disk"}
    names = ", ".join(f"{key_of(row).removesuffix(':')} {row[3] or '-'} -> {row[2] or '-'}" for row in rows if key_of(row) in keys)
    try:
        SavedConfig.note(vm, saved)
        with audit_vm(request, vm, f"roll back settings to {chosen.at:%Y-%m-%d %H:%M} UTC: {names}"):
            vm.proxy.restore_settings(sorted(keys), chosen.xml, saved)
    except libvirtError as err:
        messages.error(request, error_text(request, err))
        return back
    text = ngettext("%(count)s setting rolled back.", "%(count)s settings rolled back.", len(keys)) % {"count": len(keys)}
    if vm.proxy.get_status() != 5:
        text += " " + _("The VM uses it after it is shut down and started again.")
    messages.success(request, text)
    return back
