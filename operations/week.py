"""What is planned for the next seven days on one page: backups and their tests, snapshots, patches, power, the panel's own backup and VMs whose time
is up; and where two of them meet on one VM or one backup target."""
from datetime import datetime, time, timedelta

from django.db.models import Max, Min
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only

DAYS = 7
FULL, EMPTY, LEAST = 4.4, 0.8, 2.1  # rem: an hour with plans, one without, and the lowest box
SHORT = timedelta(minutes=10)  # how long what tells no time of its own is drawn


def _at(day, clock):
    return timezone.make_aware(datetime.combine(day, clock.replace(tzinfo=None)))


def _names(vms):
    names = [vm.name for vm in vms]
    return ", ".join(names[:4]) + (f" +{len(names) - 4}" if len(names) > 4 else "")


def _count(vms):
    return ngettext("%(count)s VM", "%(count)s VMs", len(vms)) % {"count": len(vms)}


def _took(policy):
    """How long the schedule's backups took together the last time."""
    from vmbackups.models import BackupRun

    day = BackupRun.objects.filter(policy=policy, operation__finished_at__isnull=False).aggregate(day=Max("day"))["day"]
    if day is None:
        return SHORT
    span = BackupRun.objects.filter(policy=policy, day=day).aggregate(start=Min("operation__started_at"), end=Max("operation__finished_at"))
    return max(SHORT, min(timedelta(hours=12), span["end"] - span["start"])) if span["start"] and span["end"] else SHORT


def planned(start, days):
    """[{kind, title, note, start, end, url, vms: ids, target}] from start on."""
    from appsettings.models import PanelBackup
    from computes.models import Compute, PowerSaving
    from computes.powersave import quiet
    from instances.models import Instance, PowerSchedule, SnapshotPolicy, VMSample
    from patches.models import PatchPlan
    from vmbackups.models import BackupPolicy

    found, end = [], _at(days[-1] + timedelta(days=1), time())

    def add(kind, title, note, begins, lasts, url, vms=(), target=None):
        if start <= begins < end or begins < start < begins + lasts:
            found.append({"kind": kind, "title": title, "note": note, "start": begins, "end": begins + lasts, "url": url, "vms": {vm.pk for vm in vms}, "target": target})

    for policy in BackupPolicy.objects.filter(enabled=True).select_related("target"):
        vms, lasts = list(policy.vms()), _took(policy)
        if not vms:
            continue
        for day in days:
            begins = _at(day, policy.time)
            add("backup", policy.name, f"{_count(vms)} · {policy.target.name}", begins, lasts, reverse("vmbackups:policy", args=[policy.pk]), vms, policy.target_id)
            if policy.test_weekly and day.weekday() < min(7, policy.test_weekly):
                tested = begins + timedelta(hours=1)
                add("test", _("Restore test"), policy.name, tested if timezone.localdate(tested) == day else _at(day, time()), SHORT, reverse("vmbackups:policy", args=[policy.pk]))
    for policy in SnapshotPolicy.objects.filter(enabled=True).select_related("tag"):
        vms = list(policy.vms())
        for day in days:
            if vms and str(day.weekday()) in policy.weekdays:
                add("snapshot", policy.name, _count(vms), _at(day, policy.time), SHORT, reverse("instances:snapshot_schedule", args=[policy.pk]), vms)
    for plan in PatchPlan.objects.filter(due__lt=end).select_related("state__instance", "state__compute"):
        vm = plan.state.instance
        note = (vm or plan.state.compute).name if vm or plan.state.compute else plan.state.name
        add("patch", _("Install patches and restart") if plan.restart else _("Install patches"), note, plan.due, timedelta(minutes=30), reverse("patches:detail", args=[plan.state_id]), [vm] if vm else ())
    words = {"start": _("Start"), "shutdown": _("Shut down"), "force_off": _("Force off"), "restart": _("Restart")}
    for row in PowerSchedule.objects.filter(due__lt=end).select_related("instance"):
        for day in range(DAYS if row.daily else 1):
            add("power", words.get(row.action, row.action), row.instance.name, row.due + timedelta(days=day), SHORT, reverse("instances:instance", args=[row.instance_id]), [row.instance])
    for row in PowerSaving.objects.filter(enabled=True).select_related("cluster"):
        members = [host for host in Compute.objects.prefetch_related("tags") if row.cluster.contains(host)]
        # a VM that has not run for a day is shut off: it does not move, and its backups are skipped while its host is off
        idle = Instance.objects.filter(compute__in=members, is_template=False).exclude(
            pk__in=VMSample.objects.filter(at__gte=timezone.now() - timedelta(days=1), cpu__isnull=False).values("instance"))
        for day in days:
            if str(day.weekday()) in row.weekdays and len(members) > 1:
                begins, ends = quiet(row, day)
                add("saving", _("Power saving"), f"{row.starts} {row.cluster.name}", begins, ends - begins,
                    reverse("balance") + "?" + urlencode({"site": row.cluster.datacenter, "customer": row.cluster.customer, "cluster": row.cluster.name}) + "#power-saving", idle)
    own = PanelBackup.objects.filter(pk=1).first() or PanelBackup()
    if own.enabled and PanelBackup.scheduling_allowed():
        for day in days:
            add("panel", _("Backup of the panel"), "", _at(day, own.daily), SHORT, reverse("vmbackups:panel"))
    for vm in Instance.objects.filter(is_template=False, expires__gte=days[0], expires__lte=days[-1]):
        add("expiry", _("Its time is up"), vm.name, _at(vm.expires, time()), SHORT, reverse("instances:instance", args=[vm.pk]), [vm])
    return sorted(found, key=lambda row: (row["start"], row["title"]))


def meet(rows):
    """Gives each row clash: the titles of those at the same time on one of its VMs, or that write to the same backup target."""
    for row in rows:
        row["clash"] = []
    for index, row in enumerate(rows):
        for other in rows[index + 1:]:
            if other["start"] >= row["end"]:
                break
            if row["vms"] & other["vms"] or row["target"] is not None and row["target"] == other["target"]:
                row["clash"].append(other["title"])
                other["clash"].append(row["title"])


def scale(rows):
    """[(height)] of the 24 hours: one in which nothing is planned on any day is low, so that a busy night has room."""
    busy = set()
    for row in rows:
        begins, ends = timezone.localtime(row["start"]), timezone.localtime(row["end"] - timedelta(seconds=1))
        for number in range(min(24, int((row["end"] - row["start"]).total_seconds() // 3600) + 2)):
            if (at := begins + timedelta(hours=number)) <= ends or at.hour == ends.hour:
                busy.add(at.hour)
    return [FULL if hour in busy else EMPTY for hour in range(24)]


def lanes(rows, day, heights):
    """The rows of one day with where they are drawn, in rem; those at the same time beside each other."""
    begin, finish, shown = _at(day, time()), _at(day + timedelta(days=1), time()), []

    def place(moment):
        if moment >= finish:
            return sum(heights)
        local = timezone.localtime(max(moment, begin))
        return sum(heights[:local.hour]) + heights[local.hour] * local.minute / 60
    for row in rows:
        if row["start"] < finish and row["end"] > begin:
            top = place(row["start"])
            shown.append({**row, "from": top, "to": max(top + LEAST, place(row["end"]))})
    group, until = [], -1
    def close():
        ends = []
        for item in group:
            lane = next((n for n, end in enumerate(ends) if end <= item["from"]), len(ends))
            ends[lane:lane + 1] = [item["to"]]
            item["lane"] = lane
        for item in group:
            item.update(left=round(100 * item["lane"] / len(ends), 2), width=round(100 / len(ends), 2), top=round(item["from"], 2), height=round(item["to"] - item["from"], 2))
    for item in shown:
        if item["from"] >= until:
            close()
            group = []
        group.append(item)
        until = max(until, item["to"])
    close()
    return shown


KINDS = ("backup", "test", "snapshot", "patch", "power", "panel", "saving", "expiry")

WHOLE = ("saving", "expiry")  # told of a day, above its hours


@never_cache
@superuser_only
@require_GET
def week(request):
    today = timezone.localdate()
    days = [today + timedelta(days=number) for number in range(DAYS)]
    rows = planned(_at(today, time()), days)
    meet(rows)
    now, heights = timezone.localtime(), scale([row for row in rows if row["kind"] not in WHOLE])
    timed = [row for row in rows if row["kind"] not in WHOLE]
    names = dict(zip(KINDS, (_("Backups"), _("Restore tests"), _("Snapshots"), _("Patches"), _("Power"), _("The panel's own"), _("Power saving"), _("End days"))))
    return render(request, "operations/week.html", {
        "days": [{"day": day, "rows": lanes(timed, day, heights), "whole": [row for row in rows if row["kind"] in WHOLE and timezone.localdate(row["start"]) == day],
                  "now": round(sum(heights[:now.hour]) + heights[now.hour] * now.minute / 60, 2) if day == today else None} for day in days],
        "height": sum(heights) + 1, "hours": [{"clock": f"{hour:02d}:00", "top": round(sum(heights[:hour]), 2)} for hour in range(24) if heights[hour] == FULL or hour % 4 == 0], "clashes": [row for row in rows if row["clash"]],
        "kinds": [(kind, names[kind]) for kind in KINDS if any(row["kind"] == kind for row in rows)], "zone": timezone.get_default_timezone_name(), "any": bool(rows)})
