"""The wastebasket: a VM deleted from the panel goes from its host's list, while its settings, disks, UEFI settings and TPM stay for some days, so that
it can be put back. Its disk files are deleted when its time is up, or at once when asked; one another VM uses by then is kept."""
from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.contrib.auth.decorators import login_required
from libvirt import (
    VIR_DOMAIN_SNAPSHOT_CREATE_CURRENT,
    VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE,
    VIR_DOMAIN_SNAPSHOT_LIST_TOPOLOGICAL,
    VIR_DOMAIN_SNAPSHOT_XML_SECURE,
    VIR_DOMAIN_UNDEFINE_KEEP_TPM,
    VIR_DOMAIN_UNDEFINE_NVRAM,
    VIR_DOMAIN_UNDEFINE_TPM,
    VIR_DOMAIN_XML_INACTIVE,
    VIR_DOMAIN_XML_SECURE,
    VIR_ERR_NO_DOMAIN,
    VIR_ERR_NO_STORAGE_VOL,
    libvirtError,
)
from lxml import etree

from appsettings.settings import app_settings
from computes import spare
from computes.models import Compute
from computes.utils import _bury, _restore
from logs.audit import write
from molnheim.middleware import error_text
from operations import claims, jobs
from operations.jobs import Kind, Outcome, Plan, register
from operations.models import Claim, Operation
from operations.utils import busy_message, safe_text, say
from vrtManager import util
from vrtManager.connection import wvmConnect

from . import utils
from .models import BinnedVM, Instance, InstanceTombstone

MOST_DAYS = 30
KEEPS_TPM = 8009000  # libvirt's version that leaves a TPM where it is


def days():
    """How long a deleted VM is kept; 0 when there is no wastebasket."""
    value = str(getattr(app_settings, "WASTEBASKET_DAYS", "7"))
    return min(int(value), MOST_DAYS) if value.isdecimal() else 0


def connection(compute):
    return wvmConnect(compute.hostname, compute.login, compute.type)


def put(op, instance, proxy, files):
    """Writes down what it takes to bring the VM back, before it is undefined; the flags its undefine keeps the rest with."""
    dom = proxy.instance
    xml = dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE | VIR_DOMAIN_XML_SECURE)
    tree = etree.fromstring(xml)
    tpm = bool(tree.xpath("devices/tpm/backend[@type='emulator']"))
    if tpm and proxy.wvm.getLibVersion() < KEEPS_TPM:
        raise util.OperationError(gettext_noop("The libvirt of its host is too old to keep the VM's TPM. Delete the VM at once, or take a backup first."))
    snapshots = [[snapshot.getName(), snapshot.getXMLDesc(VIR_DOMAIN_SNAPSHOT_XML_SECURE), bool(snapshot.isCurrent())]
                 for snapshot in dom.listAllSnapshots(VIR_DOMAIN_SNAPSHOT_LIST_TOPOLOGICAL)]
    size = 0
    for path in files:
        try:
            size += proxy.get_volume_by_path(path).info()[2]
        except libvirtError:
            pass
    now = timezone.now()
    BinnedVM.objects.update_or_create(compute=instance.compute, uuid=instance.uuid, defaults={
        "name": instance.name, "xml": xml, "snapshots": snapshots, "files": files, "autostart": bool(dom.autostart()), "size": size, "ready": False,
        "vcpus": int(tree.findtext("vcpu") or 1), "memory": instance.memory, "disk": utils.disk_gib(instance.disks), "note": {"group": instance.vm_group},
        "user": op.user, "username": op.username, "at": now, "until": now + timedelta(days=op.params["keep_days"])})
    return VIR_DOMAIN_UNDEFINE_KEEP_TPM if tpm else 0


def went(op):
    """The VM is undefined: from now on it is in the wastebasket, and its owners, tags and schedules are kept for its return."""
    with transaction.atomic():
        for instance in Instance.objects.filter(compute_id=op.intent["compute"], uuid=op.intent["uuid"]):
            _bury(instance)
            instance.delete()
        BinnedVM.objects.filter(compute_id=op.intent["compute"], uuid=op.intent["uuid"]).update(ready=True)
    from django.urls import reverse

    return {"open": reverse("instances:wastebasket"), "warning": say(gettext_noop("%(path)s is used by another VM and stays"), path=op.intent["shared"][0])} \
        if op.intent.get("shared") else {"open": reverse("instances:wastebasket")}


def seen_by(user):
    rows = BinnedVM.objects.filter(ready=True).select_related("compute")
    return rows if user.is_superuser else rows.filter(user=user)


def _domain(conn, uuid):
    try:
        return conn.wvm.lookupByUUIDString(uuid)
    except libvirtError as error:
        if error.get_error_code() != VIR_ERR_NO_DOMAIN:
            raise
        return None


class _Binned(Kind):
    """A job on a VM in the wastebasket, by an administrator or by who deleted it."""

    def normalize(self, raw):
        return {"binned": int(raw["binned"])}

    def _row(self, user, params):
        if user is None or not user.is_active:
            raise PermissionDenied
        row = seen_by(user).filter(pk=params["binned"]).first()
        if row is None:
            raise util.OperationError(gettext_noop("The VM is no longer in the wastebasket"))
        if row.compute.read_only:
            raise PermissionDenied
        return row

    def validate(self, user, params):
        self._row(user, params)

    def plan(self, user, params):
        row = BinnedVM.objects.select_related("compute").get(pk=params["binned"])
        # the whole host, as a deletion: no file may be taken into use meanwhile
        return Plan(claims={claims.compute_key(row.compute_id): Claim.EXCLUSIVE, claims.instance_key(row.uuid): Claim.EXCLUSIVE},
                    resource=claims.instance_key(row.uuid), label=f"{row.compute.name}/{row.name}",
                    intent={"compute": row.compute_id, "uuid": row.uuid, "name": row.name})

    def precheck(self, op, ctx):
        self.validate(op.user, op.params)

    def log_entry(self, op, state):
        compute, _sep, name = op.resource_label.rpartition("/")
        message = f"VM {name}: {self.action}"
        return compute, name, op.intent["uuid"], message if state == Operation.SUCCEEDED else f"{message} ({state})"


@register
class PutBack(_Binned):
    name = "instance.undelete"
    label = gettext_noop("Put a deleted VM back")
    action = "put back from the wastebasket"

    def validate(self, user, params):
        row = self._row(user, params)
        row.compute.refuse_new_vms()
        spare.refuse_new(row.compute, row.memory, cpus=row.vcpus, group=row.note.get("group", ""))
        if not user.is_superuser and (over := utils.check_user_quota(user, 1, row.vcpus, row.memory, row.disk)):
            from .views import quota_refused

            raise util.OperationError(quota_refused(over, gettext_noop("%(quota)s: '%(instance_name)s' stays in the wastebasket."), instance_name=row.name))

    def run(self, op, ctx):
        row = BinnedVM.objects.select_related("compute").get(pk=op.params["binned"])
        conn = connection(row.compute)
        if _domain(conn, row.uuid) is not None:
            raise util.OperationError(gettext_noop("The host has this VM again already"))
        if any(domain.name() == row.name for domain in conn.wvm.listAllDomains()):
            raise util.OperationError(gettext_noop("The host has another VM named %(name)s. Rename it first."), name=row.name)
        lost = []
        for path in row.files:
            try:
                conn.get_volume_by_path(path)
            except libvirtError as error:
                if error.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                    raise
                lost.append(path)
        if lost:
            raise util.OperationError(gettext_noop("Files of the VM are gone: %(paths)s"), paths=", ".join(lost))
        ctx.record_intent(defining=True)
        ctx.set_phase(gettext_noop("Putting the VM back"))
        dom = conn.wvm.defineXML(row.xml)
        notes = []
        for name, xml, current in row.snapshots:
            try:
                dom.snapshotCreateXML(xml, VIR_DOMAIN_SNAPSHOT_CREATE_REDEFINE | (VIR_DOMAIN_SNAPSHOT_CREATE_CURRENT if current else 0))
            except libvirtError as error:
                notes += say(gettext_noop("The snapshot %(name)s could not be put back: %(error)s"), name=name, error=safe_text(error))
        if row.autostart:
            try:
                dom.setAutostart(1)
            except libvirtError as error:
                notes += say(gettext_noop("Autostart could not be set: %(error)s"), error=safe_text(error))
        return self.back(row, notes)

    @staticmethod
    def back(row, notes=()):
        from django.urls import reverse

        with transaction.atomic():
            vm, _made = Instance.objects.get_or_create(compute=row.compute, uuid=row.uuid, defaults={"name": row.name, "vm_group": row.note.get("group", "")})
            _restore(vm)
            row.delete()
        return {"open": reverse("instances:instance", args=[vm.pk]), **({"warning": list(notes)} if notes else {})}

    def reconcile(self, op):
        row = BinnedVM.objects.select_related("compute").filter(pk=op.params["binned"]).first()
        if row is None:
            return Outcome(Operation.SUCCEEDED)
        if op.intent.get("defining") and _domain(connection(row.compute), row.uuid) is not None:
            return Outcome(Operation.SUCCEEDED, result=self.back(row, say(gettext_noop("The worker stopped while it was put back: check its snapshots and autostart"))))
        return Outcome(Operation.FAILED, error=say(gettext_noop("The VM is still in the wastebasket")))


@register
class Empty(_Binned):
    name = "instance.purge"
    label = gettext_noop("Delete a VM for good")
    action = "deleted for good from the wastebasket"

    def run(self, op, ctx):
        row = BinnedVM.objects.select_related("compute").get(pk=op.params["binned"])
        return self.empty(op, row, ctx)

    def empty(self, op, row, ctx=None):
        conn, notes = connection(row.compute), []
        if _domain(conn, row.uuid) is not None:  # somebody defined it again: it is a VM now, with its files
            row.delete()
            return {"warning": say(gettext_noop("The host has this VM again, so its files were kept"))}
        # known before anything goes: a host that cannot be checked deletes nothing
        used = conn.paths_in_use(own=row.files) | set(utils.paths_used_on_other_computes(row.compute, row.files))
        if ctx:
            ctx.record_intent(emptying=True)
            ctx.set_phase(gettext_noop("Deleting its files"))
        kept = set()
        for path in row.files:
            if path in used or path in kept:
                notes += say(gettext_noop("%(path)s is used by another VM and stays"), path=path)
                below = path
                while (below := conn.backing_path(below)) and below not in kept:
                    kept.add(below)
                continue
            try:
                conn.get_volume_by_path(path).delete(0)
            except util.ConnectionFailed:
                raise
            except libvirtError as error:
                if error.get_error_code() == VIR_ERR_NO_STORAGE_VOL:
                    continue
                notes += say(gettext_noop("%(path)s was not deleted: %(error)s"), path=path, error=safe_text(error))
            else:
                write(op.username, row.compute.name, row.name, f"VM {row.name}: delete volume {path}", True, op.client_ip, row.uuid)
        notes += self.firmware(conn, row)
        InstanceTombstone.objects.filter(uuid=row.uuid).delete()
        row.delete()
        return {"warning": notes} if notes else {}

    @staticmethod
    def firmware(conn, row):
        """Its UEFI settings and TPM: libvirt deletes them with a VM, so the VM is defined for that moment, under a name of its own."""
        tree = etree.fromstring(row.xml)
        if tree.find("os/nvram") is None and not tree.xpath("devices/tpm/backend[@type='emulator']"):
            return []
        tree.find("name").text = f"wastebasket-{row.uuid}"
        try:
            conn.wvm.defineXML(etree.tostring(tree, encoding="unicode")).undefineFlags(
                VIR_DOMAIN_UNDEFINE_NVRAM | (VIR_DOMAIN_UNDEFINE_TPM if conn.wvm.getLibVersion() >= KEEPS_TPM else 0))
        except libvirtError as error:
            return say(gettext_noop("Its UEFI settings or TPM were not deleted: %(error)s"), error=safe_text(error))
        return []

    def reconcile(self, op):
        row = BinnedVM.objects.select_related("compute").filter(pk=op.params["binned"]).first()
        if row is None:
            return Outcome(Operation.SUCCEEDED)
        if not op.intent.get("emptying"):
            return Outcome(Operation.FAILED, error=say(gettext_noop("The VM is still in the wastebasket")))
        return Outcome(Operation.SUCCEEDED, result=self.empty(op, row))


def run():
    """The worker's periodic task: those whose time is up are deleted for good, by who put them there or else by any administrator."""
    from django.contrib.auth import get_user_model

    now = timezone.now()
    for row in BinnedVM.objects.filter(ready=True, until__lte=now).select_related("user", "compute").order_by("until")[:5]:
        user = row.user if row.user and row.user.is_active else get_user_model().objects.filter(is_active=True, is_superuser=True).order_by("pk").first()
        if user is None or row.compute.read_only or Compute.objects.filter(pk=row.compute_id, off_since__isnull=False).exists():
            continue
        try:  # once an hour
            jobs.submit("instance.purge", user, {"binned": row.pk}, f"purge-{row.pk}-{now:%Y%m%d%H}")
        except (claims.Busy, libvirtError, jobs.SubmissionConflict, PermissionDenied):
            continue


@never_cache
@login_required
@require_GET
def wastebasket(request):
    rows = list(seen_by(request.user).order_by("until"))
    return render(request, "instances/wastebasket.html", {"rows": rows, "days": days(), "size": sum(row.size for row in rows)})


@login_required
@require_POST
def change(request, pk):
    row = get_object_or_404(seen_by(request.user), pk=pk)
    kind = "instance.undelete" if request.POST.get("action") == "restore" else "instance.purge" if request.POST.get("action") == "delete" else None
    if kind is None:
        raise PermissionDenied
    try:
        op = jobs.submit(kind, request.user, {"binned": row.pk}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (libvirtError, jobs.SubmissionConflict) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
        messages.info(request, _("%(name)s is being put back.") % {"name": row.name} if kind == "instance.undelete" else _("%(name)s is being deleted for good.") % {"name": row.name})
    return redirect("instances:wastebasket")
