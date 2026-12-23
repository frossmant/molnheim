"""Disks and network cards for users with the hardware right who are no superusers: a new disk in a VM
storage pool, within the quotas, and a card on a network of the host, with the panel's defaults for all
else. Each works out the form of a superuser's action from few checked values and runs that action, so
no file, volume or option of the host can be named."""
import re

from django.contrib import messages
from django.http import QueryDict
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST

from appsettings.settings import app_settings
from vrtManager.create import wvmCreate

from instances.templatetags.vm_states import disk_seen
from .. import utils
from ..own_vm import vm_pools
from . import _back, get_instance, quota_refused, serialize_compute_mutation, serialize_instance_mutation, serialize_user_quota
from .network import add_network_action, delete_network_action
from .storage import add_new_vol_action, delete_vol_action

TAB = "own-hardware"


def _conn(instance):
    compute = instance.compute
    return wvmCreate(compute.hostname, compute.login, compute.password, compute.type)


def _as(request, **fields):
    """The request with these form fields in place of its own, for a superuser's action."""
    form = QueryDict(mutable=True)
    form.update(fields)
    request.POST = form
    return request


@require_POST
@serialize_user_quota
@serialize_instance_mutation
def add_disk(request, pk):
    instance = get_instance(request.user, pk, perm_type="hardware")
    size, pool = request.POST.get("size", ""), request.POST.get("pool", "")
    if not re.fullmatch(r"[1-9][0-9]{0,7}", size):
        messages.error(request, _("Enter a positive disk size in GiB."))
        return _back(request, pk, TAB)
    conn = _conn(instance)
    if pool not in vm_pools(instance.compute, conn):
        messages.error(request, _("Choose a storage pool"))
        return _back(request, pk, TAB)
    if not request.user.is_superuser and (exceeded := utils.check_user_quota(request.user, 0, 0, 0, int(size), vm=instance)):
        messages.error(request, quota_refused(exceeded, gettext_noop("%(quota)s: cannot add a disk to '%(instance_name)s'."),
                                              instance_name=instance.name))
        return _back(request, pk, TAB)
    storage = conn.get_storage(pool)
    storage.refresh(0)
    taken = {name.partition(".")[0] if name.count(".") == 1 else name.rpartition(".")[0] for name in storage.listVolumes()} | set(storage.listVolumes())
    base = re.sub(r"[^a-zA-Z0-9_-]", "-", instance.name)
    name = next(f"{base}-disk{n}" for n in range(2, 10000) if f"{base}-disk{n}" not in taken)
    return add_new_vol_action(_as(
        request, storage=pool, name=name, size=size, format=app_settings.INSTANCE_VOLUME_DEFAULT_FORMAT,
        bus=app_settings.INSTANCE_VOLUME_DEFAULT_BUS, cache=app_settings.INSTANCE_VOLUME_DEFAULT_CACHE), pk, TAB)


@require_POST
@serialize_compute_mutation
def remove_disk(request, pk):
    """The disk and its volume go: a volume left behind would count in no quota."""
    instance = get_instance(request.user, pk, perm_type="hardware")
    # the page shows a mark of the disk's file, not its path: the disk it was, not another one there since
    disk = next((disk for disk in instance.config_disks if disk["dev"] == request.POST.get("dev")
                 and disk_seen(disk) == request.POST.get("disk_seen")), None)
    if disk is None:
        messages.error(request, _("Disk %(dev)s has changed since the page was loaded; reload the page") % {"dev": request.POST.get("dev", "")})
        return _back(request, pk, TAB)
    return delete_vol_action(_as(request, dev=disk["dev"], path=disk["path"] or ""), pk, TAB)


@require_POST
@serialize_instance_mutation
def add_card(request, pk):
    instance = get_instance(request.user, pk, perm_type="hardware")
    network = request.POST.get("network", "")
    if not network or network not in (conn := _conn(instance)).get_networks():
        messages.error(request, _("No network selected"))
        return _back(request, pk, TAB)
    # an administrator's network filter on the VM's cards holds for this one too
    filters = {card.get("filterref") for card in instance.config_networks} - {None, ""}
    model = app_settings.INSTANCE_NIC_DEFAULT_TYPE
    fields = {"add-net-network": f"net:{network}", "add-net-mac": utils.get_random_mac_address(),
              "add-net-model": model if model in conn.get_network_models(instance.arch) else "virtio"}
    if filters:
        fields["add-net-nwfilter"] = sorted(filters)[0]
    return add_network_action(_as(request, **fields), pk, TAB)


@require_POST
@serialize_instance_mutation
def remove_card(request, pk):
    instance = get_instance(request.user, pk, perm_type="hardware")
    mac = request.POST.get("mac", "")
    if mac not in {card["mac"] for card in instance.networks + instance.config_networks}:
        messages.error(request, _("No network selected"))
        return _back(request, pk, TAB)
    return delete_network_action(_as(request, delete_network=mac), pk, TAB)
