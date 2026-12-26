"""What a VM is given when it is made, besides its hardware: its VM group, tags, backup schedule and redundancy. A template keeps defaults of them
(VMProfile.defaults) for the VMs made from it."""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from admin.decorators import superuser_only
from computes.forms import TagsForm
from computes.models import Cluster, Compute, Tag
from logs.audit import audit_vm

from .chosen import days_of, group_choices, of_place, scope_of, told
from .models import Instance, VMProfile


def tag_names(values):
    """The names among these that can be tags."""
    form = TagsForm({"tags": [value for value in values if value]})
    return list(form.cleaned_data["tags"]) if form.is_valid() else []


def paths(compute):
    """The VM groups of the host's cluster."""
    cluster = Cluster.of(compute)
    return [label for _value, label in group_choices(cluster)] if cluster else []


def defaults(vm):
    """Those of a template: {vm_group, tags: names, backup_policy: its key, redundant: yes, no or nothing}."""
    row = VMProfile.objects.filter(instance=vm).only("defaults").first() if vm.is_template else None
    return row.defaults if row else {}


def backups(compute, vm_group="", tags=(), chosen=""):
    """How a VM made so is backed up (backup_choice.html): by the schedules it is in by itself, or one to add it to (instances.jobs.record_vm)."""
    from vmbackups.models import BackupPolicy, BackupTarget

    return {"compute": compute, "vm_group": vm_group, "chosen": str(chosen or ""), "anywhere": BackupTarget.objects.exists(),
            "covered": [(row, ", ".join(filter(None, (told(row), days_of(row))))) for row in of_place(BackupPolicy, compute, vm_group, tags)],
            "offered": [row for row in BackupPolicy.objects.filter(enabled=True).select_related("target").order_by("name") if scope_of(row) == "instances" and row.target.pool_on(compute)]}


@superuser_only
@never_cache
@require_GET
def backups_of(request, pk):
    """The same for another VM group or other tags than the page was made with (static/js/setup_choice.js)."""
    found = backups(get_object_or_404(Compute, pk=pk), request.GET.get("vm_group", "")[:80], request.GET.getlist("tags"), request.GET.get("chosen", "")[:18])
    return render(request, "backup_choice.html", found, status=200 if found["anywhere"] else 204)


def give(vm, values):
    """Its tags and backup schedule, of values as a job has them: vm_tags is a text with commas."""
    from vmbackups.models import BackupPolicy

    if names := tag_names(str(values.get("vm_tags") or "").split(",")):
        vm.tags.add(*Tag.named(names))
    key = str(values.get("backup_policy") or "")
    policy = BackupPolicy.objects.filter(pk=key).first() if key.isdecimal() else None
    if policy and scope_of(policy) == "instances":
        policy.instances.add(vm)


@require_POST
@superuser_only
def set_defaults(request, pk):
    from vmbackups.models import BackupPolicy

    vm = get_object_or_404(Instance.objects.select_related("compute"), pk=pk, is_template=True)
    group, policy = request.POST.get("vm_group", ""), request.POST.get("backup_policy", "")
    found = {"vm_group": group if group in paths(vm.compute) else "", "tags": tag_names(request.POST.getlist("default-tags")),
             "backup_policy": int(policy) if policy.isdecimal() and len(policy) <= 18 and BackupPolicy.objects.filter(pk=policy).exists() else None,
             "redundant": request.POST.get("redundant", "") if request.POST.get("redundant") in ("yes", "no") else ""}
    with audit_vm(request, vm, "defaults for VMs made from it"):
        VMProfile.objects.update_or_create(instance=vm, defaults={"defaults": {key: value for key, value in found.items() if value}})
    messages.success(request, _("Saved."))
    return redirect(reverse("instances:instance", args=[vm.pk]) + "#options")
