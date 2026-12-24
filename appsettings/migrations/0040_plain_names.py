from django.db import migrations
from django.utils.translation import gettext_noop as _

# key: (the name now, the one before); its heading on the Settings page tells what it is of
NAMES = {
    "CLONE_INSTANCE_AUTO_NAME": (_("Automatic clone names"), "VM Clone Auto Name"),
    "CLONE_INSTANCE_DEFAULT_PREFIX": (_("Prefix of clone names"), "VM Clone Name Prefix"),
    "CONSOLE_CLIP_VIEWPORT": (_("Clip to the window"), "Console Clip Viewport"),
    "CONSOLE_RESIZE_SESSION": (_("Fit the guest's screen"), "Console Resize Session"),
    "CONSOLE_SCALE": (_("Scale to the window"), "Console Scale"),
    "CONSOLE_VIEW_ONLY": (_("View only"), "Console View-Only"),
    "INSTANCE_ARCH_DEFAULT_TYPE": (_("Architecture"), "VM Architecture Type"),
    "INSTANCE_CDROM_ADD": (_("CD-ROM drive"), "VM CD-ROM Device"),
    "INSTANCE_CPU_DEFAULT_MODE": (_("CPU mode"), "VM CPU Mode"),
    "INSTANCE_FIRMWARE_DEFAULT_TYPE": (_("Firmware"), "VM Firmware Type"),
    "INSTANCE_INPUT_DEFAULT_DEVICE": (_("Input device"), "VM Input Device"),
    "INSTANCE_MACHINE_DEFAULT_TYPE": (_("Machine type"), "VM Machine Type"),
    "INSTANCE_NIC_DEFAULT_TYPE": (_("Network card"), "VM NIC Type"),
    "INSTANCE_VIDEO_DEFAULT_TYPE": (_("Video device"), "VM Video Type"),
    "INSTANCE_VOLUME_DEFAULT_BUS": (_("Disk bus"), "Disk Bus"),
    "INSTANCE_VOLUME_DEFAULT_CACHE": (_("Disk cache"), "Disk Cache"),
    "INSTANCE_VOLUME_DEFAULT_DETECT_ZEROES": (_("Blocks of zeros"), "Disk Detect Zeroes"),
    "INSTANCE_VOLUME_DEFAULT_DISCARD": (_("Discard (TRIM)"), "Disk Discard"),
    "INSTANCE_VOLUME_DEFAULT_FORMAT": (_("Disk format"), "Disk Format"),
    "INSTANCE_VOLUME_DEFAULT_IO": (_("Disk I/O mode"), "Disk IO Type"),
    "INSTANCE_VOLUME_DEFAULT_OWNER_GID": (_("Group of disk files (GID)"), "Disk Owner GID"),
    "INSTANCE_VOLUME_DEFAULT_OWNER_UID": (_("Owner of disk files (UID)"), "Disk Owner UID"),
    "INSTANCE_VOLUME_DEFAULT_SCSI_CONTROLLER": (_("SCSI controller"), "Disk SCSI Controller"),
    "JOB_RETENTION_DAYS": (_("Keep finished jobs (days)"), "Job Retention Days"),
    "LOG_RETENTION_DAYS": (_("Keep logs (days)"), "Log Retention Days"),
    "LOGIN_FAILURE_LIMIT": (_("Failed sign-ins allowed"), "Login Failure Limit"),
    "LOGIN_LOCKOUT_MINUTES": (_("Locked for (minutes)"), "Login Lockout Minutes"),
    "QUOTA_DEBUG": (_("Show quota numbers"), "Quota Debug"),
    "SHOW_ACCESS_ROOT_PASSWORD": (_("Root password on Access"), "Show Access Root Pass"),
    "SHOW_ACCESS_SSH_KEYS": (_("SSH keys on Access"), "Show Access SSH Keys"),
    "SNAPSHOT_FREE_SPACE_MIN_GIB": (_("Free space, at least GiB"), "Snapshot Free Min GiB"),
    "SNAPSHOT_FREE_SPACE_PERCENT": (_("Free space (%)"), "Snapshot Free Percent"),
    "WORKER_CONCURRENCY": (_("Jobs at the same time"), "Worker Concurrency"),
}


def rename(which):
    def change(apps, schema_editor):
        settings = apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias)
        for key, names in NAMES.items():
            settings.filter(key=key).update(name=names[which])
    return change


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0039_plainer_names")]

    operations = [migrations.RunPython(rename(0), rename(1))]
