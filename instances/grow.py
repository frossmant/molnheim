"""Enlarging a file system inside a running Linux guest to the space its disk has got, through the guest agent."""
import base64
import time
from pathlib import Path

from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext_noop
from libvirt import libvirtError

from operations.jobs import Kind, Outcome, register
from operations.models import Operation
from operations.utils import say
from vrtManager import util
from vrtManager.instance import agent_command

from .activity import require_idle
from .jobs import MOVED, _instance, _log, _vm_plan
from .models import Instance

SCRIPT = (Path(__file__).parent / "grow_guest.sh").read_text()
LIMIT = 600  # seconds the guest has
WHY = {
    "unmounted": gettext_noop("Nothing is mounted at %(place)s in the guest any more"),
    "device": gettext_noop("%(place)s is not on a disk of the guest"),
    "kind": gettext_noop("The panel enlarges ext4, XFS and Btrfs file systems. Enlarge this one in the guest."),
    "tools": gettext_noop("The guest has not all the programs this needs: sfdisk, those of its file system, and of LVM where it is used"),
    "several": gettext_noop("The file system is on several disks. Enlarge it in the guest."),
    "layers": gettext_noop("The file system is on an encrypted disk, a RAID, or a thin or cached volume. Enlarge it in the guest."),
    "table": gettext_noop("The guest could not enlarge the partition: %(said)s"),
    "resize": gettext_noop("The guest could not enlarge the file system: %(said)s"),
}
SAME = gettext_noop("%(place)s was not enlarged: there is no free space right after its partition. Another partition may be in the way.")


def _text(answer, key):
    return base64.b64decode(answer.get(key) or "").decode("utf-8", "replace").strip()


def grow(dom, place):
    """Has the guest enlarge the file system mounted at place; True, or False when there was no space to take. Raises libvirtError."""
    try:
        info = agent_command(dom, "guest-info")
    except libvirtError as error:
        raise util.OperationError(gettext_noop("The guest agent does not answer")) from error
    if not any(command.get("name") == "guest-exec" and command.get("enabled") for command in info.get("supported_commands", [])):
        raise util.OperationError(gettext_noop("The guest agent may not run programs. On Red Hat's systems, allow guest-exec in /etc/sysconfig/qemu-ga."))
    pid = agent_command(dom, "guest-exec", {"path": "/bin/sh", "arg": ["-c", SCRIPT, "sh", place], "capture-output": True})["pid"]
    until = time.monotonic() + LIMIT
    while not (answer := agent_command(dom, "guest-exec-status", {"pid": pid})).get("exited"):
        if time.monotonic() > until:
            raise util.OperationError(gettext_noop("The guest did not finish in time. It may still be at it: look at the guest."))
        time.sleep(1)
    word, _sep, why = (_text(answer, "out-data").splitlines() or [""])[-1].partition(" ")
    if word == "grown":
        return True
    if word == "same":
        return False
    said = " ".join(_text(answer, "err-data").split())[-300:] or "?"
    raise util.OperationError(WHY.get(why, gettext_noop("The guest could not run the command: %(said)s")), place=place, said=said)


@register
class GrowFileSystem(Kind):
    name = "instance.grow_filesystem"
    label = gettext_noop("Enlarge a file system in the guest")

    def normalize(self, raw):
        place = str(raw["place"])
        if not place.startswith("/") or len(place) > 1024 or "\0" in place:
            raise util.OperationError(gettext_noop("The panel enlarges file systems of Linux guests only"))
        return {"instance": int(raw["instance"]), "place": place}

    def validate(self, user, params):
        from .views import get_instance

        if user is None or not user.is_active:
            raise PermissionDenied
        vm = get_instance(user, params["instance"], perm_type="change")
        require_idle(vm)
        if vm.status != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))

    def plan(self, user, params):
        return _vm_plan(params)

    def precheck(self, op, ctx):
        from .views import get_instance

        if op.user is None or not op.user.is_active:
            raise PermissionDenied
        if get_instance(op.user, op.params["instance"], perm_type="change").compute_id != op.intent["compute"]:
            raise util.OperationError(MOVED)

    def run(self, op, ctx):
        vm, place = _instance(op.params["instance"]), op.params["place"]
        dom = vm.proxy.instance
        if dom.info()[0] != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))
        ctx.record_intent(growing=True)
        ctx.set_phase(gettext_noop("Enlarging the file system in the guest"))
        grown = grow(dom, place)
        try:  # how full it is is told anew at once
            Instance.objects.filter(pk=vm.pk).update(file_systems={**vm.file_systems, "asked": 0})
            vm.file_systems = {**vm.file_systems, "asked": 0}
            vm.note_file_systems(dom, int(time.time()))
        except libvirtError:
            pass
        return {} if grown else {"warning": say(SAME, place=place)}

    def reconcile(self, op):
        if not op.intent.get("growing"):
            return Outcome(Operation.FAILED, error=say(gettext_noop("The file system was not enlarged")))
        return Outcome(Operation.FAILED, error=say(gettext_noop("The worker stopped while the guest enlarged the file system. Look at its size, and try again if it is the same.")))

    def log_entry(self, op, state):
        return _log(op, state, f"enlarge the file system {op.params['place']} in the guest")
