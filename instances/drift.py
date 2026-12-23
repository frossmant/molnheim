"""The differences between a running VM and its saved definition (vrtManager.instance.drift), in words."""
import hashlib

from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from vrtManager.instance.keep import key_of

LABELS = {
    "memory": gettext_noop("Memory"), "vcpus": gettext_noop("vCPUs (current / maximum)"), "cpu": gettext_noop("CPU model"),
    "topology": gettext_noop("CPU topology"), "machine": gettext_noop("Machine type"), "firmware": gettext_noop("Firmware"),
    "boot": gettext_noop("Boot order"), "hyperv": gettext_noop("Hyper-V features"), "clock": gettext_noop("Clock"),
    "video": gettext_noop("Display adapter"), "disk": gettext_noop("Disk"), "nic": gettext_noop("Network card"),
    "hostdev": gettext_noop("Host device"), "graphics": gettext_noop("Console"), "channel": gettext_noop("Channel"),
    "device": gettext_noop("Device"), "event": gettext_noop("Action"),
}


def live_drift(running, saved):
    """Reuse a clean comparison only for this exact pair. Never cache XML or secrets."""
    from django.core.cache import cache
    from vrtManager.instance.drift import drift

    key = "vm-clean-v1:" + hashlib.sha256(running.encode()).hexdigest() + ":" + hashlib.sha256(saved.encode()).hexdigest()
    if cache.get(key):
        return []
    rows = drift(running, saved)
    if not rows:
        cache.set(key, True, 600)
    return rows


def seen(rows):
    """What a page showed: the running VM's settings are saved only while it is the same."""
    return hashlib.sha256(repr(rows).encode()).hexdigest()


def told(rows):
    """[{key, label, now, next}] of drift()'s rows."""
    def value(text):
        return _("Yes") if text == "+" else text or _("None")

    return [{"key": key_of((kind, name)), "label": " ".join(filter(None, (_(LABELS[kind]), name))), "now": value(now), "next": value(later)}
            for kind, name, now, later in rows]
