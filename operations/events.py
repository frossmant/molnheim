"""What the panel can tell of, for the notification targets (operations.notify) to choose from. An event's number is
its SNMP trap's, so it never changes and is never used again."""
from dataclasses import dataclass

from django.utils.translation import gettext_noop as _

CRITICAL, WARNING, INFO = "critical", "warning", "info"
LEVELS = {CRITICAL: _("Critical"), WARNING: _("Warning"), INFO: _("Information")}


@dataclass(frozen=True)
class Event:
    number: int
    name: str
    help: str
    level: str
    usual: bool = False  # chosen for a new target


GROUPS = [
    (_("Virtual machines"), {
        "vm.fault": Event(1, _("VM crashed or stopped by a fault"), _("The guest or QEMU crashed, or a disk error or its watchdog paused the VM."), CRITICAL, True),
        "vm.recovered": Event(2, _("VM restarted after a crash"), _("The panel started a crashed VM again."), WARNING, True),
        "vm.started": Event(3, _("VM started"), _("From the panel, or outside it as the worker notices."), INFO),
        "vm.stopped": Event(4, _("VM stopped"), _("Shut down or forced off from the panel, by the guest, or outside the panel."), INFO),
        "vm.restarted": Event(5, _("VM restarted"), _("From the panel."), INFO),
        "vm.created": Event(6, _("VM created"), _("New, cloned, or restored from a backup."), INFO, True),
        "vm.deleted": Event(7, _("VM deleted"), _("With the user who deleted it."), WARNING, True),
        "vm.migrated": Event(8, _("VM migrated"), _("With the host it left and the one it runs on, also when the cluster balanced itself."), INFO, True),
        "vm.migration_failed": Event(9, _("VM migration failed"), _("The VM stays on its host."), WARNING, True),
        "vm.changed": Event(10, _("VM settings changed"), _("Hardware, options, disks, network, tags and the like."), INFO),
        "vm.usage": Event(11, _("VM short of CPU or memory"), _("What the VM resources rules of the Health page find."), WARNING, True),
        "vm.finding": Event(12, _("VM configuration problem found"), _("What the VM configuration rules of the Health page find."), INFO),
        "vm.patches": Event(13, _("VM misses new security patches"), _("As SUSE Multi-Linux Manager or Uyuni tells, when one is connected."), WARNING, True),
        "vm.expires": Event(15, _("VM reaches its end day"), _("A week and a day before, and on the day it is shut down."), WARNING, True),
        "service.down": Event(48, _("Service does not answer"), _("A web page, a port or a certificate that a service check watches, and when it is back."), CRITICAL, True),
        "service.certificate": Event(49, _("Certificate in a VM ends soon"), _("Told once, the days before that its service check has."), WARNING, True),
        "vm.patched": Event(14, _("Patches installed"), _("From the panel, on a VM or a host."), INFO),
    }),
    (_("Hosts and clusters"), {
        "host.offline": Event(20, _("Host unreachable"), _("The panel cannot connect to the host."), CRITICAL, True),
        "host.usage": Event(21, _("Host short of CPU, memory or storage"), _("Above the limits of the Settings page's Monitoring tab."), WARNING, True),
        "host.hardware": Event(22, _("Host hardware fault"), _("A disk, a fan, a power supply, a temperature or its sensors."), CRITICAL, True),
        "host.slow": Event(54, _("Host is slow to answer"), _("Or slow to look up names, twice in a row. Everything the panel does there takes longer."), WARNING, True),
        "host.patches": Event(24, _("Host misses new security patches"), _("As SUSE Multi-Linux Manager or Uyuni tells, when one is connected."), WARNING, True),
        "vm.no_restart": Event(51, _("VM could not start on another host"), _("It is to, but no other host has its disks and networks. Asked every 15 minutes."), WARNING, True),
        "host.bmc": Event(52, _("BMC does not answer"), _("Or refuses the login. Without it the panel cannot make sure that a lost host is off. Asked every half hour."), WARNING, True),
        "cluster.unready": Event(53, _("Cluster no longer ready to lose a host"), _("What was in order at the last readiness check and is not now. Checked every week."), WARNING, True),
        "host.rescue": Event(50, _("VMs of a lost host started elsewhere, or not"), _("What the panel did when a host was lost, and why it did nothing."), CRITICAL, True),
        "cluster.patched": Event(25, _("Patching a cluster's hosts ended or stopped"), _("A round of Rolling maintenance that goes by itself."), WARNING, True),
        "ups.battery": Event(26, _("UPS runs on battery"), _("And when mains power is back."), CRITICAL, True),
        "ups.shutdown": Event(27, _("Shutting down for a power cut"), _("The battery is running out: the VMs of a host are shut down."), CRITICAL, True),
        "ups.lost": Event(28, _("UPS does not answer"), _("Its NUT server has not been read for ten minutes."), WARNING, True),
        "host.started": Event(29, _("VMs started in order"), _("After their host restarted, or a power cut ended."), INFO, True),
        "host.changed": Event(23, _("Host, storage or network changed"), _("Added, removed, put in maintenance or changed in the panel."), INFO),
    }),
    (_("Backups and snapshots"), {
        "backup.done": Event(30, _("Backup taken"), _("By hand or by a schedule."), INFO),
        "backup.failed": Event(31, _("Backup failed or not taken"), _("Also a failed verification, copy, restore or restore test."), CRITICAL, True),
        "backup.missing": Event(32, _("Backups missing from their target"), _("Files of backups are no longer there."), CRITICAL, True),
        "backup.restored": Event(33, _("Backup restored over a VM"), _("With the user who restored it."), WARNING),
        "snapshot.taken": Event(34, _("Snapshot taken or deleted"), _("By hand or by a schedule."), INFO),
        "snapshot.failed": Event(35, _("Snapshot failed or not taken"), _("Also one that could not be deleted or gone back to."), WARNING, True),
        "snapshot.reverted": Event(36, _("VM went back to a snapshot"), _("With the user who did it."), WARNING),
    }),
    (_("Panel"), {
        "job.failed": Event(40, _("Other job failed"), _("Any job no event above is for."), WARNING, True),
        "job.uncertain": Event(41, _("Job ended uncertain"), _("It holds what it works on until an administrator resolves it."), CRITICAL, True),
        "panel.certificate": Event(42, _("Certificate expires soon"), _("Told once a day."), WARNING, True),
        "panel.changed": Event(43, _("Users, access or settings changed"), _("What administrators change in the panel."), INFO),
        "panel.summary": Event(46, _("Weekly summary"), _("On Monday morning: backups, storage, patches, alarms and what needs attention."), INFO),
        "panel.login": Event(44, _("User signed in"), _("With the address the user came from."), INFO),
        "panel.login_failed": Event(45, _("Sign-in failed or locked out"), _("A wrong password, or an address or user locked out."), WARNING),
    }),
]
EVENTS = {slug: event for _title, events in GROUPS for slug, event in events.items()}
USUAL = [slug for slug, event in EVENTS.items() if event.usual]
PROBLEMS = [slug for slug, event in EVENTS.items() if event.level != INFO]
# what the alert addresses and the webhook of the Settings page got before the targets
FORMER = ["vm.fault", "host.offline", "host.usage", "host.hardware", "backup.failed", "backup.missing", "snapshot.failed", "job.uncertain",
          "panel.certificate"]

# the event of a job's end, by the job's kind
DONE = {
    "instance.create": "vm.created", "instance.import": "vm.created", "instance.clone": "vm.created", "backup.restore": "vm.created", "instance.delete": "vm.deleted", "instance.undelete": "vm.created", "instance.purge": "vm.deleted",
    "instance.migrate": "vm.migrated", "instance.auto_balance": "vm.migrated", "instance.recover_crash": "vm.recovered", "instance.restart_here": "vm.recovered", "instance.restart_elsewhere": "vm.recovered", "instance.restart_frozen": "vm.recovered", "instance.try_elsewhere": "vm.migrated",
    "instance.start": "vm.started", "instance.start_elsewhere": "vm.recovered", "instance.shutdown": "vm.stopped", "instance.force_off": "vm.stopped",
    "instance.reboot": "vm.restarted", "instance.restart": "vm.restarted", "instance.rename": "vm.changed",
    "instance.fix_settings": "vm.changed", "disk.move": "vm.changed", "backup.create": "backup.done", "backup.restore_over": "backup.restored",
    "patches.install": "vm.patched", "snapshot.create": "snapshot.taken", "snapshot.delete": "snapshot.taken", "snapshot.revert": "snapshot.reverted",
}
FAILED = {
    "instance.migrate": "vm.migration_failed", "instance.auto_balance": "vm.migration_failed", "instance.recover_crash": "vm.fault", "instance.restart_here": "vm.fault", "instance.restart_elsewhere": "vm.fault", "instance.restart_frozen": "vm.fault", "instance.try_elsewhere": "vm.migration_failed", "instance.start_elsewhere": "vm.fault",
    **dict.fromkeys(("backup.create", "backup.verify", "backup.test", "backup.copy", "backup.restore", "backup.restore_over"), "backup.failed"),
    **dict.fromkeys(("snapshot.create", "snapshot.delete", "snapshot.revert"), "snapshot.failed"),
}
# requests recorded as jobs, whose failure the user was shown: only what they change is told
REQUESTS = ("panel.change", "panel.inventory", "panel.maintenance", "panel.backup")


def of_change(resource, action):
    """The event of a change a request made (panel.change); None for one that only looks or acknowledges."""
    if action.startswith(("download", "acknowledge", "tuning ", "export")):
        return None
    if resource.startswith("instance:"):
        power = {"power on": "vm.started", "power off": "vm.stopped", "force off": "vm.stopped", "power cycle": "vm.restarted"}
        return next((event for words, event in power.items() if action.startswith(words)), "vm.changed")
    return "host.changed" if resource.startswith("compute:") else "panel.changed"
