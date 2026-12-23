"""Administrator tools for persistent VM configuration and scheduled actions."""
from datetime import datetime, timezone as tz

import yaml
from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from libvirt import libvirtError

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from admin.decorators import superuser_only
from instances.models import PowerSchedule, VMProfile
from logs.audit import audit_vm
from vrtManager.create import nocloud_seed
from . import get_instance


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
        text = self.cleaned_data["cloud"].replace("\r\n", "\n")
        if not text.strip():
            return ""
        try:
            if text.splitlines()[0] == "#cloud-config" and isinstance(yaml.safe_load(text), dict):
                return text
        except (yaml.YAMLError, ValueError, RecursionError):
            pass
        raise forms.ValidationError(_("Start with #cloud-config and provide a YAML mapping."))


def snapshot_tree(snapshots, keep):
    """Render a forest including missing parents and cycles, without recursion."""
    names = {s["name"] for s in snapshots}
    children = {}
    for snap in snapshots:
        parent = snap.get("parent")
        children.setdefault(parent if parent in names else "", []).append(snap)
    internal = [s for s in snapshots if not s.get("external")]
    protected = {s["name"] for s in internal[:keep]}
    seen, rows = set(), []
    for root in children.get("", []) + snapshots:
        stack = [(root, 0)]
        while stack:
            snap, depth = stack.pop()
            name = snap["name"]
            if name in seen:
                continue
            seen.add(name)
            review = (keep > 0 and name not in protected and not snap.get("current")
                      and not snap.get("children") and not snap.get("external"))
            rows.append((snap, "│  " * min(10, depth) + ("└─ " if depth else ""), review))
            stack.extend((child, depth + 1) for child in reversed(children.get(name, [])))
    return rows


def configuration(vm):
    result = {"Maximum vCPUs": vm.config_vcpu, "Memory (MiB)": vm.config_memory,
              "Description": vm.config_description or ""}
    for disk in vm.config_disks:
        result["Disk " + disk["dev"]] = " · ".join(str(disk.get(k) or "—") for k in ("image", "bus", "format", "size"))
    for net in vm.config_networks:
        result["NIC " + net["mac"]] = " · ".join(str(net.get(k) or "—") for k in ("nic", "model", "type", "state", "filterref"))
    return result


@superuser_only
@sensitive_post_parameters("cloud", "notes")
@never_cache
@require_http_methods(["GET", "POST"])
def manage(request, pk, *, native=False):
    def saved():
        return JsonResponse({"saved": True}) if native else redirect("instances:manage", pk)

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
            if vm.is_template or power not in ("start", "shutdown", "reboot"):
                raise PermissionDenied
            try:
                due = datetime.strptime(request.POST.get("due", ""), "%Y-%m-%dT%H:%M").replace(tzinfo=tz.utc)
                if due <= timezone.now():
                    raise ValueError
            except ValueError:
                if native:
                    return JsonResponse({"due": _("Choose a future time in UTC.")}, status=400)
                messages.error(request, _("Choose a future time in UTC."))
                return saved()
            with audit_vm(request, vm, "schedule " + power):
                PowerSchedule.objects.get_or_create(instance=vm, owner=request.user, uuid=vm.uuid,
                                                    due=due, action=power, defaults={"daily": "daily" in request.POST})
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
    rows, tree = [], []
    try:
        current = configuration(vm)
        before = profile.baseline
        rows = [(k, before.get(k, "—"), current.get(k, "—"), bool(before) and before.get(k) != current.get(k))
                for k in sorted(before.keys() | current.keys())]
        tree = snapshot_tree(vm.snapshots, profile.keep)
    except libvirtError:
        messages.warning(request, _("Some host data is unavailable. Saved settings are still accessible."))
    return render(request, "instances/manage.html", {
        "vm": vm, "profile": profile, "form": form, "rows": rows, "tree": tree,
        "schedules": PowerSchedule.objects.filter(instance=vm).order_by("due")})
