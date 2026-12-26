"""Installations of patches at a chosen time, and the snapshots taken before installations, deleted once they are old."""
import logging
from datetime import datetime, timedelta

from django.utils import timezone
from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL, libvirtError

from appsettings.models import AppSettings
from operations import jobs
from operations.alerts import alert
from operations.claims import Busy
from operations.models import Operation
from operations.utils import safe_text, said, say
from vrtManager.util import ConnectionFailed, OperationError

from .models import BeforeSnapshot, PatchPlan

logger = logging.getLogger(__name__)
WINDOW = timedelta(hours=6)  # for one that finds its VM busy, or the worker stopped; not in the working day after its night


def submit(user, state, params, key, snapshot=False, by=""):
    """The job, and the one of its snapshot before it. Raises what a refusal raises, before the snapshot is taken."""
    kind = jobs.get_kind("patches.install")
    kind.plan(user, kind.normalize({"state": state.pk, **params}))
    before = None
    if snapshot and state.instance_id:
        name = f"before-patches-{timezone.localtime():%Y%m%d-%H%M}"
        before = jobs.submit("snapshot.create", user, {
            "instance": state.instance_id, "name": name, "description": "Taken before patches were installed", "external": True}, f"{key}-s", by=by)
        BeforeSnapshot.objects.get_or_create(instance=state.instance, name=name, defaults={"owner": user})
    return jobs.submit("patches.install", user, {"state": state.pk, **params, "snapshot": before.pk if before else ""}, key, by=by)


def next_week(due):
    """The same time of day a week later, also over a change of the clocks."""
    local = timezone.localtime(due)
    return timezone.make_aware(datetime.combine(local.date() + timedelta(days=7), local.time()))


def run():
    now = timezone.now()
    for plan in PatchPlan.objects.filter(due__lte=now).select_related("state__instance__compute", "owner").order_by("due"):
        reason, user = None, jobs.standing_in(plan.owner)
        if now - plan.due > WINDOW:
            reason = say(gettext_noop("It could not start within 6 hours of its time"))
        elif user is None:
            reason = say(gettext_noop("There is no active administrator for its jobs to run as"))
        else:
            try:
                submit(user, plan.state, {"which": plan.which, "names": plan.names, "restart": plan.restart},
                       f"patch-plan-{plan.pk}-{int(plan.due.timestamp())}", plan.snapshot, by=jobs.PANEL)
            except (Busy, ConnectionFailed):
                continue  # at a later pass
            except (OperationError, libvirtError, jobs.SubmissionConflict) as error:
                reason = said(error)
        if reason:
            alert(say(gettext_noop("Planned patches not installed: %(name)s"), name=plan.state.name), reason, event="job.failed",
                  vm=plan.state.instance, path="/patches/")
        if plan.weekly:
            due = plan.due
            while due <= now:
                due = next_week(due)
            PatchPlan.objects.filter(pk=plan.pk).update(due=due)
        else:
            plan.delete()
    clean_up(now)


def kept_days():
    value = AppSettings.objects.filter(key="PATCH_SNAPSHOT_DAYS").values_list("value", flat=True).first()
    return int(value) if value and value.isdecimal() else 7


def clean_up(now):
    """Deletes the snapshots whose installation went well, some days later. One of a failed installation stays, and one the VM
    was taken back to: someone needs it."""
    days = kept_days()
    if not days:
        return
    for row in BeforeSnapshot.objects.filter(installed_at__lt=now - timedelta(days=days)).select_related("instance__compute", "owner"):
        if (user := jobs.standing_in(row.owner)) is None:
            return
        if Operation.objects.filter(
                kind="snapshot.revert", state=Operation.SUCCEEDED, params__instance=row.instance_id, params__name=row.name).exists():
            row.delete()
            continue
        if row.instance.compute.maintenance:
            continue
        try:
            if row.name not in row.instance.proxy.instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
                row.delete()  # by the job below, or by hand
                continue
            # one attempt an hour: the same key within it is the same job
            jobs.submit("snapshot.delete", user, {"instance": row.instance_id, "name": row.name}, f"patch-snap-{row.pk}-{now:%Y%m%d%H}", by=jobs.PANEL)
        except (Busy, ConnectionFailed, libvirtError, OperationError, jobs.SubmissionConflict) as error:
            logger.info("the snapshot %s is deleted later: %s", row.name, safe_text(error))
