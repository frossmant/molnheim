import io
import json
import re
import zipfile
from collections import Counter
from datetime import timedelta

from accounts.rights import may_somewhere, visible_vms
from admin.decorators import superuser_only
from django.contrib import messages
from django.db import connection
from django.db.models import Count, OuterRef, Subquery
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.formats import number_format
from django.utils.translation import gettext as _, ngettext
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from django.views.decorators.cache import never_cache

from django.contrib.auth.decorators import permission_required
from computes.hardware import enabled
from computes.sensors import arranged
from computes import availability
from computes.models import Cluster, Compute
from logs.audit import audit
from logs.models import Logs
from logs.words import told as said_of
from operations.jobs import action_of
from molnheim.build_info import REVISION, VERSION
from molnheim.common_tags import binary_size
from molnheim.middleware import same_origin_referer
from operations.models import Operation, last_seen, worker_gone
from operations.said import in_words
from operations.templatetags.operations import state_label
from operations.utils import shown_label
from . import attention, heatmap, levels
from appsettings.setup import checklist

from .mine import limited
from .models import HostAlarm, HostSample, Instance, MonitorEvent
from .alarm_words import told as alarm_words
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


def graph(host, hours, start, rows):
    charts = []
    for key in ("cpu", "memory", "disk_io", "temperature"):
        if key == "temperature" and not enabled(host):
            continue
        segments = []
        last = None
        bucket = None
        for row in rows:
            value = getattr(row, key)
            if value is None:
                last = None
                continue
            gap = timedelta(hours=2) if row.archived or (last and last.archived) else timedelta(minutes=12)
            if last is None or row.at - last.at > gap:
                segments.append([])
                bucket = None
            x = round((row.at - start).total_seconds() / (hours * 6), 2)
            level = max(0, min(100, round(value / 1.5))) if key == "temperature" else value
            # Bound long chart series to about two readings per horizontal unit.
            if bucket == int(x * 2):
                segments[-1].pop()
            bucket = int(x * 2)
            segments[-1].append(f"{x},{round(100 - level, 3)}")
            last = row
        charts.append((key, [" ".join(s) for s in segments],
                       getattr(rows[-1], key) if rows else None))
    changes = [r for i, r in enumerate(rows) if i == 0 or r.online != rows[i-1].online]
    return charts, rows[-12:][::-1], changes[::-1]


TREND = 96  # parts of the day a level's graph has a point for


def trends(hosts):
    """Give each host what its card shows (meters) and its readings of the last day, averaged for each part of it:
    slots, {metric: {ms since 1970: value}}."""
    now = timezone.now()
    step = 86400 // TREND
    readings = {host.pk: {"cpu": {}, "memory": {}, "disk_io": {}, "disk_iops": {}} for host in hosts}
    for pk, at, *values in HostSample.objects.filter(compute_id__in=list(readings), at__gte=now - timedelta(days=1)).order_by("at") \
            .values_list("compute_id", "at", "cpu", "memory", "disk_io", "disk_iops").iterator():
        slot = int(at.timestamp() // step * step + step / 2) * 1000
        for metric, value in zip(readings[pk], values):
            if value is not None:
                readings[pk][metric].setdefault(slot, []).append(value)
    for host in hosts:
        host.slots = {metric: {slot: sum(values) / len(values) for slot, values in slots.items()} for metric, slots in readings[host.pk].items()}
        host.meters = meters(host)


def meters(host):
    """What the host uses of what it has. Its disk I/O has no known limit: it is drawn to the highest of the day."""
    now = host.sample if host.fresh and host.sample.online else None
    cpu, memory, disk = (getattr(now, metric, None) for metric in ("cpu", "memory", "disk_io"))
    cores, ram = (getattr(host.sample, size, None) for size in ("cores", "ram"))
    peak = max([value for value in (*host.slots["disk_io"].values(), disk) if value is not None], default=None)
    return [
        {"metric": "cpu", "title": _("CPU"), "value": cpu, "width": cpu,
         "note": ngettext("%(count)d CPU", "%(count)d CPUs", cores) % {"count": cores} if cores else ""},
        {"metric": "memory", "title": _("Memory"), "value": memory, "width": memory, "ram": ram,
         "note": "" if not ram else binary_size(ram) if memory is None else f"{binary_size(ram * memory / 100)} / {binary_size(ram)}"},
        {"metric": "disk_io", "title": _("Disk I/O"), "value": disk, "width": round(100 * disk / peak) if disk and peak else 0, "peak": peak,
         "note": _("peak %(rate)s MB/s") % {"rate": number_format(peak, 1)} if peak else "",
         "about": _("The meter is full at the highest of the last 24 hours.")},
    ]


@never_cache
def dashboard(request):
    return render(request, "dashboard.html", dashboard_data(request))


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def alarms(request):
    """Acknowledges or closes a host alarm. What is wrong is on the Needs attention page, the former address of the alarms."""
    if request.method != "POST":
        return redirect("notify:sent" if "delivery" in request.GET else "attention")
    active, key = HostAlarm.objects.filter(resolved_at=None), request.POST.get("id", "")
    if not key.isdecimal() or len(key) > 18:
        return HttpResponse(status=400)
    action = request.POST.get("action")
    if action == "ack":
        changed = active.filter(pk=int(key), acknowledged_at=None).update(
            acknowledged_at=timezone.now(), acknowledged_by=request.user)
        if changed:
            messages.success(request, _("Alarm acknowledged. Monitoring continues."))
    elif action == "resolve":
        # for one no reading will clear, as a replaced disk's; a condition still there opens a new one
        alarm = get_object_or_404(HostAlarm.objects.select_related("compute"), pk=int(key))
        with audit(request, alarm.compute, f"Alarm {alarm.detail}", "resolve") as entry:
            changed = active.filter(pk=alarm.pk).update(resolved_at=timezone.now())
            entry.skip = not changed
        if changed:
            messages.success(request, _("Alarm resolved. A reading that still shows the condition opens a new one."))
    else:
        return HttpResponse(status=400)
    if not changed:
        messages.info(request, _("The status has already changed."))
    return redirect(same_origin_referer(request, reverse("attention")))


def balance(hosts, vms):
    """Review candidates only. Migration still needs the ordinary target checks."""
    eligible = [h for h in hosts if h.fresh and h.sample.online and not h.maintenance
                and None not in (h.sample.cpu, h.sample.memory)]
    if len(eligible) < 2:
        return
    pressure = lambda h: max(h.sample.cpu, h.sample.memory)
    for host in eligible:
        if pressure(host) < 75:
            continue
        target = min((peer for peer in eligible if peer.pk != host.pk and host.shares_cluster(peer)), key=pressure, default=None)
        if target and pressure(target) <= 65 and pressure(host) - pressure(target) >= 25:
            guests = [vm for vm in vms if vm["compute_id"] == host.pk and not vm["is_template"]]
            if guests:
                yield host, target, guests


def told(logs, jobs):
    """The rows of the log and of the jobs, each action once: a job writes its row of the log as it ends, and is
    shown itself, as it leads to the details."""
    rows, left = [], list(logs)
    for op in jobs:
        done = op.kind == "panel.change" and op.state == Operation.SUCCEEDED
        failed = op.state in (Operation.FAILED, Operation.UNCERTAIN)
        rows.append(("change" if op.kind == "panel.change" else "job", op.finished_at or op.created_at, op.resource_label,
                     in_words(op) if done else f"{in_words(op)} · {state_label(op.state)}", failed, op.pk))
        if op.finished_at is None:
            continue
        names = {op.resource_label, op.resource_label.rsplit("/", 1)[-1]} - {""}
        own = next((row for row in left if row.user == op.username and abs((row.date - op.finished_at).total_seconds()) < 3
                    and (row.instance in names or any(row.message.startswith(name + ":") for name in names))), None)
        if own:
            left.remove(own)
    for row in left:
        subject = row.instance or row.host or row.user
        rows.append(("change", row.date, subject, said_of(row.message, f"VM {subject}")[0], row.success is False, None))
    return rows


def folded(events):
    """The rows of Recent activity: events (the newest first) that say the same one after another, each among those of
    its kind, are one row, at the newest's time, with how many they are and since when."""
    rows, last = [], {}
    for kind, at, *said, job in events:
        row = last.get(kind)
        if row and row["said"] == said:
            row.update(count=row["count"] + 1, since=at)
        else:
            row = last[kind] = {"kind": kind, "at": at, "said": said, "job": job, "count": 1, "since": at}
            rows.append(row)
    return [{**row, "subject": row["said"][0], "detail": row["said"][1], "warning": row["said"][2]} for row in rows]


def guarded(hosts):
    """How many VMs are redundant, for one line: {all, on, look}, or None where there are no redundancy groups.
    hosts: those of a level, or None for all."""
    if not any(Cluster.objects.values_list("redundancy", flat=True)):
        return None
    vms = Instance.objects.filter(is_template=False).select_related("compute")
    vms = list(vms if hosts is None else vms.filter(compute__in=hosts))
    states = list(availability.standing(vms).values())
    ready, look = states.count(availability.READY), states.count(availability.LOOK)
    return {"all": len(vms), "on": ready + look, "look": look} if ready or look else None


def dashboard_data(request, charts=True):
    user = request.user
    vms = Instance.objects.order_by("name")
    vms = visible_vms(user, vms)
    ops = Operation.visible_to(user).only("resource_label", "username", "params", "kind", "result", "phase", "created_at", "finished_at", "state").order_by("-created_at")
    recent = list(ops.exclude(kind="panel.maintenance", state=Operation.SUCCEEDED)[:6])
    failed = ops.filter(state__in=[Operation.FAILED, Operation.UNCERTAIN], resolution="")
    unsolved = list(failed[:8])
    for op in recent + unsolved:
        op.display = shown_label(op, user)
        op.action = _(action_of(op))
    context = {"vms": list(vms.values("pk", "name", "uuid", "is_template", "compute_id")),
               "recent": recent, "attention": unsolved, "active": ops.filter(state__in=Operation.ACTIVE).count()}
    context["instance_count"] = sum(not vm["is_template"] for vm in context["vms"])
    context.update(may_clone=may_somewhere(user, "clone"), blueprints=[vm for vm in context["vms"] if vm["is_template"]], failed_count=failed.count())
    if user.is_superuser:
        from .workspace import new_alarms

        context["attention_count"], context["alarm_count"] = attention.count(), len(new_alarms())
        top = charts and not levels.scope(request)
        context["setup"] = checklist(user) if top else None
        context["setup_hidden"] = bool(top and not context["setup"] and checklist(user, hidden=True))
    names, hosts = (), None
    if charts and not user.has_perm("accounts.monitor_hosts"):
        context["mine"], context["limited"] = True, bool(limited(user))
    if user.has_perm("accounts.monitor_hosts"):
        names = levels.scope(request)
        hosts = levels.within(latest(), names)
        if user.is_superuser:
            context["moves"] = list(balance(hosts, context["vms"]))
        ranges = {"live": 0.5, "1": 1, "24": 24, "168": 168, "720": 720, "8760": 8760}
        hours = ranges.get(request.GET.get("hours"), 0.5 if user.is_superuser else 24)
        intervals = (5, 10, 30, 60)
        context.update(intervals=intervals, refresh=next((n for n in intervals if str(n) == request.GET.get("refresh")), 5))
        context["half_hour"] = hours == 0.5
        selected = next((h for h in hosts if str(h.pk) == request.GET.get("host")), hosts[0] if hosts else None)
        if hosts and charts:
            ids = set(request.GET.getlist("host"))
            chosen = [host for host in hosts if str(host.pk) in ids] or (hosts if ids == {"all"} else [])
            start = timezone.now() - timedelta(hours=hours)
            trends(hosts)
            guests = Counter(vm["compute_id"] for vm in context["vms"] if not vm["is_template"])
            shown = levels.fork(names, hosts) if not names and hosts else names
            context["level"] = level = levels.overview(shown, hosts, guests)
            if shown != names:  # the first page, but of the only organization, site or cluster there is
                level.update(depth=0, crumbs=[], query="")
            if names:
                context["instance_count"] = level["vms"]
                context["alarms"] = HostAlarm.objects.filter(resolved_at=None, compute__in=hosts).select_related("compute").order_by("-opened_at")
            # the hosts of a cluster have its page; above it, those of a small level only
            context["hosts_shown"] = len(names) == len(levels.KEYS) or len(hosts) <= levels.SHOWN or bool(ids)
            samples = {host.pk: [] for host in chosen}
            query = HostSample.objects.filter(compute_id__in=list(samples), at__gte=start)
            for row in query.defer("hardware", "warnings").order_by("at").iterator():
                samples[row.compute_id].append(row)
            lines = {}
            for i, host in enumerate(hosts):
                host.chosen = host.pk in samples
                host.hue = (i * 137 + 213) % 360
                if host.chosen:
                    host.hardware_enabled = enabled(host)
                    host.sensors = arranged(host, host.sample)
                    series, host.history, host.changes = graph(host, hours, start, samples[host.pk])
                    for key, segments, value in series:
                        lines.setdefault(key, []).append((host, segments, value))
            context.update(chosen=chosen, charts=lines.items(), chart_start=start.timestamp() * 1000)
        context.update(hosts=hosts, selected=selected, hours=hours, limits=thresholds(),
                       offline=sum(h.fresh and not h.sample.online and not h.off_since for h in hosts), switched_off=sum(h.fresh and not h.sample.online and h.off_since is not None for h in hosts),
                       unknown_hosts=sum(not h.fresh for h in hosts),
                       online=sum(h.fresh and h.sample.online for h in hosts),
                       certificates=certificates(timezone.now()))
    if charts and user.is_superuser:
        context["guarded"] = guarded(hosts if names else None)
    if charts:
        context["heat"] = heatmap.build(user, levels.fork(names, hosts) if hosts and not names else names, hosts)
    if user.has_perm("accounts.view_events"):
        events = [("alarm", e.at, e.subject, alarm_words(e.detail), e.warning, None) for e in MonitorEvent.objects.order_by("-at")[:25]]
        logs, jobs = list(Logs.objects.order_by("-date")[:25]), list(ops[:25])
        alarms = list(events)
        events.extend(("change", e.date, e.instance or e.host or e.user, e.message, e.success is False, None) for e in logs)
        events.extend(("job", op.finished_at or op.created_at, op.resource_label, f"{_(action_of(op))} · {state_label(op.state)}",
                       op.state in (Operation.FAILED, Operation.UNCERTAIN), op.pk) for op in jobs)
        context["events"] = sorted(events, key=lambda row: row[1], reverse=True)
        context["activity"] = folded(sorted(alarms + told(logs, jobs), key=lambda row: row[1], reverse=True))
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
