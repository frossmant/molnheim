import datetime
import os

from django.db import models
from django.utils.translation import gettext_lazy as _

from molnheim.sealed import SealedField


class AppSettings(models.Model):
    def choices_as_list(self):
        return self.choices.split(",")

    name = models.CharField(_("name"), max_length=25, null=False)
    key = models.CharField(_("key"), db_index=True, max_length=50, unique=True)
    value = models.CharField(_("value"), max_length=255)
    choices = models.CharField(_("choices"), max_length=70)
    description = models.CharField(_("description"), max_length=100, null=True)


class PanelBackup(models.Model):
    """One schedule per installation, consumed under the backup command's file lock."""

    id = models.PositiveSmallIntegerField(primary_key=True)
    enabled = models.BooleanField(default=True)
    daily = models.TimeField(default=datetime.time(3, 15))
    requested = models.BooleanField(default=False)
    job_id = models.UUIDField(null=True, editable=False)
    last_day = models.DateField(null=True)
    status = models.CharField(default="", max_length=12)
    started = models.DateTimeField(null=True)
    tested = models.JSONField(default=dict)  # {name, at, wrong: [message], notes: [message], hosts, vms, users}: the last trial (appsettings.archive_test)

    copy = models.JSONField(default=dict)  # {target: its key, name, at: the newest copied, tried, error: message}: the second place (appsettings.panel_copy)
    copy_password = SealedField(max_length=200, blank=True, default="")

    @staticmethod
    def scheduling_allowed():
        return os.environ.get("MOLNHEIM_BACKUPS_ENABLED", "true") in ("true", "1")


class MailRelay(models.Model):
    """The SMTP relay an administrator saved (appsettings.mail); one row, pk 1. None: that of the server's configuration."""
    SECURITY = [("none", _("None: mail and password go unencrypted")), ("starttls", _("STARTTLS: encrypted after the greeting")), ("tls", _("TLS: encrypted from the start"))]

    host = models.CharField(max_length=253)
    port = models.PositiveIntegerField(default=587)
    security = models.CharField(max_length=8, choices=SECURITY, default="starttls")
    verify = models.BooleanField(default=True)
    user = models.CharField(max_length=254, blank=True, default="")
    password = SealedField(max_length=1000, blank=True, default="")
    sender = models.CharField(max_length=320, blank=True, default="")
