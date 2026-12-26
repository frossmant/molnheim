# Modified for Molnheim.
from accounts.models import UserSSHKey
from admin.decorators import superuser_only
from appsettings.settings import app_settings
from computes.models import Cluster, Compute
from computes import inventory as fleet_tree
from urllib.parse import urlencode
from computes.utils import libvirt_compute_lock, refresh_instance_database
from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from libvirt import libvirtError
from computes import pool, spare
from logs.audit import audit
from operations import claims, jobs
from operations.utils import busy_message
from molnheim.middleware import error_text, leave_panel, panel_steps, same_origin_referer
from vrtManager import util
from vrtManager.create import cpu_choices, wvmCreate
from vrtManager.nodedevs import check_hostdevs
from ..forms import FlavorForm, NewVMForm
from ..setup import tag_names
from ..models import CloudTemplate, Flavor, Instance, sizes
from . import CDROM_BUSES, from_script, get_safe_redirect


def folder_params(request):
    params = {}
    if request.GET.get("group"):
        params = {"vm_group": request.GET["group"], "cluster_id": request.GET.get("cluster_id", "")}
    if request.GET.get("apart", "").isdecimal():
        params["apart"] = request.GET["apart"][:18]
    return params


def in_maintenance(request, compute):
    """Back to the page it was asked from (else the host's VM list), saying
    why, when the host a VM is made on is in maintenance."""
    try:
        compute.refuse_new_vms()
    except util.OperationError as err:
        messages.error(request, str(err))
        return redirect(same_origin_referer(request, reverse("instances", args=[compute.pk])))
    return None


@superuser_only
@panel_steps
def create_instance_select_type(request, compute_id):
    compute = get_object_or_404(Compute, pk=compute_id)
    if refused := in_maintenance(request, compute):
        return refused

    conn = wvmCreate(compute.hostname, compute.login, compute.type)
    instances = conn.get_instances()
    all_hypervisors = conn.get_hypervisors_machines()

    supported_arch = [
        "x86_64",
        "i686",
        "aarch64",
        "armv7l",
        "ppc64",
        "ppc64le",
        "s390x",
    ]
    hypervisors = [hpv for hpv in all_hypervisors.keys() if hpv in supported_arch]

    # the usual machine needs no page of its own: ?machine=1 asks for this one, with the other machines, the templates and XML
    arch, machine = app_settings.INSTANCE_ARCH_DEFAULT_TYPE, app_settings.INSTANCE_MACHINE_DEFAULT_TYPE
    if request.method == "GET" and "machine" not in request.GET and arch in hypervisors and machine in all_hypervisors[arch]:
        query = request.GET.urlencode()
        return redirect(reverse("instances:create_instance", args=[compute.pk, arch, machine]) + (f"?{query}" if query else ""))

    # a refused definition comes back in the editor, its reason beside it
    xml, xml_error = "", None
    if request.method == "POST" and "create_xml" in request.POST:
        xml = request.POST.get("dom_xml", "")
        try:
            name = util.get_xml_path(xml, "/domain/name")
            if not name:
                xml_error = _("The XML has no name")
            elif name in instances:
                xml_error = _("A virtual machine with this name already exists")
            else:
                with libvirt_compute_lock(compute):
                    with audit(request, compute, f"VM {name}", "define from XML", instance=name) as entry:
                        compute.refuse_new_vms()  # put in maintenance since the page was opened
                        check_hostdevs(conn, name, [util.xml_tree(xml)])
                        from instances.jobs import check_vm_folder, join_rule
                        folder = folder_params(request)
                        check_vm_folder(compute, folder)
                        spare.refuse_new(compute, (size := pool.size_of(xml))[0] >> 10, cpus=size[1])
                        conn._defineXML(xml)
                        refresh_instance_database(compute)
                        instance = compute.instance_set.get(name=name)
                        entry.uuid = instance.uuid
                        join_rule(instance, folder)
                        if folder.get("vm_group"):
                            instance.vm_group = folder["vm_group"]
                            instance.save(update_fields=["vm_group"])
                            entry.action += f" in {instance.vm_group}"
                return leave_panel(request, reverse("instances:instance", args=[instance.id]))
        except util.etree.Error as err:
            xml_error = _("The XML is not well-formed: %(error)s") % {"error": err}
        except util.OperationError as err:
            xml_error = error_text(request, err)
        except libvirtError as err:
            xml_error = _("libvirt Error - %(exception)s") % {"exception": error_text(request, err)}

    return render(request, "create_instance_w1.html", {
        "compute": compute,
        "blueprints": Instance.objects.filter(compute=compute, is_template=True).order_by("name"),
        "hypervisors": hypervisors,
        "default_arch": app_settings.INSTANCE_ARCH_DEFAULT_TYPE,
        "default_machine": app_settings.INSTANCE_MACHINE_DEFAULT_TYPE,
        "xml": xml,
        "xml_error": xml_error,
    })


# the create form's disk sources: (value, title, help)
DISK_SOURCES = [
    ("new", gettext_lazy("New disk"), gettext_lazy("An empty disk of the size you set")),
    ("existing", gettext_lazy("Import existing volumes"), gettext_lazy("Attach disks in place or copy them into a pool")),
    ("template", gettext_lazy("Clone from template"), gettext_lazy("A copy of a template volume")),
]


def refused_lists(post):
    """The volume pool, volumes and networks of a refused create form as
    submitted, for the page to rebuild them."""
    images = post["images"].split(",") if post.get("images") else []
    caches = post.getlist("image_cache")
    models, filters = post.getlist("net_model"), post.getlist("nwfilter")
    networks = post["networks"].split(",") if post.get("networks") else []
    macs = post.get("mac", "").split(",")
    return {
        "pool": post.get("storage-control", ""),
        "disks": [{"volume": image, "device": post.get(f"device{i}", ""), "bus": post.get(f"bus{i}", ""),
                   **({"cache": caches[i]} if i < len(caches) else {})}
                  for i, image in enumerate(images)],
        "networks": [{"name": network, "mac": macs[i] if i < len(macs) else "",
                      **({"model": models[i]} if len(models) > 1 and i < len(models) else {}),
                      **({"filter": filters[i]} if len(filters) > 1 and i < len(filters) else {})}
                     for i, network in enumerate(networks)],
    }


@superuser_only
@panel_steps
def create_instance(request, compute_id, arch, machine):
    compute = get_object_or_404(Compute, pk=compute_id)
    if refused := in_maintenance(request, compute):
        return refused
    vm_form = None
    refused = False
    disk_source = request.POST.get("disk_source", "new")
    if disk_source not in [value for value, _title, _help in DISK_SOURCES]:
        disk_source = "new"
    context = {
        "compute": compute,
        "compute_id": compute_id,
        "arch": arch,
        "machine": machine,
        "extra_disks": request.POST.getlist("extra_disk"),
        "extra_units": request.POST.getlist("extra_unit"),
        "extra_cache": request.POST.getlist("extra_cache"),
        "selected_devices": request.POST.getlist("host_devices"),
        "flavors": sizes(Cluster.of(compute)),
        "disk_sources": DISK_SOURCES,
        "disk_source": disk_source,
        "storages": [],  # not read: the page has no pool or network to offer
        "networks": [],
    }

    try:
        conn = wvmCreate(
            compute.hostname,
            compute.login,
            compute.type
        )

        if request.method == "GET" and "host_devices" in request.GET:
            from vrtManager.nodedevs import creation_devices
            return JsonResponse({"devices": list(creation_devices(conn))})

        default_firmware = app_settings.INSTANCE_FIRMWARE_DEFAULT_TYPE
        default_cpu_mode = app_settings.INSTANCE_CPU_DEFAULT_MODE
        default_video = app_settings.INSTANCE_VIDEO_DEFAULT_TYPE
        default_cache = app_settings.INSTANCE_VOLUME_DEFAULT_CACHE
        disk_buses = conn.get_disk_bus_types(arch, machine)
        networks = sorted(conn.get_networks())
        default_nic_type = app_settings.INSTANCE_NIC_DEFAULT_TYPE
        storages = sorted(conn.get_storages(only_actives=True))
        from storages.models import storage_for
        media = storage_for(compute)
        context["media_pool"] = media.media if media and media.media in storages else ""
        context["media_configured"] = bool(media and media.media)
        from ..own_vm import likely_pool
        pool_facts = conn.pool_facts()
        default_cdrom = app_settings.INSTANCE_CDROM_ADD
        default_input_device_bus = app_settings.INSTANCE_INPUT_DEFAULT_DEVICE
        dom_caps = conn.get_dom_capabilities(arch, machine)
        virtio_support = conn.is_supports_virtio(arch, machine)
        context.update({
            "videos": conn.get_video_models(arch, machine),
            "cache_modes": sorted(conn.get_cache_modes().items()),
            "listener_addr": settings.QEMU_CONSOLE_LISTENER_ADDRESSES,
            "disk_devices": conn.get_disk_device_types(arch, machine),
            "disk_buses": disk_buses,
            "default_bus": app_settings.INSTANCE_VOLUME_DEFAULT_BUS,
            "cdrom_buses": [bus for bus in disk_buses if bus in CDROM_BUSES],
            "networks": networks,
            "nwfilters": conn.get_nwfilters(),
            "net_models_host": conn.get_network_models(arch),
            "storages": storages,
            "pool_facts": pool_facts,
            "cloud_keys": UserSSHKey.objects.filter(user=request.user).only("keyname").order_by("keyname"),
            "cloud_templates": CloudTemplate.objects.only("name", "description"),
            "input_device_buses": ["default", "virtio", "usb"],
            "dom_caps": dom_caps,
            "virtio_support": virtio_support,
            "firmwares": conn.get_firmwares(arch, machine),
            "tpm_support": bool(conn.get_tpm_model(arch, machine)),
        })

        if not storages:
            raise util.OperationError(_("This host has no running storage pool for the VM's disks: add or start one on its Storage page."))
        if not networks:
            raise util.OperationError(_("This host has no network for the VM: add one on its Networks page."))

        vm_form = NewVMForm(initial={
            "storage": likely_pool(compute, conn, pool_facts),
            # a default this host does not offer is no choice: the select asks for one
            "vcpu": 2, "memory": 4, "max_memory": 4, "firmware": default_firmware,
            "vcpu_mode": default_cpu_mode if default_cpu_mode in cpu_choices(dom_caps) else "",
            "cache_mode": default_cache, "net_model": default_nic_type, "listener_addr": "127.0.0.1",
            "add_cdrom": default_cdrom, "add_input": default_input_device_bus, "video": default_video,
            "qemu_ga": True, "virtio": bool(virtio_support),
        })

        if conn:
            if request.method == "POST":
                if "create" in request.POST:
                    # the submitted form comes back bound if the page shows it again
                    form = vm_form = NewVMForm(request.POST)
                    refused = True
                    if form.is_valid():
                        data = form.cleaned_data
                        data["iso"] = request.POST.get("iso", "")
                        for field in ("extra_cache", "image_cache", "net_model", "nwfilter"):
                            values = request.POST.getlist(field)
                            if values and (field.endswith("_cache") or len(values) > 1):
                                data[field + "_list"] = values
                        data["host_devices"] = request.POST.getlist("host_devices")
                        images = data["images"].split(",") if data["images"] else []
                        raw = {**data, **folder_params(request), "compute": compute.id, "arch": arch, "machine": machine, "redundant": request.POST.get("redundant", "") if request.user.is_superuser else "",
                               "vm_tags": ",".join(tag_names(request.POST.getlist("vm-tags"))) if request.user.is_superuser else "",
                               "backup_policy": request.POST.get("backup_policy", "")[:18] if request.user.is_superuser else "",
                               "devices": [[request.POST.get(f"device{i}", ""), request.POST.get(f"bus{i}", "")]
                                           for i in range(len(images))]}
                        try:
                            op = jobs.submit("instance.create", request.user, raw,
                                             request.POST.get("submission_key", ""))
                        except claims.Busy as busy:
                            messages.error(request, busy_message(busy, request.user))
                        except jobs.SubmissionConflict as err:
                            messages.error(request, str(err))
                        else:
                            if op.params["machine"] != machine:
                                messages.warning(request, _("The machine type is q35, not %(machine)s: "
                                                            "UEFI Secure Boot needs it") % {"machine": machine})
                            jobs.remember_job(request, op)
                            return leave_panel(request, reverse("instances", args=[compute.id]))
    except libvirtError as lib_err:
        messages.error(request, lib_err)

    context.update({"vm_form": vm_form, "refused": refused})
    if refused:
        context["submitted_lists"] = refused_lists(request.POST)
        if disk_source == "template":
            context["template_restore"] = {"pool": request.POST.get("template_pool", ""),
                                           "template": request.POST.get("template", "")}
    return render(request, "create_instance_w2.html", context)


def flavor_cluster(request):
    if "cluster_id" in request.POST:
        key = request.POST["cluster_id"]
        return get_object_or_404(Cluster, pk=key if key.isdecimal() and len(key) <= 18 else 0)
    if "cluster" in request.GET:
        return get_object_or_404(Cluster, name=request.GET["cluster"], customer=request.GET.get("customer", ""),
                                 datacenter=request.GET.get("site", "Default"))
    return Cluster.default()


def flavor_url(cluster):
    return reverse("instances:flavors") + "?" + urlencode(dict(site=cluster.datacenter, customer=cluster.customer,
                                                              cluster=cluster.name))


@superuser_only
def flavors(request, flavor_form=None):
    cluster = flavor_cluster(request)
    hosts = list(Compute.objects.prefetch_related("tags"))
    navigation = fleet_tree.tree(request, hosts)
    navigation.update(active_cluster=cluster.pk, physical_query=flavor_url(cluster).split("?")[1])
    return render(request, "instances/flavors.html", {
        **navigation, "flavor_cluster": cluster, "flavors": Flavor.objects.filter(cluster=cluster).order_by("id"),
        "flavor_form": flavor_form or FlavorForm(instance=Flavor(cluster=cluster)), "templates_tab": request.GET.get("tab") == "templates",
        "templates": Instance.objects.filter(is_template=True, compute__in=[h for h in hosts if cluster.contains(h)])
                                     .select_related("compute").order_by("name"),
    })


def flavors_reply(request, flavor_form):
    cluster = flavor_form.instance.cluster
    return render(request, "create_flavors_reply.html", {"flavor_cluster": cluster,
                  "flavors": Flavor.objects.filter(cluster=cluster).order_by("id"), "flavor_form": flavor_form})


@superuser_only
def flavor_create(request):
    cluster = flavor_cluster(request)
    if "common" in request.POST:  # the three that are offered while it has none, to change them
        if not Flavor.objects.filter(cluster=cluster).exists():
            with audit(request, None, f"Cluster {cluster}", "add the common flavors"):
                for flavor in sizes(cluster):
                    flavor.cluster = cluster
                    flavor.save()
        return get_safe_redirect(request, default=flavor_url(cluster))
    form = FlavorForm(request.POST or None, instance=Flavor(cluster=cluster))
    if form.is_valid():
        with audit(request, None, f"Flavor {form.cleaned_data['label']}", "add"):
            form.save()
        if from_script(request):
            return flavors_reply(request, FlavorForm(instance=Flavor(cluster=cluster)))
        messages.success(request, _("Flavor created"))
        return get_safe_redirect(request, default=flavor_url(cluster))
    if from_script(request):
        return flavors_reply(request, form)

    return flavors(request, flavor_form=form)


@superuser_only
def flavor_delete(request, pk):
    cluster = flavor_cluster(request)
    flavor = get_object_or_404(Flavor, pk=pk, cluster=cluster)
    if request.method == "POST":
        with audit(request, None, f"Flavor {flavor.label}", "delete"):
            flavor.delete()
        if from_script(request):
            return flavors_reply(request, FlavorForm(instance=Flavor(cluster=cluster)))
        messages.success(request, _("Flavor deleted"))
        return get_safe_redirect(request, default=flavor_url(cluster))

    return render(
        request,
        "common/confirm_delete.html",
        {"object": flavor, "consequence": _("Only the size template goes; VMs made from it keep their size.")},
    )
