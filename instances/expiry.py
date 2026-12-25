"""VMs that are needed only until a day: their owners are told a week and a day before; from that day on the VM is shut down."""
import logging
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.mail import EmailMessage
from django.db.models import Q
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
from libvirt import libvirtError

from accounts.models import UserInstance
from admin.decorators import superuser_only
from logs.audit import audit_vm
from operations import alerts, claims, jobs
from operations.utils import safe_text, say

from .models import Instance

logger = logging.getLogger(__name__)
TELL = (7, 1, 0)  # days before


def expired(today=None):
    return Instance.objects.filter(is_template=False, expires__lte=today or timezone.localdate()).order_by("name")


def _mail(vm, left):
    """Tells the VM's owners by e-mail, where the panel can send it."""
    if not settings.EMAIL_HOST_USER and settings.EMAIL_HOST == "smtp.gmail.com":  # the default: nobody set it up
        return
    owners = get_user_model().objects.filter(is_active=True, pk__in=UserInstance.objects.filter(instance=vm).values("user")).exclude(email="")
    for user in owners:
        with translation.override(settings.LANGUAGE_CODE):
            subject = _("%(vm)s is shut down today: its time is up") if left <= 0 else _("%(vm)s will be shut down on %(date)s")
            text = _("The virtual machine %(vm)s was set up until %(date)s. After that it is shut down. Nothing is deleted. Ask your administrator if you need it for longer.")
            values = {"vm": vm.name, "date": vm.expires.isoformat()}
            try:
                EmailMessage(f"Molnheim: {subject % values}", text % values, None, [user.email]).send()
            except Exception as error:  # the next owner is told all the same
                logger.warning("telling an owner of %s: %s", vm.name, safe_text(error))


def tell(vm, left):
    text = say(gettext_noop("Its time is up: the VM is shut down. Nothing is deleted.")) if left <= 0 else say(
        gettext_noop("The VM is shut down on %(date)s. Nothing is deleted. Set another day in its settings if it is needed for longer."), date=vm.expires.isoformat())
    subject = say(gettext_noop("%(vm)s: its time is up"), vm=vm.name) if left <= 0 else say(gettext_noop("%(vm)s: its time is up on %(date)s"), vm=vm.name, date=vm.expires.isoformat())
    alerts.alert(subject, text, event="vm.expires", vm=vm, path=f"/instances/{vm.pk}/")
    _mail(vm, left)


def run():
    """The worker's periodic task."""
    today = timezone.localdate()
    rows = Instance.objects.filter(is_template=False).exclude(expires=None).filter(
        Q(expires__lte=today) | Q(expiry_told=None) | Q(expiry_told__gt=0)).select_related("compute", "expires_by")
    for vm in rows:
        left = (vm.expires - today).days
        due = next((days for days in reversed(TELL) if left <= days), None)
        if due is not None and (vm.expiry_told is None or vm.expiry_told > due):
            if Instance.objects.filter(pk=vm.pk, expiry_told=vm.expiry_told, expires=vm.expires).update(expiry_told=due):
                tell(vm, left)
        if left <= 0 and not vm.compute.read_only:
            _shut_down(vm, today)


def _shut_down(vm, today):
    user = vm.expires_by if vm.expires_by and vm.expires_by.is_active and vm.expires_by.is_superuser else \
        get_user_model().objects.filter(is_active=True, is_superuser=True).order_by("pk").first()
    if user is None or vm.running_id == "" or jobs.Operation.objects.filter(submission_key=f"expired-{vm.pk}-{today:%Y%m%d}").exists():
        return  # off already, or asked today
    try:
        if vm.compute.status and vm.proxy.instance.info()[0] == 1:
            jobs.submit("instance.shutdown", user, {"instance": vm.pk}, f"expired-{vm.pk}-{today:%Y%m%d}")
    except (libvirtError, claims.Busy, jobs.SubmissionConflict, PermissionDenied) as error:
        logger.info("%s is not shut down yet: %s", vm.name, safe_text(error))


@require_POST
@superuser_only
def set_expiry(request, pk):
    """Sets the day, or takes it away; days=N: that many from today, as the Health page's button asks."""
    from .views import get_instance

    vm, text, more = get_instance(request.user, pk), request.POST.get("expires", "").strip(), request.POST.get("days", "")
    back = redirect("attention") if more else redirect(reverse("instances:instance", args=[pk]) + "#options")
    day = None
    if more:
        if more not in ("30", "90"):
            raise PermissionDenied
        day = timezone.localdate() + timedelta(days=int(more))
    elif text:
        try:
            day = date.fromisoformat(text)
        except ValueError:
            messages.error(request, _("Choose a day."))
            return back
        if day <= timezone.localdate():
            messages.error(request, _("Choose a day to come."))
            return back
    with audit_vm(request, vm, f"needed until {day}" if day else "needed with no end"):
        Instance.objects.filter(pk=pk).update(expires=day, expires_by=request.user if day else None, expiry_told=None)
    messages.success(request, _("%(vm)s is shut down on %(date)s.") % {"vm": vm.name, "date": day.isoformat()} if day else _("%(vm)s has no end day any more.") % {"vm": vm.name})
    return back
