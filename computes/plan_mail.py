"""The recovery plan of a cluster by e-mail, each month and when what it tells of has changed: so that there is a fresh one outside these hosts."""
import hashlib
import json
import logging
import time
from datetime import timedelta
from smtplib import SMTPException

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from logs.audit import audit
from molnheim.middleware import same_origin_referer

from . import plan
from .models import Cluster

logger = logging.getLogger(__name__)
EVERY = 1800  # seconds between two looks
SETTLED = 3600  # seconds without another change until one is told of: who changes one thing often changes more
_next = 0


def sign(cluster):
    """What the plan says that seldom changes, as one word: the hosts and how they are reached, who takes over, the start order and the places of the backups."""
    from power.models import StartOrder
    from vmbackups.models import BackupTargetPool

    from .focus import members

    hosts = members(cluster)
    keys = [host.pk for host in hosts]
    told = [[[host.name, host.hostname, host.login, host.bmc_address, host.bmc_login] for host in hosts],
            [[group["name"], group["mode"], [side["hosts"] for side in group["sides"]]] for group in cluster.redundancy],
            sorted(map(list, StartOrder.objects.filter(instance__compute__in=keys).values_list("place", "instance__uuid"))),
            sorted(map(list, BackupTargetPool.objects.filter(compute__in=keys).values_list("target__name", "compute", "pool")))]
    return hashlib.sha256(json.dumps(told).encode()).hexdigest()[:16]


def send(cluster, addresses, why):
    """Raises OSError with what the mail server says."""
    from appsettings import mail

    with translation.override(settings.LANGUAGE_CODE):
        context = plan.told(cluster)
        name, page = plan.as_file(cluster, context)
        text = {"month": _("This is the plan of the month."), "changed": _("Hosts, redundancy groups, the start order or the backup targets have changed."),
                "now": _("You asked for it in the panel.")}[why]
        message = EmailMessage(_("Molnheim: recovery plan of %(cluster)s") % {"cluster": cluster.name}, "\n\n".join([
            text, _("The plan is attached. Keep it where you reach it when the hosts and the panel are down, and delete the one before.")]), None, addresses)
        message.attach(name, page, "text/html")
        try:
            message.send()
        except (OSError, SMTPException) as error:
            raise OSError(mail.reason(error, mail.current())) from error


def _keep(cluster, **values):
    cluster.plan_mail = {**cluster.plan_mail, **values}
    Cluster.objects.filter(pk=cluster.pk).update(plan_mail=cluster.plan_mail)


def due(cluster, now):
    """Why the plan is to go out now, "month" or "changed", or nothing. Remembers since when it is as it is."""
    kept, here = cluster.plan_mail, sign(cluster)
    if kept.get("seen") != here:
        _keep(cluster, seen=here, seen_at=now)
        return ""
    if kept.get("sent") != here:
        return "changed" if now - kept.get("seen_at", 0) >= SETTLED else ""
    return "month" if now - kept.get("sent_at", 0) >= timedelta(days=30).total_seconds() else ""


def run():
    """The worker's periodic task."""
    global _next
    if time.monotonic() < _next:
        return
    _next = time.monotonic() + EVERY
    for cluster in Cluster.objects.all():
        if not cluster.plan_mail.get("to") or not (why := due(cluster, now := time.time())):
            continue
        try:
            send(cluster, cluster.plan_mail["to"], why)
        except OSError as error:
            logger.warning("the recovery plan was not sent: %s", error)
            _keep(cluster, error=str(error)[:300])
        else:
            _keep(cluster, sent=cluster.plan_mail["seen"], sent_at=now, error="")


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    from appsettings.mail import ready

    cluster = get_object_or_404(Cluster, pk=pk)
    if request.method == "POST":
        chosen, back = [part.strip() for part in request.POST.get("to", "")[:1000].split(",") if part.strip()], redirect(plan.address(cluster))
        try:
            for one in chosen:
                validate_email(one)
        except forms.ValidationError as error:
            messages.error(request, " ".join(error.messages))
            return redirect(same_origin_referer(request, request.path))
        now = "now" in request.POST and chosen
        with audit(request, None, f"Cluster {cluster}", f"mail the recovery plan to {', '.join(chosen) or 'nobody'}"[:900]):
            _keep(cluster, to=chosen, error="", panel=request.build_absolute_uri("/"))
        if now:
            try:
                send(cluster, chosen, "now")
            except OSError as error:
                messages.error(request, _("The plan was not sent: %(error)s") % {"error": error})
                return back
            _keep(cluster, seen=(here := sign(cluster)), seen_at=time.time(), sent=here, sent_at=time.time())
            messages.success(request, _("The plan was sent."))
        else:
            messages.success(request, _("Saved."))
        return back
    sent = cluster.plan_mail.get("sent_at")
    return render(request, "computes/plan_mail.html", {"cluster": cluster, "to": ", ".join(cluster.plan_mail.get("to", [])), "error": cluster.plan_mail.get("error"), "mail_ready": ready(),
                                                       "sent": timezone.datetime.fromtimestamp(sent, timezone.get_current_timezone()) if sent else None})
