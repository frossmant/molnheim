"""What an administrator keeps for a VM beside its libvirt settings: notes, cloud-init user-data, how many snapshots
to keep, and its scheduled tasks. The forms are in the VM's settings, its Snapshots and its Scheduled tasks."""
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from admin.decorators import superuser_only
from instances import cloudinit
from computes import powersave
from computes.models import Cluster
from instances.chosen import covering
from instances.models import PowerSchedule, SnapshotPolicy, VMProfile
from instances.snapshot_review import snapshot_tree
from logs.audit import audit_vm
from molnheim.middleware import panel_page, same_origin_referer
from vmbackups.models import BackupPolicy
from vrtManager.create import nocloud_seed
from . import _back, get_instance
from .restart import due_time


class ProfileForm(forms.ModelForm):
    keep = forms.IntegerField(min_value=0, max_value=1000, label=gettext_lazy("Snapshots to keep"))
    cloud = forms.CharField(required=False, max_length=65536, strip=False, label=gettext_lazy("Cloud-init user-data"),
                            widget=forms.Textarea(attrs={"rows": 9, "class": "form-control font-monospace"}))

    class Meta:
        model = VMProfile
        fields = ["notes", "cloud", "keep"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 4, "class": "form-control", "maxlength": 8192})}

    def clean_notes(self):
        value = self.cleaned_data["notes"]
        if len(value) > 8192:
            raise forms.ValidationError(_("Notes exceed 8192 characters."))
        return value

    def clean_cloud(self):
        return cloudinit.clean(self.cleaned_data["cloud"])


def configuration(vm):
    result = {"Maximum vCPUs": vm.config_vcpu, "Memory (MiB)": vm.config_memory,
              "Description": vm.config_description or ""}
    for disk in vm.config_disks:
        result["Disk " + disk["dev"]] = " · ".join(str(disk.get(k) or "—") for k in ("image", "bus", "format", "size"))
    for net in vm.config_networks:
        result["NIC " + net["mac"]] = " · ".join(str(net.get(k) or "—") for k in ("nic", "model", "type", "state", "filterref"))
    return result


TABS = {"notes": "options", "cloud": "cloud-init", "keep": "snapshots"}


@superuser_only
@sensitive_post_parameters("cloud", "notes")
@never_cache
@require_http_methods(["GET", "POST"])
def manage(request, pk, *, native=False):
    def saved():
        if native:
            return JsonResponse({"saved": True})
        return redirect(same_origin_referer(request, reverse("instances:scheduled", args=[pk])))

    vm = get_instance(request.user, pk, perm_type="change" if request.method == "POST" else "view")
    profile = VMProfile.objects.filter(instance=vm).first() or VMProfile(instance=vm)
    if request.method == "GET" and request.GET.get("download") == "seed" and profile.cloud:
        response = HttpResponse(nocloud_seed(vm.uuid, vm.name, profile.cloud), content_type="application/x-iso9660-image")
        response["Content-Disposition"] = 'attachment; filename="cidata.iso"'
        return response
    if request.method == "GET" and request.GET.get("download") == "user-data":
        response = HttpResponse(profile.cloud, content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="user-data"'
        return response
    form = ProfileForm(instance=profile)
    if request.method == "POST":
        action = request.POST.get("action")
        if action in TABS and not native:  # one of the three alone, from its own form
            form = ProfileForm({"notes": profile.notes, "cloud": profile.cloud, "keep": profile.keep, action: request.POST.get(action, "")},
                               instance=profile)
            if form.is_valid():
                with audit_vm(request, vm, {"notes": "save notes", "cloud": "save cloud-init user-data", "keep": "save snapshots to keep"}[action]):
                    VMProfile.objects.update_or_create(instance=vm, defaults={action: form.cleaned_data[action]})
                messages.success(request, _("VM settings saved."))
            else:
                messages.error(request, " ".join(error for errors in form.errors.values() for error in errors))
                if action == "cloud":
                    request.session[f"cloud-init-{vm.pk}"] = request.POST.get("cloud", "")[:cloudinit.LONGEST]
            return _back(request, pk, TABS[action])
        if action == "save":
            form = ProfileForm(request.POST, instance=profile)
            if form.is_valid():
                with audit_vm(request, vm, "save VM notes, cloud-init and snapshot policy"):
                    VMProfile.objects.update_or_create(instance=vm, defaults=form.cleaned_data)
                if not native:
                    messages.success(request, _("VM settings saved."))
                return saved()
        elif action == "baseline":
            with audit_vm(request, vm, "save configuration baseline"):
                VMProfile.objects.update_or_create(instance=vm, defaults={"baseline": configuration(vm)})
            return saved()
        elif action == "cancel":
            key = request.POST.get("schedule", "")
            if not key.isascii() or not key.isdigit() or len(key) > 12:
                return HttpResponseBadRequest()
            with audit_vm(request, vm, "cancel power schedule"):
                PowerSchedule.objects.filter(instance=vm, pk=key).delete()
            return saved()
        elif action == "schedule":
            power = request.POST.get("power")
            if vm.is_template or power not in ("start", "shutdown", "reboot", "restart"):
                raise PermissionDenied
            daily = "daily" in request.POST
            if daily and power in ("start", "shutdown"):  # that is for a power saving group
                if native:
                    return JsonResponse({"daily": _("Use a power saving group to shut a VM down every day and start it again.")}, status=400)
                messages.error(request, _("Use a power saving group to shut a VM down every day and start it again."))
                return saved()
            due = due_time(request.POST.get("due", ""))
            if due is None:
                if native:
                    return JsonResponse({"due": _("Choose a future time in UTC.")}, status=400)
                messages.error(request, _("Choose a time to come."))
                return saved()
            with audit_vm(request, vm, "schedule " + power):
                PowerSchedule.objects.get_or_create(instance=vm, owner=request.user, uuid=vm.uuid,
                                                    due=due, action=power, defaults={"daily": daily})
            return saved()
        else:
            return HttpResponseBadRequest()
    if native:
        if request.method == "POST":
            return JsonResponse(form.errors.get_json_data(), status=400)
        data = {"notes": profile.notes, "cloud": profile.cloud, "keep": profile.keep, "baseline": profile.baseline,
                "schedules": list(PowerSchedule.objects.filter(instance=vm).order_by("due").values(
                    "id", "action", "due", "daily"))}
        if request.GET.get("configuration") == "1":
            data["configuration"] = configuration(vm)
            data["snapshots"] = [dict(snap, review=review)
                                 for snap, _branch, review in snapshot_tree(vm.snapshots, profile.keep)]
        return JsonResponse(data)
    return redirect(reverse("instances:instance", args=[pk]) + "#options")  # its parts are on the VM's page


@panel_page
@superuser_only
@never_cache
@require_GET
def scheduled(request, pk):
    """Scheduled tasks: when the VM is started, shut down or restarted, and the schedules that snapshot or back it up."""
    vm = get_instance(request.user, pk, perm_type="view")
    if vm.is_template:
        raise Http404
    return render(request, "instances/scheduled.html", {
        "vm": vm, "power_url": powersave.address(cluster) if (cluster := Cluster.of(vm.compute)) else "", "schedules": PowerSchedule.objects.filter(instance=vm).order_by("due"),
        "snapshots": covering(SnapshotPolicy, vm),
        "backups": covering(BackupPolicy, vm)})
