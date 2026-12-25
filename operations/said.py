"""What a finished job is told as, in the corner and in Recent activity: in plain words, in the reader's language."""
from django.utils.text import capfirst
from django.utils.translation import gettext as _now
from django.utils.translation import gettext_lazy as _

from logs.words import told

from .jobs import action_of
from .models import Operation

# how a change made in Molnheim is told in the corner once it is done; the log keeps the action's own words
DONE = {
    "add": _("Added"), "create": _("Created"), "change": _("Saved"), "delete": _("Deleted"), "start": _("Started"), "stop": _("Stopped"),
    "change XML": _("Saved"), "autostart on": _("Autostart turned on"), "autostart off": _("Autostart turned off"),
    "maintenance on": _("Put in maintenance"), "maintenance off": _("Taken out of maintenance"), "turn on": _("Turned on"), "turn off": _("Turned off"),
    "block": _("Blocked"), "unblock": _("Unblocked"), "acknowledge": _("Acknowledged"), "resolve": _("Resolved"),
    "set password": _("Password changed"), "change password": _("Password changed"),
    "hide the setup checklist": _("The setup checklist is hidden"), "show the setup checklist": _("The setup checklist is shown"),
}


def in_words(op):
    action = _now(action_of(op))
    if op.kind == "panel.change" and op.state == Operation.SUCCEEDED:
        return DONE.get(op.result.get("action", ""), capfirst(action))
    if op.kind == "panel.change" and op.resource.startswith("instance:"):
        return told(op.result.get("action") or op.params.get("action") or action)[0]
    return capfirst(action)
