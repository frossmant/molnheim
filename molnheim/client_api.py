"""Native clients share the panel's queries, access checks and sampling limits."""
from datetime import timedelta

from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from admin.permissions import IsSuperUser
from computes import hardware, live
from computes.models import Compute
from instances.dashboard import dashboard_data, diagnostics
from instances.models import HostSample
from instances.utils import can_manage_console, can_open_console
from instances.views import get_instance, stats
from instances.views.manage import manage


@method_decorator(never_cache, name="dispatch")
class ClientView(APIView):
    renderer_classes = [JSONRenderer]


class AdminView(ClientView):
    permission_classes = [IsSuperUser]


METRICS = ("at", "online", "cpu", "memory", "storage", "temperature", "warnings")


class Dashboard(ClientView):
    @extend_schema(responses=dict)
    def get(self, request):
        """Visible VMs, templates and jobs. Administrators also get host health and events."""
        data = dashboard_data(request, charts=False)
        for key in ("recent", "attention"):
            data[key] = [{"id": op.pk, "resource": op.display, "action": op.action, "state": op.state,
                          "created": op.created_at, "finished": op.finished_at} for op in data[key]]
        if "hosts" in data:
            data.pop("selected")
            data.pop("hours")
            data["hosts"] = [{"id": h.pk, "name": h.name, "fresh": h.fresh, "live": request.user.is_superuser and hardware.enabled(h),
                              "sample": {k: getattr(h.sample, k) for k in METRICS} if h.sample else None}
                             for h in data["hosts"]]
        if "events" in data:
            data["events"] = [{"at": at, "subject": subject, "detail": detail, "warning": warning}
                              for at, subject, detail, warning in data["events"]]
        return Response(data)


class MonitorHosts(BasePermission):
    def has_permission(self, request, view):
        return request.user.has_perm("accounts.monitor_hosts")


class History(ClientView):
    permission_classes = [MonitorHosts]

    @extend_schema(responses=dict)
    def get(self, request, compute_id):
        """Chronological host samples for the last 1–168 hours (default 24)."""
        host = get_object_or_404(Compute, pk=compute_id)
        hours = serializers.IntegerField(min_value=1, max_value=168).run_validation(request.GET.get("hours", 24))
        start = timezone.now() - timedelta(hours=hours)
        rows = HostSample.objects.filter(compute=host, at__gte=start).order_by("at")
        return Response({"samples": list(rows.values(*METRICS))})


class Hardware(ClientView):
    permission_classes = [MonitorHosts]

    @extend_schema(responses=dict)
    def get(self, request, compute_id):
        """Most recent host sample with cached sensor and controller readings."""
        host = get_object_or_404(Compute, pk=compute_id)
        sample = HostSample.objects.filter(compute=host).order_by("-at").values(*METRICS, "hardware").first()
        return Response({"enabled": hardware.enabled(host), "sample": sample})


class Live(AdminView):
    @extend_schema(responses={200: dict, 503: dict})
    def get(self, request, compute_id):
        """Sample an opted-in Linux host. Poll at most once every five seconds."""
        host = get_object_or_404(Compute, pk=compute_id)
        if not hardware.enabled(host):
            raise Http404
        data = live.read_sample(host)
        if "error" in data:
            return Response({"detail": data["error"]}, status=503)
        data["uptime_seconds"] = int(data.pop("uptime").total_seconds())
        return Response(data)


class Diagnostics(ClientView):
    @extend_schema(responses={(200, "application/zip"): bytes})
    def get(self, request):
        """Download the sanitized system diagnostics ZIP."""
        return diagnostics(request)


class Access(ClientView):
    @extend_schema(responses=dict)
    def get(self, request, pk):
        """Current user's VM rights. State and quota checks still apply at execution."""
        user = request.user
        vm = get_instance(user, pk)
        owner = vm.userinstance_set.filter(user=user).first()
        editable = not vm.compute.read_only and (user.is_superuser or not vm.is_template or user.is_staff)
        change = editable and (user.is_superuser or bool(owner and owner.is_change))
        return Response({
            "power": not vm.compute.read_only and (user.is_superuser or bool(owner and owner.is_power)),
            "console": can_open_console(user, vm),
            "console_settings": can_manage_console(user, vm),
            "change": change,
            "delete": editable and (user.is_superuser or bool(owner and owner.is_delete)),
            "snapshot": change and user.has_perm("instances.snapshot_instances"),
            "backup": change and user.has_perm("instances.backup_instances"),
        })


class Statistics(ClientView):
    @extend_schema(responses=dict)
    def get(self, request, pk):
        """VM CPU, memory, disk and NIC counters. Send the previous sample in ?sample= for rates."""
        return stats(request, pk)


class ManagementAction(serializers.Serializer):
    action = serializers.ChoiceField(choices=["save", "baseline", "schedule", "cancel"])
    notes = serializers.CharField(required=False, allow_blank=True, max_length=8192)
    cloud = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, max_length=65536)
    keep = serializers.IntegerField(required=False, min_value=0, max_value=1000)
    power = serializers.ChoiceField(required=False, choices=["start", "shutdown", "reboot"])
    due = serializers.CharField(required=False)
    daily = serializers.BooleanField(required=False)
    schedule = serializers.IntegerField(required=False, min_value=1, max_value=999999999999)

    def validate(self, attrs):
        required = {"save": ("notes", "cloud", "keep"), "schedule": ("power", "due"), "cancel": ("schedule",)}
        missing = {k: "Required" for k in required.get(attrs["action"], ()) if k not in attrs}
        if missing:
            raise serializers.ValidationError(missing)
        return attrs


@method_decorator(sensitive_post_parameters(), name="dispatch")
class Management(AdminView):
    @extend_schema(responses=dict)
    def get(self, request, pk):
        """Notes, cloud-init, baseline and schedules. Add ?configuration=1 for live configuration and snapshot tree."""
        return manage(request._request, pk, native=True)

    @extend_schema(request=ManagementAction, responses=dict)
    def post(self, request, pk):
        """Save the complete profile, capture a baseline, schedule power in UTC or cancel by schedule ID."""
        form = ManagementAction(data=request.data)
        form.is_valid(raise_exception=True)
        fields = QueryDict(mutable=True)
        for field, value in form.validated_data.items():
            if value is not False:
                fields[field] = str(value)
        request._request.POST = fields
        return manage(request._request, pk, native=True)
