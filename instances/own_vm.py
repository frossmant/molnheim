"""New VMs of users who are no superusers: a group's role with Create virtual machines makes them on the
hosts and in the VM groups of its inventory (accounts.rights.create_places), within the quotas. Such a VM
has one new disk, one network card and at most an ISO image of the cluster's media pool: nothing that
reaches another VM's disks or the host. own_params() makes the job's parameters; check() is the job's."""
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from libvirt import libvirtError

from accounts.rights import create_places, in_vm_group
from appsettings.settings import app_settings
from computes import pool
from computes.models import Cluster, Compute
from molnheim.middleware import error_text
from operations import claims, jobs
from operations.utils import busy_message
from storages.models import managed_pool, storage_for
from vmbackups.models import BackupTargetPool
from vrtManager import util
from vrtManager.create import cpu_choices, wvmCreate

from . import utils
from .forms import GUEST_PROFILES
from .models import Instance, sizes

# what such a VM may have; anything else in the job's parameters is refused
OWN = {"name", "compute", "arch", "machine", "vcpu", "memory", "max_memory", "hdd_size", "storage", "networks", "iso", "guest_profile",
       "firmware", "vcpu_mode", "cache_mode", "net_model", "listener_addr", "add_cdrom", "add_input", "video", "qemu_ga", "virtio",
       "vm_group", "cluster_id"}


def kept_pools(compute):
    """The names of the host's pools for ISO images and backups."""
    return set(BackupTargetPool.objects.filter(compute=compute).values_list("pool", flat=True)) | {compute.iso_pool}


def vm_pools(compute, conn):
    """The host's running pools a VM's disk may go to: not those for ISO images or backups."""
    kept = kept_pools(compute)
    return sorted(name for name in conn.get_storages(only_actives=True) if name not in kept and not managed_pool(compute, name))


def likely_pool(compute, conn, facts):
    """The pool a new VM's disk most likely belongs in: none for ISO images or backups when there is another, shared before
    local, so that another host can start the VM, and then the one with the most free space."""
    names = vm_pools(compute, conn) or list(facts)
    return min((name for name in names if name in facts), default="", key=lambda name: (facts[name]["isos"], not facts[name]["shared"], -facts[name]["free"], name))


def _connect(compute):
    return wvmCreate(compute.hostname, compute.login, compute.type)


def _cluster_of(compute):
    return Cluster.objects.filter(datacenter=compute.site_name, customer=compute.customer, name=compute.cluster).first()


def quota_of(params):
    return {"cpus": int(params["vcpu"]), "memory": int(params["max_memory"] or params["memory"]), "disk": int(params["hdd_size"])}


def check(user, params, quota=True):
    """Refuses a create job of a user who is no superuser beyond what this page makes."""
    if user is None or not user.is_active:
        raise PermissionDenied
    place = (int(params["compute"]), params.get("vm_group") or "")
    if place not in {(host.pk, path) for host, path in create_places(user)}:
        raise PermissionDenied
    if any(value for key, value in params.items() if key not in OWN):
        raise PermissionDenied
    if "," in params["networks"] or not str(params["hdd_size"]).isdecimal():
        raise PermissionDenied
    compute = Compute.objects.get(pk=place[0])
    if params["storage"] not in vm_pools(compute, _connect(compute)):
        raise PermissionDenied
    if quota:
        adds = quota_of(params)
        exceeded = utils.check_user_quota(user, 1, adds["cpus"], adds["memory"], adds["disk"],
                                          place=Instance(compute=compute, vm_group=place[1]))
        if exceeded == utils.QUOTA_UNVERIFIED:
            raise util.OperationError(utils.QUOTA_UNVERIFIED_TEXT)
        if exceeded:
            raise util.OperationError(_("%(quota)s: cannot create %(name)s"), quota=utils.quota_message(exceeded), name=params["name"])


class OwnVMForm(forms.Form):
    """The page's fields, with the choices of the host chosen."""
    name = forms.RegexField(r"^[a-zA-Z0-9._-]+$", label=gettext_lazy("Name"), max_length=64, error_messages={
        "invalid": gettext_lazy("The name of the virtual machine must not contain any special characters")})
    guest_profile = forms.ChoiceField(label=gettext_lazy("Operating system"), choices=GUEST_PROFILES, initial="linux")
    vcpu = forms.IntegerField(label=gettext_lazy("vCPUs"), min_value=1, initial=2)
    memory = forms.DecimalField(label=gettext_lazy("Memory (GiB)"), min_value=0.25, max_value=65536, decimal_places=2, initial=2)
    hdd_size = forms.IntegerField(label=gettext_lazy("Disk (GiB)"), min_value=1, max_value=99999999, initial=20)
    storage = forms.ChoiceField(label=gettext_lazy("Storage pool"))
    networks = forms.ChoiceField(label=gettext_lazy("Network"))
    iso = forms.ChoiceField(label=gettext_lazy("Install from ISO image"), required=False)

    def __init__(self, *args, pools, networks, isos, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["storage"].choices = [(name, name) for name in pools]
        self.fields["networks"].choices = [(name, name) for name in networks]
        self.fields["iso"].choices = [("", "—"), *((f"{pool}/{name}", name) for pool, name in isos)]
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field, forms.ChoiceField) else "form-control"
        self.fields["memory"].widget.attrs["step"] = "0.25"


def media(compute, conn):
    """[(pool, ISO image)] of the cluster's media pool."""
    chosen = storage_for(compute)
    if not chosen or not chosen.media or chosen.media not in conn.get_storages(only_actives=True):
        return []
    return [(chosen.media, name) for name in sorted(conn.get_storage(chosen.media).listVolumes())
            if name.lower().endswith(".iso") and not name.lower().startswith("cidata-")]


def default_machine(conn, arch):
    machine, offered = app_settings.INSTANCE_MACHINE_DEFAULT_TYPE, conn.get_machine_types(arch)
    return machine if machine in offered else "q35" if "q35" in offered else offered[0]


def own_params(compute, vm_group, conn, data):
    """The create job's parameters: the form's fields, and the settings the new VM page starts with."""
    from .views import CDROM_BUSES

    arch = app_settings.INSTANCE_ARCH_DEFAULT_TYPE
    machine = default_machine(conn, arch)
    buses = [bus for bus in conn.get_disk_bus_types(arch, machine) if bus in CDROM_BUSES]
    cdrom = app_settings.INSTANCE_CDROM_ADD
    modes = cpu_choices(conn.get_dom_capabilities(arch, machine))
    mode = app_settings.INSTANCE_CPU_DEFAULT_MODE
    videos, video = conn.get_video_models(arch, machine), app_settings.INSTANCE_VIDEO_DEFAULT_TYPE
    models, model = conn.get_network_models(arch), app_settings.INSTANCE_NIC_DEFAULT_TYPE
    firmwares, firmware = conn.get_firmwares(arch, machine), app_settings.INSTANCE_FIRMWARE_DEFAULT_TYPE
    memory = int(data["memory"] * 1024)
    params = {
        "name": data["name"], "compute": compute.pk, "arch": arch, "machine": machine, "guest_profile": data["guest_profile"],
        "vcpu": data["vcpu"], "memory": memory, "max_memory": memory, "hdd_size": data["hdd_size"], "storage": data["storage"],
        "networks": data["networks"], "iso": data["iso"], "vcpu_mode": mode if mode in modes else next(iter(modes)),
        "cache_mode": app_settings.INSTANCE_VOLUME_DEFAULT_CACHE, "net_model": model if model in models else "virtio",
        "listener_addr": "127.0.0.1",
        "add_cdrom": cdrom if cdrom in buses else (buses[0] if buses else "None"),
        "add_input": app_settings.INSTANCE_INPUT_DEFAULT_DEVICE, "video": video if video in videos else videos[0],
        "firmware": firmware if firmware in firmwares else "", "qemu_ga": True, "virtio": bool(conn.is_supports_virtio(arch, machine))}
    if vm_group:
        params.update(vm_group=vm_group, cluster_id=_cluster_of(compute).pk)
    return params


def new_vm(request):
    """The New virtual machine page of a user who is no superuser (who has the wizard)."""
    if request.user.is_superuser:
        return redirect("instances:index")
    places = {f"{host.pk}:{path}": (host, path) for host, path in create_places(request.user)}
    if not places:
        raise PermissionDenied
    chosen = request.POST.get("place") or request.GET.get("place") or next(iter(places))
    if chosen not in places:
        raise PermissionDenied
    compute, path = places[chosen]
    context = {"places": [(key, f"{host.name} · {group}" if group else host.name) for key, (host, group) in places.items()],
               "chosen": chosen}
    cluster = _cluster_of(compute) if path else None
    context["shares"] = [(group, max(0, share["most"] - share["memory"]) * 1024 if share["most"] else None, max(0, share["most_cpus"] - share["cpus"]) if share["most_cpus"] else None)
                         for group, share in (pool.shares(cluster).items() if cluster else ()) if in_vm_group(path, group)]
    try:
        conn = _connect(compute)
        pools, networks = vm_pools(compute, conn), sorted(conn.get_networks())
        if not pools or not networks:
            raise util.OperationError(_("This host has no storage pool or network for a new VM: ask an administrator."))
        form = context["form"] = OwnVMForm(request.POST or None, pools=pools, networks=networks, isos=media(compute, conn))
        context["flavors"] = sizes(_cluster_of(compute))
        if form.is_valid():
            op = jobs.submit("instance.create", request.user, own_params(compute, path, conn, form.cleaned_data),
                             request.POST.get("submission_key", ""))
            jobs.remember_job(request, op)
            messages.success(request, _("The virtual machine is being made; it is in the list when its job is done."))
            return redirect(reverse("instances:index"))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    return render(request, "instances/new_vm.html", context)
