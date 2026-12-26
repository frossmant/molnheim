"""What was done to a VM, in the reader's words: the log keeps each action as it was written, which is for searching (audit_vm, instances.jobs._log)."""
import re

from django.utils.text import capfirst
from django.utils.translation import gettext
from django.utils.translation import gettext_noop as _

POWER, SETTINGS, BACKUP, OTHER = "power", "settings", "backup", "other"
RULES = [(re.compile(pattern + r"(?=$|: | \()"), text, kind) for kind, rules in {
    POWER: [
        (r"power on without the saved state", _("Power on without the saved state")), (r"power on", _("Power on")), (r"power off", _("Shut down")),
        (r"power cycle", _("Power cycle")), (r"force off", _("Force off")), (r"suspend", _("Suspend")), (r"resume", _("Resume")),
        (r"reboot requested", _("Restart the guest")), (r"restart with the saved settings", _("Restart with the saved settings")),
        (r"schedule restart (?P<time>.+?)", _("Plan a restart for %(time)s")), (r"schedule \w+", _("Plan a power change")),
        (r"cancel (?:scheduled restart|power schedule)", _("Cancel the planned power change")),
        (r"enable autostart", _("Turn on autostart")), (r"disable autostart", _("Turn off autostart")),
    ],
    BACKUP: [
        (r"back(?:ed)? up to (?P<name>.+?) \(frozen\)", _("Back up to %(name)s, file systems frozen")),
        (r"back(?:ed)? up to (?P<name>.+?) \(\)", _("Back up to %(name)s")), (r"back(?:ed)? up to (?P<name>.+?)", _("Back up to %(name)s")),
        (r"take (?:external )?snapshot (?P<name>.+?)", _("Take the snapshot %(name)s")),
        (r"revert to (?:external )?snapshot (?P<name>.+?)", _("Go back to the snapshot %(name)s")),
        (r"delete (?:external )?snapshot (?P<name>.+?)", _("Delete the snapshot %(name)s")),
        (r"restored over from its backup taken (?P<time>.+?)", _("Restore over it the backup of %(time)s")),
        (r"restored from the backup of (?P<name>.+?) taken (?P<time>.+?)", _("Restore from the backup of %(name)s, %(time)s")),
        (r"restore test of the backup of (?P<name>.+?) taken (?P<time>.+?)", _("Test the backup of %(name)s, %(time)s")),
        (r"disk (?P<dev>\S+) of the backup taken (?P<time>.+?) restored as (?P<name>.+?) in (?P<pool>.+?)", _("Restore the disk %(dev)s of the backup of %(time)s as %(name)s in %(pool)s")),
        (r"acknowledge old snapshots", _("Acknowledge its old snapshots")),
    ],
    SETTINGS: [
        (r"set vCPUs to (?P<number>\d+)(?: \(maximum \d+\))?", _("Set %(number)s vCPUs")), (r"set memory to (?P<number>\d+) MiB(?: \(maximum \d+ MiB\))?", _("Set %(number)s MiB memory")),
        (r"change CPU type", _("Change the CPU type")), (r"(?:enable|disable) vCPU \S+", _("Change which vCPUs are in use")), (r"(?:enable|disable) vCPU hot-plug", _("Change vCPU hot-plug")),
        (r"change boot order", _("Change the boot order")), (r"enable boot menu", _("Turn on the boot menu")), (r"disable boot menu", _("Turn off the boot menu")),
        (r"change XML", _("Change the XML")), (r"edit options", _("Change its options")), (r"rename to (?P<name>.+?)", _("Rename to %(name)s")),
        (r"add guest agent channel", _("Add the guest agent")), (r"remove guest agent channel", _("Remove the guest agent")),
        (r"add RNG device", _("Add the random number device")), (r"remove RNG device", _("Remove the random number device")),
        (r"add TPM", _("Add the TPM")), (r"remove TPM", _("Remove the TPM")), (r"set crash action \S+", _("Change what happens after a crash")),
        (r"set video model (?P<name>\S+)", _("Set the display adapter %(name)s")), (r"(?:set|remove) console .+?", _("Change the console settings")),
        (r"resize disk (?P<dev>\S+) to (?P<number>\d+) GiB", _("Enlarge the disk %(dev)s to %(number)s GiB")),
        (r"attach new disk (?P<name>.+?)", _("Add the new disk %(name)s")), (r"attach disk (?P<name>.+?) as (?P<dev>\S+)", _("Attach the disk %(name)s as %(dev)s")),
        (r"edit disk (?P<dev>\S+)", _("Change the disk %(dev)s")), (r"detach disk (?P<dev>\S+)", _("Detach the disk %(dev)s")),
        (r"delete volume (?P<name>.+?)", _("Delete the volume %(name)s")), (r"move disk (?P<dev>\S+) to pool (?P<pool>.+?)", _("Move the disk %(dev)s to %(pool)s")),
        (r"disk (?P<dev>\S+) I/O limit .+?", _("Change the I/O limit of the disk %(dev)s")), (r"free unused space", _("Free unused space")),
        (r"add CD-ROM (?P<dev>\S+) with (?P<name>.+?)", _("Add the CD-ROM drive %(dev)s with %(name)s")), (r"add CD-ROM (?P<dev>\S+)", _("Add the CD-ROM drive %(dev)s")),
        (r"remove CD-ROM (?P<dev>\S+)", _("Remove the CD-ROM drive %(dev)s")), (r"eject media from (?P<dev>\S+)", _("Eject the CD-ROM in %(dev)s")),
        (r"insert media (?P<name>.+?) into (?P<dev>\S+)", _("Insert %(name)s into %(dev)s")),
        (r"add interface on (?P<name>.+?)", _("Add a network card on %(name)s")), (r"change interface (?P<mac>[0-9a-fA-F:]{17})", _("Change the network card %(mac)s")),
        (r"remove interface (?P<mac>[0-9a-fA-F:]{17})", _("Remove the network card %(mac)s")),
        (r"set link \S+ on interface (?P<mac>[0-9a-fA-F:]{17})", _("Change the link of the network card %(mac)s")),
        (r"(?:set|remove) \S+ QoS (?:on|from) interface (?P<mac>[0-9a-fA-F:]{17})", _("Change the bandwidth of the network card %(mac)s")),
        (r"add (?:USB|PCI) device (?P<name>.+?)(?: \(.*\))?", _("Add the host device %(name)s")), (r"remove (?:USB|PCI) device (?P<name>.+?)", _("Remove the host device %(name)s")),
        (r"roll back settings to (?P<time>.+? UTC)", _("Go back to the settings of %(time)s")), (r"save the running settings", _("Keep the running settings")),
        (r"save configuration baseline", _("Save the settings to compare with")),
        (r"save (?:notes|VM notes, cloud-init and snapshot policy|cloud-init user-data|snapshots to keep)", _("Save its notes, cloud-init or snapshots to keep")),
        (r"mark as template", _("Make it a template")), (r"unmark as template", _("Make it a VM again")), (r"(?:remote restart|redundancy): on(?:, .+)?", _("Add it to the redundancy group")), (r"(?:remote restart|redundancy): as (?:the cluster policy|its redundancy group)(?:, .+)?", _("Redundant as its redundancy group says")), (r"remote restart: stay on its host", _("Let it stay on its host")), (r"redundancy: off(?:, .+)?", _("Leave it out of the redundancy group")), (r"not moved by the panel", _("The panel does not move it")), (r"may be moved by the panel", _("The panel may move it")), (r"enable remote restart", _("Turn remote restart on")), (r"disable remote restart", _("Turn remote restart off")), (r"protect", _("Protect it from deletion")), (r"unprotect", _("Take away its protection")),
        (r"reset root password", _("Set the root password")), (r"install SSH key (?P<name>.+?)", _("Install the SSH key %(name)s")),
        (r"tuning \w+ .+", _("Acknowledge a finding, or take that back")),
    ],
    OTHER: [
        (r"group .+ → —", _("Take it out of its group")), (r"clear group", _("Take it out of its group")),
        (r"group (?:.+ → )?(?P<name>.+?)", _("Move it to the group %(name)s")), (r"tags none", _("Remove its tags")), (r"tags (?P<name>.+?)", _("Set the tags %(name)s")),
        (r"tag (?P<name>\S+)", _("Add the tag %(name)s")), (r"untag (?P<name>\S+)", _("Remove the tag %(name)s")),
        (r"add owner (?P<name>.+?)", _("Give it to %(name)s")), (r"remove owner (?P<name>.+?)", _("Take it from %(name)s")), (r"change owner", _("Change the rights of an owner")),
        (r"create in (?P<name>.+?)", _("Create it in %(name)s")), (r"create", _("Create it")), (r"clone from (?P<name>.+?)", _("Clone it from %(name)s")), (r"start the clone", _("Start the clone")),
        (r"delete", _("Delete it")), (r"define from XML", _("Create it from XML")), (r"download console file", _("Open the console in a viewer")),
        (r"migrate \(.*?\) to (?P<name>.+?)", _("Migrate to %(name)s")), (r"migrate to (?P<name>.+?)", _("Migrate to %(name)s")),
        (r"start on (?P<name>.+?) after its host was lost", _("Start on %(name)s after its host was lost")),
    ],
}.items() for pattern, text in rules]
# what "fix settings" names, by the key before a colon (instances.fixes)
FIXES = {
    "agent": _("guest agent"), "vcpu": _("%(value)s vCPUs"), "memory": _("%(value)s MiB memory"), "cpu": _("CPU type"), "q35": _("machine type"), "features": _("CPU features"),
    "hyperv": _("Hyper-V features"), "video": _("display adapter"), "crash": _("what happens after a crash"), "rng": _("random number device"), "balloon": _("memory balloon"),
    "port": _("network card"), "nic": _("network card %(value)s"), "queues": _("network card %(value)s"), "drop": _("CD-ROM drive %(value)s"), "eject": _("CD-ROM drive %(value)s"),
    "xml": _("an own rule"),
}
END = re.compile(r" \((?:failed|uncertain|cancelled|cancelling|queued|running)\)$")


def _fix(key):
    name, _sep, value = key.partition(":") if ":" in key else key.partition(" ")
    if text := FIXES.get(name):
        return gettext(text) % {"value": value}
    return gettext("disk %(value)s") % {"value": value} if value else key  # its cache, bus, discard mode or file


def told(message, subject=""):
    """(the action in words, its kind) of a log row, "VM name: action: why it failed", or of an action alone."""
    if subject and message.startswith(f"{subject}: "):
        message = message[len(subject) + 2:]
    if message.startswith("fix settings: "):
        keys, _sep, why = END.sub("", message.removeprefix("fix settings: ")).partition(": ")
        names = ", ".join(dict.fromkeys(_fix(key.strip()) for key in keys.split(", ")))
        return gettext("Fix its settings: %(names)s") % {"names": names} + (f": {why}" if why else ""), SETTINGS
    for rule, text, kind in RULES:
        if found := rule.match(message):
            return gettext(text) % found.groupdict() + END.sub("", message[found.end():]), kind
    return capfirst(message), OTHER
