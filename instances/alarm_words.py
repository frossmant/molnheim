"""What the monitor found on a host, in the reader's words. It is kept in English (HostAlarm.detail, MonitorEvent.detail), which is what an alarm is known by in the log."""
import re

from django.utils.translation import gettext
from django.utils.translation import gettext_noop as _

from operations.utils import say

RULES = [(re.compile(pattern, re.S), text) for pattern, text in (
    (r"Host unreachable", _("Host unreachable")),
    (r"Connected", _("Connected")),
    (r"(?P<metric>CPU|MEMORY|STORAGE) at (?P<value>[\d.]+)% \(threshold (?P<limit>\d+)%\)", _("%(metric)s at %(value)s%% (limit %(limit)s%%)")),
    (r"Hardware alert: (?P<name>.+) (?P<value>-?[\d.]+ \S+) · (?P<state>.+)", _("%(name)s: %(value)s (%(state)s)")),
    (r"Slow to answer: (?P<value>[\d.]+) s for a small question", _("Slow to answer: %(value)s s for a small question")),
    (r"Slow name lookup: (?P<value>[\d.]+) s to find its own name", _("Slow name lookup: %(value)s s to find its own name")),
    (r"Disk (?P<name>/dev/.+) reports that it is failing", _("The disk %(name)s reports that it is failing")),
    (r"Disk (?P<name>/dev/.+) has used (?P<value>\d+)% of its life", _("The disk %(name)s has used %(value)s%% of its life")),
    (r"Disk (?P<name>/dev/.+) has (?P<value>\d+)% spare space left", _("The disk %(name)s has %(value)s%% spare space left")),
    (r"Disk (?P<name>/dev/.+) could not read all of its data \((?P<value>\d+) errors\)", _("The disk %(name)s could not read all of its data (%(value)s errors)")),
    (r"Array (?P<name>\S+) works without (?P<value>\d+) of its (?P<all>\d+) disks", _("The disk array %(name)s works without %(value)s of its %(all)s disks")),
    (r"Array (?P<name>\S+) is (?P<state>\S+)", _("The disk array %(name)s is %(state)s")),
    (r"Network port (?P<name>\S+) has lost its link", _("The network port %(name)s has lost its link")),
    (r"Network port (?P<name>\S+) had (?P<value>\d+) new errors", _("The network port %(name)s had %(value)s new errors")),
    (r"Network port (?P<name>\S+) lost its link and got it back", _("The network port %(name)s lost its link and got it back")),
    (r"Its clock is (?P<value>[\d.]+) seconds ahead of the panel's", _("Its clock is %(value)s seconds ahead of the panel's")),
    (r"Its clock is (?P<value>[\d.]+) seconds behind the panel's", _("Its clock is %(value)s seconds behind the panel's")),
    (r"Its clock is not kept in time \(NTP\)", _("Its clock is not kept in time (NTP)")),
    (r"SSH probe unavailable or timed out", _("The hardware could not be read over SSH in time")),
    (r"SSH probe failed\. Check host trust and login\.", _("The hardware could not be read over SSH. Check the host's key and the login.")),
    (r"Hardware sampling deadline exceeded", _("The hardware could not be read in time")),
    (r"No numeric readings\. Check tools, timeout and sensor permissions\.", _("No sensor gave a reading. Check the tools and the rights of the login.")),
    (r"SEL overflow", _("The hardware's event log is full")), (r"SEL nearly full", _("The hardware's event log is nearly full")),
    (r"Power overload", _("The power supply is overloaded")), (r"Power fault", _("Power fault")), (r"Cooling fault", _("Cooling fault")),
    (r"Chassis intrusion", _("The chassis was opened")), (r"BMC reports device unavailable", _("The BMC says that it is unavailable")),
    (r"Board checksum failure", _("The checksum of the mainboard's data is wrong")),
    (r"(?P<name>.+) runs on this host and on (?P<host>\S+): force it off here at once", _("%(name)s runs on this host and on %(host)s: force it off here at once")),
    (r"(?P<name>\S+) expires (?P<date>\d{4}-\d\d-\d\d)", _("%(name)s expires on %(date)s")), (r"(?P<name>\S+) expired (?P<date>\d{4}-\d\d-\d\d)", _("%(name)s expired on %(date)s")),
    (r"(?P<name>\S+) cannot be read", _("%(name)s cannot be read")),
)]
OVER = "Recovered from "


def _parts(detail):
    """Several that ended at once are one entry."""
    return re.split(rf" · (?={OVER}|Connected$)", detail)


def _known(part):
    return next(((text, found.groupdict()) for rule, text in RULES if (found := rule.fullmatch(part))), None)


def _told(part):
    if part.startswith(OVER):
        return gettext("Over: %(subject)s") % {"subject": _told(part[len(OVER):])}
    known = _known(part)
    return gettext(known[0]) % known[1] if known else part


def told(detail):
    return " · ".join(map(_told, _parts(detail)))


def messages(detail):
    """The same for a notification, which is put in words in its target's language. That it is over, the notification says itself."""
    found = []
    for part in _parts(detail):
        known = _known(part.removeprefix(OVER))
        found += say(known[0], **known[1]) if known else say("%(message)s", message=part.removeprefix(OVER))
    return found
