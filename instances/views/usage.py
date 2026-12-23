"""The kept use of VMs over time (instances.usage): one's on its Performance tab, several beside each other."""
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from accounts.rights import visible_vms, vm_rights
from ..usage import HOURS, series
from . import get_instance

COMPARED = 8  # as many as have colours that are told apart


def _hours(request):
    value = request.GET.get("hours", "")
    return int(value) if value in {str(hours) for hours in HOURS} else HOURS[0]


@never_cache
@require_GET
def usage(request, pk):
    vm = get_instance(request.user, pk, perm_type="details")
    hours = _hours(request)
    return JsonResponse({"name": vm.name, "hours": hours, "points": series(vm, hours)})


@never_cache
@require_GET
def compare(request):
    vms = [vm for vm in visible_vms(request.user).filter(is_template=False).order_by("name")
           if "details" in (vm_rights(request.user, vm) or ())]
    if not vms:
        raise Http404
    chosen = {value for value in request.GET.getlist("vm") if value.isascii() and value.isdigit()}
    return render(request, "instances/compare.html", {
        "vms": vms, "chosen": [vm for vm in vms if str(vm.pk) in chosen][:COMPARED], "most": COMPARED,
        "hours": _hours(request), "ranges": HOURS})
