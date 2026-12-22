import io
import json
import re
import zipfile
from datetime import timedelta

from django.db import connection
from django.db.models import Count, OuterRef, Subquery
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from django.contrib.auth.decorators import permission_required
from computes.hardware import enabled
from computes.models import Compute
from logs.models import Logs
from operations.jobs import label_of
from molnheim.build_info import REVISION, VERSION
from operations.models import Operation, last_seen, worker_gone
from operations.utils import shown_label
from .models import HostSample, Instance, MonitorEvent
from .monitoring import METRICS, certificates, thresholds


def latest():
    last = HostSample.objects.filter(compute=OuterRef("pk")).order_by("-at").values("pk")[:1]
    hosts = list(Compute.objects.annotate(sample_id=Subquery(last)).order_by("name"))
    samples = HostSample.objects.in_bulk([h.sample_id for h in hosts if h.sample_id])
    cutoff = timezone.now() - timedelta(minutes=15)
    for host in hosts:
        host.sample = samples.get(host.sample_id)
        host.fresh = host.sample is not None and host.sample.at >= cutoff
    return hosts


def graph(host, hours):
    now = timezone.now()
    start = now - timedelta(hours=hours)
    rows = list(HostSample.objects.filter(compute=host, at__gte=start).defer("hardware").order_by("at"))
    charts = []
    for key in (*METRICS, "temperature"):
        if key == "temperature" and not enabled(host):
            continue
        segments = []
        last = None
        for row in rows:
            value = getattr(row, key)
            if value is None:
                last = None
                continue
            if last is None or row.at - last > timedelta(minutes=12):
                segments.append([])
            x = round((row.at - start).total_seconds() / (hours * 6))
            level = max(0, min(100, round(value / 1.5))) if key == "temperature" else value
            segments[-1].append(f"{x},{100-level}")
            last = row.at
        charts.append((key, [" ".join(s + s[:1] if len(s) == 1 else s) for s in segments],
                       getattr(rows[-1], key) if rows else None))
    changes = [r for i, r in enumerate(rows) if i == 0 or r.online != rows[i-1].online]
    return charts, rows[-12:][::-1], changes[::-1]


@never_cache
def dashboard(request):
    return render(request, "dashboard.html", dashboard_data(request))


def dashboard_data(request, charts=True):
    user = request.user
    vms = Instance.objects.order_by("name")
    if not (user.is_superuser or user.has_perm("instances.view_instances")):
        vms = vms.filter(userinstance__user=user).distinct()
    ops = Operation.visible_to(user).only("resource_label", "kind", "created_at", "finished_at", "state").order_by("-created_at")
    recent = list(ops[:6])
    failed = ops.filter(state__in=[Operation.FAILED, Operation.UNCERTAIN], resolution="")
    attention = list(failed[:8])
    for op in recent + attention:
        op.display = shown_label(op, user)
        op.action = label_of(op.kind)
    context = {"vms": list(vms.values("pk", "name", "uuid", "is_template")),
               "recent": recent, "attention": attention, "active": ops.filter(state__in=Operation.ACTIVE).count()}
    context.update(blueprints=[vm for vm in context["vms"] if vm["is_template"]], failed_count=failed.count())
    if user.has_perm("accounts.monitor_hosts"):
        hosts = latest()
        hours = 168 if request.GET.get("hours") == "168" else 24
        selected = next((h for h in hosts if str(h.pk) == request.GET.get("host")), hosts[0] if hosts else None)
        if selected and charts:
            context["hardware_enabled"] = enabled(selected)
            context["charts"], context["history"], context["changes"] = graph(selected, hours)
        context.update(hosts=hosts, selected=selected, hours=hours, limits=thresholds(),
                       online=sum(h.fresh and h.sample.online for h in hosts),
                       certificates=certificates(timezone.now()))
    if user.has_perm("accounts.view_events"):
        events = [(e.at, e.subject, e.detail, e.warning) for e in MonitorEvent.objects.order_by("-at")[:25]]
        events.extend((e.date, e.instance or e.host or e.user, e.message, e.success is False)
                      for e in Logs.objects.order_by("-date")[:25])
        events.extend((op.finished_at or op.created_at, op.resource_label, f"{label_of(op.kind)} · {op.state}",
                       op.state in (Operation.FAILED, Operation.UNCERTAIN)) for op in ops[:25])
        context["events"] = sorted(events, key=lambda row: row[0], reverse=True)[:25]
    return context


@never_cache
@permission_required("accounts.download_diagnostics", raise_exception=True)
def diagnostics(request):
    # Positive list only. No raw logs, identifiers, configuration, URLs or libvirt XML.
    summary = {"version": VERSION, "worker_online": not worker_gone(last_seen()),
               "revision": REVISION if re.fullmatch("[0-9a-f]{7,40}", REVISION) else "unknown",
               "database": connection.vendor, "vms": Instance.objects.count(), "thresholds": thresholds(),
               "certificate_warnings": len(certificates(timezone.now())),
               "jobs": dict(Operation.objects.filter(state__in=Operation.ACTIVE + Operation.TERMINAL)
                            .values_list("state").annotate(total=Count("pk")).order_by())}
    hosts = [{"fresh": h.fresh, "online": h.sample.online if h.sample else None,
              **{k: getattr(h.sample, k, None) for k in METRICS}} for h in latest()]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("summary.json", json.dumps(summary, indent=2))
        archive.writestr("hosts.json", json.dumps(hosts, indent=2))
    response = HttpResponse(buf.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = 'attachment; filename="molnheim-diagnostics.zip"'
    return response
