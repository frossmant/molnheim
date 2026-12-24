"""Remediate chosen: findings of the Optimization page fixed on many VMs, each VM in jobs of its own."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
from libvirt import libvirtError

from admin.decorators import superuser_only
from computes.jobs import Batch, Skipped, parallel_limit
from molnheim.middleware import error_text
from operations import claims, jobs
from operations.jobs import Kind, Outcome, Plan, register
from operations.models import Claim, Operation
from operations.utils import busy_message, say
from vrtManager import util

from .activity import require_idle
from .fixes import amounts_of, suggestions, told
from .jobs import MOVED, _instance, _log, _vm_plan
from .models import Instance

# the findings that may take a copy of the disk, which is a job of its own
COPIES = ("volume", "block", "network", "copy")
MOST = 1000


def _fixable(user, pk):
    if user is None or not user.is_active or not user.is_superuser:
        raise PermissionDenied
    from .views import get_instance

    return get_instance(user, pk, perm_type="change")


@register
class FixSettings(Kind):
    """The chosen findings of a VM that a setting changes, in one save, as Fix Settings makes them."""

    name = "instance.fix_settings"
    label = gettext_noop("Fix settings")

    def normalize(self, raw):
        return {"instance": int(raw["instance"]), "findings": sorted({str(finding) for finding in raw["findings"]})}

    def validate(self, user, params):
        require_idle(_fixable(user, params["instance"]))

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        if _fixable(op.user, op.params["instance"]).compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        vm = _instance(op.params["instance"])
        if not vm.persistent:
            raise util.OperationError(gettext_noop("A VM that exists only while it runs has no settings to change."))
        rows = suggestions(vm, set(op.params["findings"]))
        fixes = [row for row in rows if "fix" in row]  # one fixed since it was chosen is left out
        keys, amounts = [row["fix"] for row in fixes], amounts_of(fixes)
        if keys:
            ctx.record_intent(fixes=told(keys, amounts))
            vm.proxy.apply_fixes(keys, vm.inst_xml, amounts)
            _instance(vm.pk).note_drift()
        notes = [m for row in rows if "note" in row for m in say(f"{row['name']}: {row['note']}")]
        return {"warning": notes} if notes else {}

    def reconcile(self, op):
        vm = _instance(op.params["instance"])
        left = [row for row in suggestions(vm, set(op.params["findings"])) if "fix" in row]
        if op.intent.get("fixes") and not left:
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(gettext_noop("The settings were not changed")))

    def log_entry(self, op, state):
        return _log(op, state, "fix settings: " + op.intent.get("fixes", "nothing to fix"))


@register
class Remediate(Batch):
    """The findings chosen on the Optimization page: each disk to copy in a move job, then the VM's
    settings in one job."""

    name = "instances.remediate"
    label = gettext_noop("Remediate")
    phase = gettext_noop("Fixing the VMs")
    failed = gettext_noop("These VMs were not all fixed: %(vms)s")
    slots = gettext_noop("The worker now runs one job at a time: the VMs not yet started stay as they are")
    stopped = gettext_noop("The remediation stopped: the jobs it started go on; the other VMs stay as they are")

    def normalize(self, raw):
        # a disk's own item first: a new bus renames the VM's disks
        disks, settings = {}, {}
        for vm, finding, value in raw["findings"]:
            if value in COPIES:
                disks[int(vm), str(finding)] = None
            else:
                settings.setdefault(int(vm), set()).add(str(finding))
        items = [[vm, [finding]] for vm, finding in disks] + [[vm, sorted(chosen)] for vm, chosen in sorted(settings.items())]
        return {"parallel": int(raw["parallel"]), "items": items}

    def items(self, params):
        return [tuple(item) for item in params["items"]]

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        if not params["items"]:
            raise util.OperationError(gettext_noop("Choose at least one recommendation"))
        if parallel_limit() < 1:
            raise util.OperationError(gettext_noop("The worker runs one job at a time: set “Jobs at the same time” to 2 or more in Settings, Jobs and history."))

    def plan(self, user, params):
        count = len({vm for vm, _findings in params["items"]})
        return Plan(claims={claims.remediate_key(): Claim.EXCLUSIVE}, resource=claims.remediate_key(),
                    label=f"{count} VMs", intent={"started": {}})

    def start(self, op, item, index):
        pk, chosen = item
        vm = require_idle(_fixable(op.user, pk))
        rows = suggestions(vm, set(chosen))
        if not rows:
            return None  # fixed meanwhile
        key = f"fix-{op.pk.hex}-{index}"
        if any("fix" in row for row in rows):
            return jobs.submit("instance.fix_settings", op.user, {"instance": pk, "findings": chosen}, key, parent=op)
        for row in rows:
            if "move" in row:
                if not row["pools"]:
                    raise Skipped(util.message(gettext_noop("no storage pool of disk files has room for %(dev)s"), dev=row["move"]))
                raw = {"instance": pk, "dev": row["move"], "pool": row["pools"][0]["name"]}
                return jobs.submit("disk.move", op.user, raw, key, parent=op)
        raise Skipped(" ".join(row["note"] for row in rows))

    def log_entry(self, op, state):
        message = f"Remediate {op.resource_label}"
        return "", "", "", message if state == Operation.SUCCEEDED else f"{message} ({state})"


@require_POST
@superuser_only
def remediate(request):
    """The findings ticked on the Optimization page, each "VM|signature|value"."""
    chosen = [finding.split("|", 2) for finding in request.POST.getlist("finding")[:MOST]]
    known = set(Instance.objects.filter(is_template=False).values_list("pk", flat=True))
    chosen = [entry for entry in chosen if len(entry) == 3 and entry[0].isdecimal() and int(entry[0]) in known]
    try:
        op = jobs.submit("instances.remediate", request.user, {"findings": chosen, "parallel": max(min(parallel_limit(), 4), 1)},
                         request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
        messages.success(request, _("The chosen recommendations are being fixed, each VM in a job of its own. A running VM uses its new "
                                    "settings after it is shut down and started again."))
    tab = "?tab=resources" if request.POST.get("tab") == "resources" else ""
    return redirect(reverse("tuning") + tab)
