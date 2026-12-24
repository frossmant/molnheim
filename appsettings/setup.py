"""What a new installation still lacks, on an administrator's dashboard until all of it is done or the list is hidden."""
from django.contrib import messages
from django.middleware.csrf import get_token
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from django_otp import user_has_device

from accounts.models import Passkey
from admin.decorators import superuser_only
from computes.models import Compute
from logs.audit import audit
from operations.models import NotifyTarget, last_seen, worker_gone
from vrtManager.connection import CONN_SSH

from .models import AppSettings, PanelBackup

KEY = "SETUP_CHECKLIST"
ADMINISTRATION, BACKUPS, PROFILE = "administration", "backups", "profile"


def steps(user):
    """[{title, text, done, url, panel}]; panel: the page opens beside the dashboard (vm_panel.js), with the menu of Administration or the tabs of the backups if it is one of theirs."""
    from vmbackups.models import BackupPolicy, BackupTarget

    ssh = Compute.objects.filter(type=CONN_SSH)
    rows = [
        (_("Connect a KVM host"), _("Its VMs are listed at once, as they are."), Compute.objects.exists(), reverse("add_host"), True),
        (_("The job worker runs"), _("Backups, migrations and monitoring need it. It is a part of the container."), not worker_gone(last_seen()),
         reverse("admin:health"), ADMINISTRATION),
        (_("Protect your sign-in"), _("A code from your phone, or a passkey: an administrator can reach every VM."),
         user_has_device(user) or Passkey.objects.filter(user=user).exists(), reverse("accounts:profile"), PROFILE),
        (_("Choose where backups go"), _("A storage pool of the hosts, best on another machine."), BackupTarget.objects.exists(), reverse("vmbackups:target_new"), BACKUPS),
        (_("Back up on a schedule"), _("Every night, for all VMs, a cluster or the ones you choose."), BackupPolicy.objects.filter(enabled=True).exists(),
         reverse("vmbackups:policy_new"), BACKUPS),
        (_("Get told when something fails"), _("By e-mail, Rocket.Chat, syslog and more."), NotifyTarget.objects.filter(enabled=True).exists(), reverse("notify:targets"), ADMINISTRATION),
        (_("Back up Molnheim itself"), _("Its database and keys, every day."), PanelBackup.objects.filter(enabled=True).exists(), reverse("vmbackups:panel"), ADMINISTRATION),
    ]
    if ssh.exists():
        rows.append((_("Watch the hosts' hardware"), _("Disks, fans, temperatures and power supplies, over SSH."), ssh.filter(watch_hardware=True).exists(),
                     reverse("appsettings") + "?section=monitoring#hardware", ADMINISTRATION))
    return [dict(zip(("title", "text", "done", "url", "panel"), row)) for row in rows]


def checklist(user, hidden=False):
    """None when it is hidden (unless that is what is asked) or nothing is left."""
    if not hidden and AppSettings.objects.filter(key=KEY, value="False").exists():
        return None
    rows = steps(user)
    done = sum(row["done"] for row in rows)
    return None if done == len(rows) else {"steps": rows, "done": done, "all": len(rows), "percent": round(100 * done / len(rows))}


@superuser_only
@require_POST
def hide(request):
    """For everyone; the Settings page's switch shows it again, or at once the message's Undo (show)."""
    show = "show" in request.POST
    with audit(request, None, "Settings", "show the setup checklist" if show else "hide the setup checklist"):
        AppSettings.objects.filter(key=KEY).update(value=str(show))
    if not show:
        messages.info(request, format_html(
            '{} <form method="post" action="{}" class="d-inline"><input type="hidden" name="csrfmiddlewaretoken" value="{}">'
            '<button class="btn btn-sm btn-link py-0" name="show">{}</button></form>',
            _("The setup checklist is hidden. Settings, General shows it again."), reverse("hide_setup"), get_token(request), _("Undo")))
    return redirect("index")
