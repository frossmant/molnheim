"""Failovers that were tried for real (instances.jobs.TryElsewhere): what came of them is kept with the host the VM was forced off on."""
import time
from datetime import datetime

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_noop

from operations.utils import say

KEPT = 10
OLD = 180 * 86400  # seconds: much has changed since


def keep(host, good, vm, target, seconds, why):
    with transaction.atomic():
        row = type(host).objects.select_for_update().get(pk=host.pk)
        row.drills = [{"at": time.time(), "good": good, "vm": vm, "target": target, "seconds": seconds, "why": why}, *row.drills][:KEPT]
        row.save(update_fields=["drills"])


def shown(host):
    """The tries with when, newest first."""
    return [{**row, "when": datetime.fromtimestamp(row["at"], timezone.get_current_timezone())} for row in host.drills]


def stands(host):
    """("good", "look" or "bad", a message) of the last one."""
    if not host.drills:
        return "look", say(gettext_noop("Never tried for real: force one VM off and see it start on another host"))
    last = host.drills[0]
    told = {"day": datetime.fromtimestamp(last["at"], timezone.get_current_timezone()).strftime("%Y-%m-%d"), "vm": last["vm"], "target": last["target"]}
    if not last["good"]:
        return "bad", say(gettext_noop("The last try failed: %(vm)s did not start on %(target)s on %(day)s"), **told)
    if time.time() - last["at"] > OLD:
        return "look", say(gettext_noop("Last tried on %(day)s, more than half a year ago"), day=told["day"])
    return "good", say(gettext_noop("Tried on %(day)s: %(vm)s ran on %(target)s after %(seconds)s seconds"), seconds=last["seconds"], **told)
