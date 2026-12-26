"""A power cut on paper: which VMs a UPS would have shut down, in which order, and whether its battery lasts for it. Nothing is asked of a VM."""
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from libvirt import libvirtError

from admin.decorators import superuser_only
from computes.models import Compute

from . import watch
from .models import Ups
from .order import LAST, _active, groups

HOST_OFF = 120  # seconds that a host may take to power off itself


def of_host(host, seconds):
    """Gives the host its steps, the last numbers first: [{place, vms}], and the most that they may take. None when it does not answer."""
    host.steps, host.most = None, 0
    if not host.status:
        return
    try:
        found = groups(host, _active(host))
    except libvirtError:
        return
    from .models import StartOrder

    places = dict(StartOrder.objects.filter(instance__compute=host).values_list("instance", "place"))
    host.steps = [{"place": place if (place := places.get(part[0][0].pk, LAST)) != LAST else None, "vms": [vm for vm, _wait in part]} for part in reversed(found)]
    host.most = seconds * len(host.steps)


def plan(ups):
    """{hosts, starts: seconds on battery when the VMs are told to shut down, left: seconds that the battery then lasts, most: seconds that the slowest host may take, spare}"""
    hosts = list(ups.hosts.order_by("name"))
    for host in hosts:
        feeds = watch.upses_of(host)
        of_host(host, max([ups.guest, *(other.guest for other in feeds)]))
        host.others = [other.name for other in feeds if other.pk != ups.pk]
    runtime = ups.runtime
    starts = [at for at in (ups.after * 60 if ups.after else None, max(0, runtime - ups.left * 60) if ups.left and runtime is not None else None) if at is not None]
    begins = min(starts) if starts else None
    most = max((host.most for host in hosts), default=0) + (HOST_OFF if ups.power_off and hosts else 0)
    left = runtime - begins if runtime is not None and begins is not None else None
    return {"hosts": hosts, "starts": begins, "left": left, "most": most, "spare": None if left is None else left - most}


@never_cache
@superuser_only
@require_GET
def page(request, pk):
    ups = get_object_or_404(Ups, pk=pk)
    if ups.enabled:
        watch.read(ups)
    return render(request, "power/practice.html", {"ups": ups, **plan(ups), "none_fed": not Compute.objects.filter(upses=ups).exists()})
