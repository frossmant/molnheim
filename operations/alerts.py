# Modified for Molnheim.
"""Tells the notification targets (NotifyTarget) of the panel's events (operations.events). alert() queues one for
each target that wants it in the caller's transaction, so a failed send never holds up the change it tells of;
send(), a periodic task of the worker, sends them (operations.notify) and tries again at the next passes."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from . import notify, webpush
from .events import CRITICAL, EVENTS, INFO, WARNING
from .models import Alert, Delivery, NotifyTarget, PushDevice
from .utils import safe_text, say, words

logger = logging.getLogger(__name__)

TRIES = 10  # passes, about a minute apart, before a notice is given up
ROWS = 20  # notices a target gets a pass
TOGETHER = 200  # of its quiet hours, in one message
KEPT = timedelta(days=30)


def wanted(*events):
    """Whether a target that is on wants one of the events: what is only read to tell of it can be left."""
    return any(set(events) & set(chosen) for chosen in NotifyTarget.objects.filter(enabled=True).values_list("events", flat=True))


def _reaches(target, compute, vm):
    clusters = target.clusters.all()
    if clusters and not (compute and any(cluster.contains(compute) for cluster in clusters)):
        return False
    # a VM that is gone has no tags any more: it is told of
    return not (target.tags and vm is not None and vm.pk and not vm.tags.filter(name__in=target.tags).exists())


def alert(subject, text, *, event="job.failed", level=None, resolved=False, compute=None, vm=None, host="", vm_name="", uuid="", user="", path=""):
    """Queues the event (subject, text: messages, operations.utils.say) for the targets that want it; none while
    there is none. vm and compute, or their names when they are gone, say what it is of. It never stops the change it
    tells of: a failure is logged, in a savepoint of the caller's transaction."""
    try:
        with transaction.atomic():
            targets = [target for target in NotifyTarget.objects.filter(enabled=True) if event in target.events and (target.recoveries or not resolved)]
            if not targets:
                return
            compute = compute or (vm.compute if vm is not None else None)
            uuid = vm.uuid if vm is not None else uuid
            row = Alert(subject=subject, text=text, event=event, level=level or EVENTS[event].level, resolved=resolved, username=user,
                        host=(compute.name if compute else host)[:255], vm=(vm.name if vm is not None else vm_name)[:255], uuid=uuid, path=path)
            same = Alert.objects.filter(event=event, resolved=resolved, host=row.host, vm=row.vm, uuid=uuid)
            if not (row.host or row.vm):  # of neither: the same only when it says the same
                same = same.filter(subject=subject)
            targets = [target for target in targets if _reaches(target, compute, vm) and not (target.repeat and same.filter(
                deliveries__target=target, created_at__gt=timezone.now() - timedelta(minutes=target.repeat)).exists())]
            if targets:
                row.save()
                Delivery.objects.bulk_create(Delivery(alert=row, target=target) for target in targets)
    except Exception:
        logger.exception("queueing an alert failed")


def message(target, row):
    """The alert in the target's language, as the senders take it: text by name."""
    with translation.override(target.language or settings.LANGUAGE_CODE):
        found = {
            "subject": words(row.subject), "text": "\n".join(words([each]) for each in row.text) if row.event == "panel.summary" else words(row.text), "event": row.event, "level": row.level, "resolved": row.resolved,
            "name": _(EVENTS[row.event].name) if row.event in EVENTS else row.event,
            "time": timezone.localtime(row.created_at or timezone.now()).isoformat(timespec="milliseconds"),
            "host": row.host, "vm": row.vm, "uuid": row.uuid, "user": row.username,
            "url": target.address.rstrip("/") + row.path if target.address and row.path else target.address}
        if row.resolved:
            found["subject"] = _("Over: %(subject)s") % {"subject": found["subject"]}
        found["facts"] = notify._facts(found)
    if target.kind == "browser":
        found["devices"] = webpush.devices(row)
    return found


def test(target):
    """A test event sent to the target at once; its error, None when it took it."""
    row = Alert(subject=say(gettext_noop("Test notification")), text=say(gettext_noop("Molnheim sends its events to %(target)s."), target=target.name),
                event="panel.test", level=INFO, path="/")
    return _attempt(target.kind, target.config, [message(target, row)])[0]


def urgent(row):
    return row.alert.level == CRITICAL and not row.alert.resolved


def _joins(target):
    """Whether the target's messages are read by people, for whom those of its quiet hours are one."""
    return target.kind in ("rocketchat", "email") or target.kind == "webhook" and target.config.get("format") == "slack"


def together(target, rows):
    """What came in the quiet hours as one message: a line each, the oldest first."""
    rows = sorted(rows, key=lambda row: row.alert_id)
    level = WARNING if any(row.alert.level == WARNING and not row.alert.resolved for row in rows) else INFO
    found = message(target, Alert(subject=say(gettext_noop("%(count)s notifications of the quiet hours"), count=len(rows)), text=[], event="panel.quiet", level=level, path="/activity/"))
    lines = []
    for row in rows:
        with translation.override(target.language or settings.LANGUAGE_CODE):
            subject = words(row.alert.subject)
            lines.append(f"{timezone.localtime(row.alert.created_at):%H:%M} " + (_("Over: %(subject)s") % {"subject": subject} if row.alert.resolved else subject))
    found["text"] = "\n".join(lines)
    return found


def _attempt(kind, config, messages):
    """Sends the messages in turn until one fails: [None for each sent, then the error]."""
    results = []
    for each in messages:
        try:
            notify.send(kind, config, each)
        except Exception as err:
            return [*results, safe_text(str(err) or type(err).__name__)[:500]]
        results.append(None)
    return results


def _claim(row):
    return Delivery.objects.filter(pk=row.pk, tries=row.tries, sent_at=None).update(tries=F("tries") + 1)


def send():
    """The deliveries not made yet, the least tried first, ROWS of a target a pass, only the critical in its quiet hours, all targets at once: one that
    does not answer holds up none of the others, and takes one timeout a pass. Each is claimed first: a worker that
    took over meanwhile does not send it again. Returns the names of the targets that failed."""
    Alert.objects.filter(created_at__lt=timezone.now() - KEPT).delete()
    work, now = [], timezone.now()
    for target in NotifyTarget.objects.filter(enabled=True, deliveries__sent_at=None, deliveries__tries__lt=TRIES).distinct():
        rows, quiet = [], target.quiet_at(now)
        waiting = Delivery.objects.filter(target=target, sent_at=None, tries__lt=TRIES).select_related("alert").order_by("tries", "pk")
        if quiet:
            waiting = waiting.filter(alert__level=CRITICAL, alert__resolved=False)
        chosen = list(waiting[:ROWS])
        one = []
        if not quiet and target.quiet_from and _joins(target):
            one = [row for row in waiting.exclude(alert__event="panel.summary")[:TOGETHER] if target.quiet_at(row.alert.created_at) and not urgent(row)]
        if len(one) > 1:
            if one := [row for row in one if _claim(row)]:
                work.append((target, one, [together(target, one)]))
            taken = {row.pk for row in one}
            chosen = [row for row in chosen if row.pk not in taken]
        for row in chosen:
            if _claim(row):
                rows.append(row)
        if rows:
            work.append((target, rows, [message(target, row.alert) for row in rows]))
    failed = set()
    if not work:
        return failed
    with ThreadPoolExecutor(min(8, len(work))) as pool:
        answers = [pool.submit(_attempt, target.kind, target.config, messages) for target, _rows, messages in work]
    for (target, rows, sent), answer in zip(work, answers):
        results = answer.result()
        if gone := [pk for each in sent for pk in each.get("gone", ())]:
            PushDevice.objects.filter(pk__in=gone).delete()
        if len(sent) < len(rows):  # several in one message: all sent, or none
            results = results * len(rows)
        for row, error in zip(rows, results):
            if error is None:  # never undone: a worker that took over may have sent it meanwhile
                Delivery.objects.filter(pk=row.pk).update(sent_at=timezone.now(), error="")
                continue
            failed.add(target.name)
            Delivery.objects.filter(pk=row.pk).update(error=error)
            if row.tries + 1 >= TRIES:
                logger.error("alert %s to %s given up: %s", row.alert_id, target.name, error)
        # those after a failure were not tried: not a try of theirs
        Delivery.objects.filter(pk__in=[row.pk for row in rows[len(results):]]).update(tries=F("tries") - 1)
    return failed
