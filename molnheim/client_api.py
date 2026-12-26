"""Native clients share the panel's queries, access checks and sampling limits."""
from datetime import timedelta

from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.rights import visible_vms, vm_rights
from admin.permissions import IsSuperUser
from computes import hardware, live
from computes.models import Compute
from instances.dashboard import dashboard_data, diagnostics
from instances.models import HostSample, ServiceCheck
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
                              for _kind, at, subject, detail, warning, _job in data["events"][:25]]
        return Response(data)


class Usage(AdminView):
    @extend_schema(parameters=[OpenApiParameter("month", str, description="As 2026-12; this month without it"),
                               OpenApiParameter("organization", str, description="Only its VMs")], responses=dict)
    def get(self, request):
        """What each VM was given in a month, on the mean of the days counted, and what it costs at the panel's prices."""
        from instances.usage_report import as_data, month_of

        text = request.query_params.get("month", "")
        first = month_of(text)
        if text and f"{first:%Y-%m}" != text:
            raise ValidationError({"month": "Give a month that is not in the future, as 2026-12"})
        return Response(as_data(first, request.query_params.get("organization")))


class Services(ClientView):
    @extend_schema(responses=dict)
    def get(self, request):
        """The service checks of the VMs whose details the caller sees: how each is, and how many of its tries were answered on each of the last 30 days."""
        from instances.services import shown

        checks = shown(ServiceCheck.objects.filter(instance__in=visible_vms(request.user)).select_related("instance"))
        return Response({"services": [{
            "id": check.pk, "name": check.name, "kind": check.kind, "address": check.at, "enabled": check.enabled,
            "instance": {"id": check.instance_id, "name": check.instance.name, "uuid": check.instance.uuid},
            "state": check.state or "waiting", "since": check.since, "tried_at": check.tried_at, "detail": check.text, "response_ms": check.took,
            "certificate_ends": check.ends, "answered_percent": check.answers,
            "days": [{"day": item["day"], "tried": item["row"].tried, "answered": item["row"].answered} for item in check.strip if item["row"]],
        } for check in checks if "details" in vm_rights(request.user, check.instance)]})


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
        return Response({"samples": list(rows.values(*METRICS, "disk_io"))})


class Hardware(ClientView):
    permission_classes = [MonitorHosts]

    @extend_schema(responses=dict)
    def get(self, request, compute_id):
        """Most recent host sample with cached sensor and controller readings."""
        host = get_object_or_404(Compute, pk=compute_id)
        sample = HostSample.objects.filter(compute=host).order_by("-at").values(*METRICS, "disk_io", "hardware").first()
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
        rights = frozenset() if vm.compute.read_only else vm_rights(user, vm)
        return Response({
            "details": "details" in (vm_rights(user, vm) or ()),
            "power": "power" in rights,
            "console": can_open_console(user, vm),
            "console_settings": can_manage_console(user, vm),
            "change": "change" in rights,
            "delete": "delete" in rights,
            "snapshot": "snapshot" in rights,
            "backup": "backup" in rights,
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
