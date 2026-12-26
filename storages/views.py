# Modified for Molnheim.
import contextlib
import logging

from admin.decorators import superuser_only
from appsettings.settings import app_settings
from computes import pool as resource_pool
from computes import inventory as fleet_tree
from computes.models import Cluster, Compute
from computes.cluster import groups
from computes.utils import libvirt_compute_lock
from instances.utils import paths_used_on_other_computes
from django.contrib import messages
from vrtManager.storage import FILE_POOL_TYPES
from django.http import HttpResponseBadRequest, HttpResponseRedirect, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext_lazy as _
from libvirt import libvirtError
from operations import claims, jobs
from operations.utils import busy_message
from logs.audit import audit, failed
from molnheim.middleware import error_text

from vrtManager.util import OperationError
from vrtManager.storage import wvmStorage, wvmStorages

from storages.forms import AddStgPool, CloneImage, CreateVolumeForm
from storages.jobs import is_iso
from storages.models import managed_pool
from storages.upload import write_chunk
from vmbackups.utils import backups_of, pool_stop_claims, refuse_backup_volume, refuse_target_pool
from molnheim.gunicorn_worker import request_progressed


def _handle_iso_upload(request, conn, compute, pool):
    file_chunk = request.FILES.get("file")
    if not file_chunk:
        return JsonResponse({"error": _("No file chunk was submitted.")}, status=400)

    try:
        chunk_index = int(request.POST.get("chunk_index", 0))
        total_chunks = int(request.POST.get("total_chunks", 1))
    except (ValueError, TypeError):
        return JsonResponse({"error": _("Invalid chunk parameters.")}, status=400)
    if chunk_index < 0 or chunk_index >= total_chunks:
        return JsonResponse({"error": _("Invalid chunk index or total chunks.")}, status=400)

    try:
        file_size = int(request.POST.get("file_size", ""))
    except (ValueError, TypeError):
        return JsonResponse({"error": _("Invalid file size.")}, status=400)

    try:
        op = write_chunk(request, conn, compute, pool, request.POST.get("upload_id", ""),
                         {"name": request.POST.get("file_name", ""), "size": file_size, "chunks": total_chunks},
                         chunk_index, file_chunk)
    except claims.Busy as busy:
        if busy.blocker is not None:  # another job holds the pool or the name
            return JsonResponse({"error": busy_message(busy, request.user)}, status=400)
        return JsonResponse({"error": _("Upload session is busy. Please retry.")}, status=429)
    except FileExistsError:
        return JsonResponse({"error": _("ISO image already exists")}, status=400)
    except (ValueError, jobs.SubmissionConflict, OperationError) as e:
        return JsonResponse({"error": str(e)}, status=400)
    except Exception as e:
        logging.getLogger(__name__).exception("ISO upload chunk failed")
        return JsonResponse({"error": str(e)}, status=500)
    return JsonResponse({"success": True, "job": str(op.pk)})


@superuser_only
def storage_pools(request):
    if "host" in request.GET:
        pk = request.GET["host"]
        if not pk.isdecimal() or len(pk) > 18:
            return HttpResponseBadRequest()
        host = get_object_or_404(Compute, pk=pk)
        try:
            pools = wvmStorages(host.hostname, host.login, host.type).get_storages_info(measure=not host.works_on_disks)
        except libvirtError:
            return HttpResponseBadRequest()
        return render(request, "pool_links.html", {"host": host, "pools": pools})
    hosts = sorted(Compute.objects.prefetch_related("tags"), key=lambda host: (host.placement, host.name))
    navigation = fleet_tree.tree(request, hosts)
    if navigation.get("active_cluster"):
        cluster = get_object_or_404(Cluster, pk=navigation["active_cluster"])
        return cluster_storage(request, cluster, [h for h in hosts if cluster.contains(h)], navigation)
    hosts = fleet_tree.scoped(request, hosts)
    from vmbackups.models import BackupTarget

    targets = BackupTarget.objects.filter(pools__compute__in=hosts).distinct().order_by("name")
    return render(request, "storage_pools.html", {**navigation, "hosts": hosts, "clusters": groups(hosts),
                                                   "targets": targets, "writer": next((h for h in hosts if not h.read_only), None)})


def cluster_storage(request, cluster, hosts, navigation):
    from .models import ClusterStorage
    from .sharing import discover

    writable = len(hosts) > 1 and not any(h.read_only for h in hosts)
    settings = ClusterStorage.objects.filter(cluster=cluster).select_related("backup").first()
    context = dict(navigation, hosts=hosts, settings=settings, writable=writable, cluster_dialog=True,
                   storage_url=reverse("storage_pools") + "?" + navigation["physical_query"],
                   members=hosts, pool_kind=request.POST.get("pool_kind", "dir"), form=AddStgPool())
    if request.method == "POST":
        ids = sorted(h.pk for h in hosts)
        if not writable or set(request.POST.getlist("members")) != {str(pk) for pk in ids}:
            return HttpResponseBadRequest(_("Check the cluster hosts."))
        data = {}
        name = request.POST.get("pool", "")
        role = request.POST.get("role", "")
        mode = request.POST.get("mode", "shared")
        if mode == "repair":
            if role or "create" in request.POST or len(request.POST.get("revision", "")) != 64:
                return HttpResponseBadRequest()
            data = {"revision": request.POST["revision"]}
        elif "create" in request.POST:
            form = AddStgPool(request.POST, ceph_secrets=[request.POST.get("secret")])
            context["form"] = form
            if not form.is_valid():
                return render(request, "storage_pools.html", context)
            data = form.cleaned_data
            if data["stg_type"] not in ("dir", "netfs", "rbd") or role or mode == "local":
                return HttpResponseBadRequest()
            name = data["name"]
            ceph_uuid = data.pop("secret")
            data["ceph_uuid"] = ceph_uuid if data["stg_type"] == "rbd" else ""
        if not name or len(name) > 255 or "/" in name or role not in ("", "media", "backup"):
            return HttpResponseBadRequest()
        try:
            op = jobs.submit("pool.cluster", request.user, dict(cluster=cluster.pk, members=ids, name=name,
                             config=data, mode=mode, role=role), request.POST.get("submission_key", ""))
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
        except (jobs.SubmissionConflict, OperationError) as err:
            messages.error(request, str(err))
        else:
            jobs.remember_job(request, op)
            return redirect("operations:job", op.pk)
        return redirect(request.get_full_path())
    if "browse" in request.GET:
        from .sharing import browse_pool

        rows = discover(cluster, hosts)["rows"]
        row = next((r for r in rows if r["name"] == request.GET["browse"] and r["shared"]), None)
        if not row:
            messages.warning(request, _("Check shared pool health before browsing."))
            return redirect(context["storage_url"])
        context.update(browse_pool(hosts, row, request.GET))
        return render(request, "pool_browser.html", context)
    if "matrix" in request.GET:
        context.update(discover(cluster, hosts))
        context["choices"] = [r for r in context["rows"] if r["eligible"]]
        return render(request, "shared_pools.html", context)
    return render(request, "storage_pools.html", context)


def _create_pool(request, compute, conn, data):
    with audit(request, compute, f"Storage pool {data['name']}", "add"):
        if data["stg_type"] == "rbd":
            conn.create_storage_ceph(data["stg_type"], data["name"], data["ceph_pool"],
                                     data["ceph_host"], data["ceph_user"], data["secret"])
        elif data["stg_type"] == "netfs":
            conn.create_storage_netfs(data["stg_type"], data["name"], data["netfs_host"],
                                      data["source"], data["source_format"], data["target"])
        else:
            conn.create_storage(data["stg_type"], data["name"], data["source"], data["target"])


@superuser_only
def storages(request, compute_id):
    """
    :param request:
    :param compute_id:
    :return:
    """

    compute = get_object_or_404(Compute, pk=compute_id)
    members = next((team for team in groups() if compute in team), [])
    form = AddStgPool()
    context = {
        "compute": compute,
        "members": [],
        "form": form,
        "storages": None,  # not read: the page shows no list
        # the new pool dialog's type: its radio cards tell the ISO pool from another directory
        "pool_kind": request.POST.get("pool_kind", "dir"),
    }

    try:
        conn = wvmStorages(
            compute.hostname, compute.login, compute.type
        )
        storages = conn.get_storages_info(measure=not compute.works_on_disks)
        from .models import PoolSharing
        records = {r.name: r for r in PoolSharing.objects.filter(
            cluster__name=compute.cluster, cluster__customer=compute.customer, cluster__datacenter=compute.site_name)}
        for pool in storages:
            pool["managed"] = managed_pool(compute, pool["name"])
            record = records.get(pool["name"])
            if record and record.mode == "local":
                pool["sharing"] = _("Local")
            elif record and record.evidence and set(record.evidence) == {str(h.pk) for h in members}:
                from .sharing import evidence
                if pool.get("status") and evidence([compute], [pool])[str(compute.pk)] == record.evidence.get(str(compute.pk)):
                    pool["sharing"] = _("Shared")
                else:
                    pool["sharing"] = _("Check sharing")
            else:
                pool["sharing"] = _("Host pool")
        iso_pool = next((pool for pool in storages if pool["name"] == compute.iso_pool), None)
        # the secrets an RBD pool can use, by the name they were given
        ceph_secrets = [secret for secret in conn.get_secrets_info() if secret["usage_type"] == "ceph"]

        if request.method == "POST" and "create" in request.POST:
            form = AddStgPool(request.POST, pools=storages, ceph_secrets=[s["uuid"] for s in ceph_secrets])
            if form.is_valid():
                data = form.cleaned_data
                if compute.read_only:
                    form.add_error(None, _("Read-only"))
                elif ("cluster_all" in request.POST or request.POST.get("pool_kind") == "iso"
                      or data["name"] == compute.iso_pool or managed_pool(compute, data["name"])):
                    form.add_error(None, _("Manage shared, backup and media pools in Cluster Storage."))
                else:
                    try:
                        _create_pool(request, compute, conn, data)
                    except libvirtError as err:
                        form.add_error(None, str(err))
                    else:
                        return HttpResponseRedirect(reverse("storage", args=[compute_id, data["name"]]))
            elif form.has_error("name", "taken"):
                failed(request, compute, f"Storage pool {form.data['name'].strip()}", "add", "name already in use")
        context.update({"form": form, "storages": storages, "iso_pool": iso_pool, "ceph_secrets": ceph_secrets})
    except libvirtError as lib_err:
        messages.error(request, lib_err)

    return render(request, "storages.html", context)


@superuser_only
def storage(request, compute_id, pool):
    """
    :param request:
    :param compute_id:
    :param pool:
    :return:
    """
    compute = get_object_or_404(Compute, pk=compute_id)
    form = CreateVolumeForm()

    try:
        conn = wvmStorage(compute.hostname, compute.login, compute.type, pool)
    except libvirtError as lib_err:  # no such pool on the host, or the host does not answer
        messages.error(request, lib_err)
        return HttpResponseRedirect(reverse("storages", args=[compute_id]))

    if request.method == "POST" and "iso_upload" in request.POST:
        return _handle_iso_upload(request, conn, compute, pool)

    state = conn.is_active()
    managed = managed_pool(compute, pool)
    if state and request.method == "GET" and "browse" in request.GET:
        from .sharing import browse_pool
        from vmbackups.models import BackupTargetPool

        try:
            size, free = conn.get_size()
            kind = conn.get_type()
        except libvirtError:
            size, free, kind = None, None, ""
        row = dict(name=pool, pool=dict(size=size, free=free, type=kind),
                   is_media=managed or compute.iso_pool == pool,
                   is_backup=BackupTargetPool.objects.filter(compute=compute, pool=pool).exists())
        return render(request, "pool_browser.html", {
            **browse_pool([compute], row, request.GET), "compute": compute, "storage_url": request.path,
        })

    if request.method == "POST":
        subject = f"Storage pool {pool}"
        back = reverse("storages", args=[compute_id]) if "from_list" in request.POST else request.get_full_path()
        if {"use_iso", "reset_iso"} & request.POST.keys() or (
                managed and {"stop", "delete", "set_autostart", "unset_autostart"} & request.POST.keys()):
            return HttpResponseBadRequest(_("Manage backup and media pools in Cluster Storage."))
        if "start" in request.POST:
            with audit(request, compute, subject, "start"):
                conn.start()
            return HttpResponseRedirect(back)
        # stopped or deleted only while no job (a download, a copy) works in it
        in_pool = pool_stop_claims(compute, pool)
        if "stop" in request.POST:
            try:
                with claims.hold(in_pool), audit(request, compute, subject, "stop"):
                    conn.stop()
            except OperationError as err:  # a running VM's disk is in it
                messages.error(request, str(err))
            return HttpResponseRedirect(back)
        if "delete" in request.POST:
            try:
                with claims.hold(in_pool), audit(request, compute, subject, "delete"):
                    refuse_target_pool(compute, pool)
                    conn.delete()
            except OperationError as err:  # a VM names it for a disk
                messages.error(request, str(err))
                return HttpResponseRedirect(back)
            return HttpResponseRedirect(reverse("storages", args=[compute_id]))
        if "set_autostart" in request.POST:
            with audit(request, compute, subject, "autostart on"):
                conn.set_autostart(1)
            return HttpResponseRedirect(back)
        if "unset_autostart" in request.POST:
            with audit(request, compute, subject, "autostart off"):
                conn.set_autostart(0)
            return HttpResponseRedirect(back)
        if "del_volume" in request.POST:
            volname = request.POST.get("volname", "")
            try:
                with audit(request, compute, subject, f"delete volume {volname}"):
                    refuse_backup_volume(compute, pool, volname)
                    conn.check_unused_elsewhere(volname, lambda paths: paths_used_on_other_computes(compute, paths))
                    # no VM operation attaches it between the check and the delete
                    with libvirt_compute_lock(compute):
                        conn.del_volume(volname)
            except OperationError as err:
                messages.error(request, str(err))
            except claims.Busy as busy:
                messages.error(request, busy_message(busy, request.user))
            else:
                messages.success(
                    request, _("Volume: %(vol)s is deleted.") % {"vol": volname}
                )
            return redirect(reverse("storage", args=[compute.id, pool]))
        if "create_volume" in request.POST:
            form = CreateVolumeForm(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                resource_pool.refuse_disks(compute, {pool: int(data["size"]) << 30})
                with audit(request, compute, subject, f"add volume {data['name']}") as entry:
                    name = conn.create_volume(
                        data["name"],
                        data["size"],
                        data["format"],
                        data["meta_prealloc"] and data["format"] == "qcow2",
                        int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_UID),
                        int(app_settings.INSTANCE_VOLUME_DEFAULT_OWNER_GID),
                    )
                    entry.action = f"add volume {name}"
                messages.success(request, _("Image file %(name)s is created successfully") % {"name": name})
                return redirect(reverse("storage", args=[compute.id, pool]))
            # refused: the page shows the dialog again, with what was entered and why;
            # a pool stopped meanwhile has no dialog, so the reasons go to the page
            if not state:
                for msg_err in form.errors.values():
                    messages.error(request, msg_err.as_text())
        if "fetch_volume" in request.POST:
            raw = {"compute": compute.id, "pool": pool, "url": request.POST.get("url", ""),
                   "name": request.POST.get("name", ""), "checksum": request.POST.get("checksum", "")}
            try:  # the job writes its row when it ends
                op = jobs.submit("volume.fetch", request.user, raw, request.POST.get("submission_key", ""))
            except claims.Busy as busy:
                messages.error(request, busy_message(busy, request.user))
            except (jobs.SubmissionConflict, OperationError, libvirtError) as err:
                messages.error(request, error_text(request, err))
            else:
                jobs.remember_job(request, op)
            return redirect(reverse("storage", args=[compute.id, pool]))
        if "cln_volume" in request.POST:
            form = CloneImage(request.POST)
            if form.is_valid():
                data = form.cleaned_data
                try:
                    with audit(request, compute, f"Storage pool {pool}",
                               f"clone volume {data['image']} as {data['name']}") as entry:
                        op = jobs.submit("volume.clone", request.user, {"compute": compute.id, "pool": pool, **data},
                                         request.POST.get("submission_key", ""))
                        entry.skip = True  # the job writes its row when it ends
                except claims.Busy as busy:
                    messages.error(request, busy_message(busy, request.user))
                except (jobs.SubmissionConflict, OperationError, libvirtError) as err:
                    messages.error(request, str(err))
                else:
                    jobs.remember_job(request, op)
            else:
                for msg_err in form.errors.values():
                    messages.error(request, msg_err.as_text())
            return redirect(reverse("storage", args=[compute.id, pool]))

    # read only for the page: every action above redirects, but a refused new volume
    # first: it refreshes the pool, and libvirt measures a pool's space only then
    volumes = conn.update_volumes() if state else None
    users = None
    if volumes:
        # which VMs of this host use each volume; the page lists them without it when it cannot be read
        with contextlib.suppress(libvirtError):
            users = conn.volume_users()
    backups = backups_of(compute, pool, [volume["name"] for volume in volumes or []])
    for volume in volumes or []:
        volume["iso"] = is_iso(volume["name"])
        volume["export"] = volume["name"].lower().endswith((".ova", ".ovf", ".vmdk")) and conn.get_type() in FILE_POOL_TYPES and not compute.maintenance
        volume["backup"] = backups.get(volume["name"])
        volume["users"] = users.get(volume["path"]) if users is not None else None
    try:
        size, free = conn.get_size()
        status = conn.get_status()
        used = size - free
        if state and size:  # an iSCSI pool without LUNs has no size
            percent = (used * 100) // size
        else:
            percent = 0
    except libvirtError:  # both read the pool's info: the page says it could not be read
        size = free = used = percent = status = None

    return render(request, "storage.html", {
        "compute": compute,
        "pool": pool,
        "managed": managed,
        "form": form,
        "state": state,
        "volumes": volumes,
        "users_read": users is not None,
        "has_backups": bool(backups),
        "size": size,
        "free": free,
        "used": used,
        "percent": percent,
        "status": status,
        "path": conn.get_target_path() or conn.get_source_name(),  # an RBD pool: its Ceph pool
        "type": conn.get_type(),
        "file_pool_types": FILE_POOL_TYPES,
        "autostart": conn.get_autostart(),
        "job_resource": claims.pool_key(compute.id, pool),
    })


def get_volumes(request, compute_id, pool):
    """
    :param request:
    :param compute_id: compute id
    :param pool: pool name
    :return: volumes list of pool
    """
    data = {}
    compute = get_object_or_404(Compute, pk=compute_id)
    try:
        conn = wvmStorage(
            compute.hostname, compute.login, compute.type, pool
        )
        with contextlib.suppress(libvirtError):  # refused while a volume is cloned in the pool
            conn.refresh()
        data["vols"] = sorted(conn.get_volumes())
    except libvirtError as err:
        # do not answer 200 with an empty list when the listing failed: the
        # caller cannot tell "no volumes" from "could not read the pool"
        return JsonResponse({"error": str(err)}, status=400)
    return JsonResponse(data)


@superuser_only
def download_volume(request, compute_id, pool, vol):
    """Volume vol of the pool as a file, streamed from the host."""
    compute = get_object_or_404(Compute, pk=compute_id)
    try:
        with audit(request, compute, f"Storage pool {pool}", f"download volume {vol}"):
            conn = wvmStorage(compute.hostname, compute.login, compute.type, pool)
            size, chunks = conn.read_volume(vol)
    except libvirtError as err:  # a running VM's disk, no such volume, the host does not answer
        messages.error(request, str(err))
        return redirect(reverse("storage", args=[compute_id, pool]))

    def sent():
        for data in chunks:
            yield data
            request_progressed()

    response = StreamingHttpResponse(sent(), content_type="application/octet-stream")
    response["Content-Length"] = size
    response["Content-Disposition"] = content_disposition_header(True, vol)
    response["X-Accel-Buffering"] = "no"  # nginx passes it on as it comes, not through a temporary file
    return response
