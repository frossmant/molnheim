"""Hiding a finding of the Health page for a while, with a note for the other administrators on why."""
from datetime import timedelta

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from admin.decorators import superuser_only
from logs.audit import audit
from molnheim.middleware import same_origin_referer

from .models import Instance, Snooze

DAYS = ("1", "7", "30", "90")
FINDING = "finding"  # of a VM's rules: its key is "<VM>:<the finding's key>", and it is acknowledged as long (tuning_ack)


def hidden():
    """{kind: the keys of what is hidden now}"""
    found = {}
    for kind, key in Snooze.objects.filter(until__gt=timezone.now()).exclude(kind=FINDING).values_list("kind", "key"):
        found.setdefault(kind, set()).add(key)
    return found


def of_vm(vm):
    """{a finding's key: its Snooze} of the VM."""
    start = f"{vm.pk}:"
    return {row.key.removeprefix(start): row for row in Snooze.objects.filter(kind=FINDING, key__startswith=start, until__gt=timezone.now()).select_related("user")}


def _wake(row):
    """What was acknowledged with the snooze is open again; the monitor's next reading counts it."""
    if row.kind == FINDING:
        pk, _sep, key = row.key.partition(":")
        vm = Instance.objects.filter(pk=pk).first()
        if vm and key in vm.tuning_ack:
            vm.tuning_ack.pop(key)
            Instance.objects.filter(pk=vm.pk).update(tuning_ack=vm.tuning_ack)
    row.delete()


def run():
    for row in Snooze.objects.filter(until__lte=timezone.now()):
        _wake(row)


def until_of(request):
    """The time the form asks for, or None."""
    days = request.POST.get("days", "")
    if days in DAYS:
        return timezone.now() + timedelta(days=int(days))
    try:
        day = parse_date(request.POST.get("until", ""))
    except ValueError:
        day = None
    if day is None or day <= timezone.localdate() or day > timezone.localdate() + timedelta(days=730):
        return None
    return timezone.localtime().replace(year=day.year, month=day.month, day=day.day, hour=0, minute=0, second=0, microsecond=0)


@superuser_only
@require_POST
def snooze(request):
    from .attention import KINDS

    kind, key, title = request.POST.get("kind", ""), request.POST.get("key", ""), request.POST.get("title", "").strip()[:255]
    back = redirect(same_origin_referer(request, reverse("attention")))
    if kind != FINDING and kind not in KINDS or not key or len(key) > 255:
        return HttpResponse(status=400)
    until = until_of(request)
    if until is None:
        messages.error(request, _("Choose a day to come."))
        return back
    if kind == FINDING:
        from .tuning import acknowledge

        pk, _sep, name = key.partition(":")
        if not pk.isdecimal() or len(pk) > 18 or not acknowledge(pk, name):
            messages.info(request, _("The status has already changed."))
            return back
    with audit(request, None, title or KINDS[kind][0] if kind != FINDING else title, f"hide until {until:%Y-%m-%d}"):
        Snooze.objects.update_or_create(kind=kind, key=key, defaults={"title": title, "until": until, "note": " ".join(request.POST.get("note", "").split())[:300], "user": request.user})
    messages.success(request, _("Hidden until %(date)s.") % {"date": f"{timezone.localtime(until):%Y-%m-%d}"})
    return back


@superuser_only
@require_POST
def show_again(request, pk):
    row = get_object_or_404(Snooze, pk=pk)
    with audit(request, None, row.title, "show again"):
        _wake(row)
    return redirect(same_origin_referer(request, reverse("attention")))
