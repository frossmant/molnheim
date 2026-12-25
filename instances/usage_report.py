"""What each organization's VMs were given in a month: processors, memory, storage and backups, a day at a time, and what it costs at the prices an
administrator set. The worker writes the days; one stays as it was when its VM is changed, moved or deleted later."""
import logging
import time
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from smtplib import SMTPException

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import TruncHour
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from admin.decorators import superuser_only
from appsettings.mail import ready as mail_ready
from computes.models import Compute
from logs.audit import audit

from .export import answer
from .forecast import sizes
from .models import Instance, UsageDay, UsagePrice, VMSample

logger = logging.getLogger(__name__)
GIB = 2**30
KINDS = ("vcpus", "memory", "disk", "backup")
KEPT = 1100  # days: three years
EVERY = 1800  # seconds between two writings of today
_next = 0


# -- the days ----------------------------------------------------------------

def record(day):
    """Writes what the VMs have on the day; again on the same day replaces it."""
    from vmbackups.models import Backup

    begin = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), datetime.min.time()))
    ran = {row["instance"]: row["hours"] for row in VMSample.objects.filter(at__gte=begin, at__lt=end, cpu__isnull=False).order_by().annotate(
        hour=TruncHour("at")).values("instance").annotate(hours=Count("hour", distinct=True))}
    saved = {}
    for uuid, name, host, size in Backup.objects.filter(state__in=Backup.LIVING, created_at__lt=end).order_by("created_at").values_list("vm_uuid", "vm_name", "compute_name", "size"):
        saved[uuid] = (name, host, saved.get(uuid, ("", "", 0))[2] + size)
    hosts = {host.pk: host for host in Compute.objects.all()}
    known = sizes(list(hosts))
    newest = VMSample.objects.filter(instance=OuterRef("pk"), at__lt=end, disk_bytes__isnull=False).order_by("-at").values("disk_bytes")[:1]
    rows = []
    for vm in Instance.objects.filter(is_template=False).annotate(space=Subquery(newest)):
        cores, memory = known.get(vm.pk, (0, 0))
        backup = saved.pop(vm.uuid, ("", "", 0))[2]
        rows.append((vm.uuid, vm.name, hosts[vm.compute_id], {"vcpus": cores, "memory": memory // 1024, "disk": vm.space or 0, "backup": backup, "hours": min(24, ran.get(vm.pk, 0))}))
    names = {host.name: host for host in hosts.values()}
    rows += [(uuid, name, names[host], {"backup": size}) for uuid, (name, host, size) in saved.items() if size and host in names]  # of a VM that is gone
    UsageDay.objects.bulk_create(
        [UsageDay(day=day, uuid=uuid, name=name, customer=host.customer, site=host.site_name, cluster=host.cluster, **values) for uuid, name, host, values in rows],
        update_conflicts=True, unique_fields=["day", "uuid"], update_fields=["name", "customer", "site", "cluster", *KINDS, "hours"])


def run():
    """The worker's periodic task. The first time it writes the last days too, with what the VMs have now."""
    global _next
    if time.monotonic() < _next:
        return
    _next = time.monotonic() + EVERY
    today = timezone.localdate()
    last = UsageDay.objects.order_by("-day").values_list("day", flat=True).first()
    missing = min(30, (today - last).days) if last else 30
    for back in range(missing, -1, -1):  # the day it last wrote was not over then
        record(today - timedelta(days=back))
    UsageDay.objects.filter(day__lt=today - timedelta(days=KEPT)).delete()
    send_due(today)


# -- by mail -----------------------------------------------------------------

def _month_before(day):
    return (day.replace(day=1) - timedelta(days=1)).replace(day=1)


def send(first, addresses):
    """Mails the month's report: the organizations in the text, each VM in the CSV. Raises what the mail server does."""
    from appsettings import mail

    prices = _prices()
    with translation.override(settings.LANGUAGE_CODE):
        rows, days, whole = month(first)
        shown(rows, days, whole, prices)
        groups = {}
        for row in rows:
            groups.setdefault(row["customer"], []).append(row)
        lines = [_("What the VMs of each organization had in %(month)s, on the mean of %(days)s days.") % {"month": f"{first:%Y-%m}", "days": days}, ""]
        priced = any(getattr(prices, kind) for kind in KINDS)
        for name, group in sorted(groups.items()):
            mean = {kind: sum(row["mean"][kind] for row in group) for kind in KINDS}
            cost = f" · {sum(row['cost']['sum'] for row in group):.2f} {prices.currency}".rstrip() if priced else ""
            lines.append(_("%(name)s: %(vms)s VM, %(vcpus)s vCPU, %(memory)s GiB memory, %(disk)s GiB storage, %(backup)s GiB backups") % {
                "name": name or _("Default"), "vms": len(group), "vcpus": f"{mean['vcpus']:.1f}", "memory": f"{mean['memory']:.1f}", "disk": f"{mean['disk']:.1f}",
                "backup": f"{mean['backup']:.1f}"} + cost)
        message = EmailMessage(_("Molnheim: usage in %(month)s") % {"month": f"{first:%Y-%m}"}, "\n".join(lines), None, addresses)
        message.attach(f"usage-{first:%Y-%m}.csv", table(rows, days, whole, prices, f"usage-{first:%Y-%m}").content, "text/csv")
        try:
            message.send()
        except (OSError, SMTPException) as error:
            raise OSError(mail.reason(error, mail.current())) from error


def send_due(today):
    """Last month's report, once, as soon as its last day is counted; tried again at the next pass when the mail server does not take it."""
    prices, first = _prices(), _month_before(today)
    if not prices.mail_to or prices.mailed and prices.mailed >= first or not UsageDay.objects.filter(day__gte=first, day__lt=today.replace(day=1)).exists():
        return
    try:
        send(first, addresses_of(prices.mail_to))
    except OSError as error:
        logger.warning("the usage report was not sent: %s", error)
        UsagePrice.objects.filter(pk=1).update(mail_error=str(error)[:300])
    else:
        UsagePrice.objects.filter(pk=1).update(mailed=first, mail_error="")


def addresses_of(text):
    return [part.strip() for part in text.split(",") if part.strip()]


# -- the month ---------------------------------------------------------------

def month_of(text):
    """The first day of a month written as 2026-12; this month for anything else."""
    today = timezone.localdate()
    try:
        first = date(int(text[:4]), int(text[5:7]), 1) if len(text) == 7 and text[4] == "-" else today.replace(day=1)
    except ValueError:
        first = today.replace(day=1)
    return min(first, today.replace(day=1))


def month(first, **chosen):
    """[{customer, site, cluster, uuid, name, the sums of its days}] of the month's VMs, and the days counted so far."""
    whole = monthrange(first.year, first.month)[1]
    found = UsageDay.objects.filter(day__gte=first, day__lt=first + timedelta(days=whole), **chosen)
    rows = {}
    for row in found.order_by("day").values("uuid", "customer", "site", "cluster", "name", "hours", *KINDS):
        key = (row["customer"], row["uuid"])
        total = rows.setdefault(key, {"days": 0, "hours": 0, "vcpus_ran": 0, "memory_ran": 0, **dict.fromkeys(KINDS, 0)})
        total.update({name: row[name] for name in ("customer", "site", "cluster", "uuid", "name")})
        total["days"] += 1
        total["hours"] += row["hours"]
        for kind in KINDS:
            total[kind] += row[kind]
        for kind in ("vcpus", "memory"):
            total[kind + "_ran"] += row[kind] * row["hours"] / 24
    return list(rows.values()), found.values("day").distinct().count(), whole


def price(row, prices, whole):
    """What the row's days cost, each a part of the month; {kind: amount, "sum"}."""
    ran = "_ran" if prices.running_only else ""
    units = {"vcpus": Decimal(row["vcpus" + ran]), "memory": Decimal(row["memory" + ran]) / 1024, "disk": Decimal(row["disk"]) / GIB, "backup": Decimal(row["backup"]) / GIB}
    costs = {kind: units[kind] * getattr(prices, kind) / whole for kind in KINDS}
    return {**costs, "sum": sum(costs.values())}


def shown(rows, days, whole, prices):
    """The rows with what they had on the mean of the days counted, and their costs."""
    for row in rows:
        row["mean"] = {"vcpus": row["vcpus"] / days, "memory": row["memory"] / days / 1024, "disk": row["disk"] / days / GIB, "backup": row["backup"] / days / GIB}
        row["cost"] = price(row, prices, whole)
    return rows


def together(rows):
    keys = ("days", "hours", "vcpus_ran", "memory_ran", *KINDS)
    return {key: sum(row[key] for row in rows) for key in keys}


class MailForm(forms.ModelForm):
    class Meta:
        model = UsagePrice
        fields = ["mail_to"]
        labels = {"mail_to": gettext_lazy("Send last month's report on the first of each month to")}
        help_texts = {"mail_to": gettext_lazy("E-mail addresses, separated by commas. Empty: it is not sent.")}

    def clean_mail_to(self):
        found = addresses_of(self.cleaned_data["mail_to"])
        for address in found:
            validate_email(address)
        return ", ".join(found)


class PriceForm(forms.ModelForm):
    class Meta:
        model = UsagePrice
        fields = ["currency", *KINDS, "running_only"]
        labels = {"currency": gettext_lazy("Currency"), "vcpus": gettext_lazy("A vCPU"), "memory": gettext_lazy("A GiB of memory"), "disk": gettext_lazy("A GiB of storage"),
                  "backup": gettext_lazy("A GiB of backups"), "running_only": gettext_lazy("Count processors and memory only for the hours in which a VM ran")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for kind in KINDS:
            self.initial[kind] = f"{Decimal(getattr(self.instance, kind)).normalize():f}"
            self.fields[kind].widget.attrs.update(min="0", step="any")

    def clean(self):
        data = super().clean()
        for kind in KINDS:
            if data.get(kind) is not None and data[kind] < 0:
                self.add_error(kind, _("A price is not negative"))
        return data


def _prices():
    return UsagePrice.objects.filter(pk=1).first() or UsagePrice(pk=1)


def _address(first, organization=None):
    query = {"month": f"{first:%Y-%m}", **({} if organization is None else {"organization": organization})}
    return reverse("usage_report") + "?" + urlencode(query)


def _save_mail(request, back):
    form = MailForm(request.POST, instance=_prices())
    if not form.is_valid():
        messages.error(request, " ".join(form.errors["mail_to"]))
        return redirect(back)
    chosen = form.cleaned_data["mail_to"]
    if request.POST["mail"] == "now":
        first = month_of(request.GET.get("month", ""))
        try:
            with audit(request, None, "Usage report", f"mail {first:%Y-%m} to {chosen or '-'}"):
                if not chosen:
                    raise OSError(_("Write an address first"))
                send(first, addresses_of(chosen))
        except OSError as error:
            messages.error(request, _("The report was not sent: %(error)s") % {"error": error})
        else:
            messages.success(request, _("The report of %(month)s was sent.") % {"month": f"{first:%Y-%m}"})
        return redirect(back)
    with audit(request, None, "Usage report", f"mail each month to {chosen or 'nobody'}"):
        row = form.save(commit=False)
        row.mail_error = ""
        if not row.mailed:  # it begins with this month, not with one long past
            row.mailed = _month_before(timezone.localdate())
        row.save()
    messages.success(request, _("Saved. The next report goes out on the first of next month.") if chosen else _("Saved. No report is mailed."))
    return redirect(back)


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def report(request):
    """The organizations of a month, or the VMs of one of them."""
    first, organization, prices = month_of(request.GET.get("month", "")), request.GET.get("organization"), _prices()
    if request.method == "POST" and "mail" in request.POST:
        return _save_mail(request, _address(first, organization))
    form = PriceForm(request.POST or None, instance=prices)
    if request.method == "POST" and form.is_valid():
        with audit(request, None, "Usage report", "prices: " + ", ".join(f"{name} {form.cleaned_data[name]}" for name in form.fields)):
            form.save()
        messages.success(request, _("Prices saved."))
        return redirect(_address(first, organization))
    if request.method == "POST":
        prices = _prices()
    rows, days, whole = month(first, **({} if organization is None else {"customer": organization}))
    parts = rows
    if organization is None:
        groups = {}
        for row in rows:
            groups.setdefault(row["customer"], []).append(row)
        parts = [{**together(group), "customer": name, "vms": len(group), "url": _address(first, name)} for name, group in groups.items()]
    earliest = UsageDay.objects.order_by("day").values_list("day", flat=True).first()
    before, after = (first - timedelta(days=1)).replace(day=1), (first + timedelta(days=32)).replace(day=1)
    today = timezone.localdate()
    priced = any(getattr(prices, kind) for kind in KINDS)
    return render(request, "instances/usage_report.html", {
        "tab": "usage", "first": first, "last": min(first + timedelta(days=whole - 1), today), "running": first == today.replace(day=1), "organization": organization,
        "rows": sorted(shown(parts, days, whole, prices), key=lambda row: (-row["cost"]["sum"], (row.get("name") or row["customer"]).casefold())) if days else [],
        "total": shown([together(rows)], days, whole, prices)[0] if days else None, "vms": len(rows), "days": days, "whole": whole, "prices": prices, "priced": priced, "form": form, "mail_form": MailForm(instance=prices), "mail_ready": mail_ready(),
        "open": form.is_bound, "before": _address(before, organization) if earliest and before >= earliest.replace(day=1) else None,
        "after": _address(after, organization) if after <= today else None, "all": _address(first), "csv": reverse("usage_csv") + "?" + _address(first, organization).partition("?")[2]})


@never_cache
@superuser_only
@require_GET
def as_csv(request):
    """Each VM of the month."""
    first, organization, prices = month_of(request.GET.get("month", "")), request.GET.get("organization"), _prices()
    rows, days, whole = month(first, **({} if organization is None else {"customer": organization}))
    return table(shown(rows, days, whole, prices) if days else [], days, whole, prices, f"usage-{first:%Y-%m}")


def table(rows, days, whole, prices, name):
    rows = sorted(rows, key=lambda row: (row["customer"], row["name"]))
    currency = f" ({prices.currency})" if prices.currency else ""
    return answer(name, [
        _("Organization"), _("Site"), _("Cluster"), _("VM"), "UUID", _("Days"), _("Hours running"), _("vCPUs, mean"), _("Memory, mean (GiB)"), _("Storage, mean (GiB)"),
        _("Backups, mean (GiB)"), *(name + currency for name in (_("Processors"), _("Memory"), _("Storage"), _("Backups"), _("Total")))],
        [[row["customer"], row["site"], row["cluster"], row["name"], row["uuid"], row["days"], row["hours"], *(round(row["mean"][kind], 2) for kind in KINDS),
          *(round(row["cost"][kind], 2) for kind in (*KINDS, "sum"))] for row in rows])


def as_data(first, organization=None):
    """The month for a program (the API): numbers, not texts."""
    prices = _prices()
    rows, days, whole = month(first, **({} if organization is None else {"customer": organization}))
    if days:
        shown(rows, days, whole, prices)

    def number(value):
        return round(float(value), 4)
    return {"month": f"{first:%Y-%m}", "days_counted": days, "days_in_month": whole, "currency": prices.currency, "running_hours_only": prices.running_only,
            "prices": {kind: number(getattr(prices, kind)) for kind in KINDS},
            "vms": [{"uuid": row["uuid"], "name": row["name"], "organization": row["customer"], "site": row["site"], "cluster": row["cluster"], "days": row["days"],
                     "hours_running": row["hours"], "vcpus": number(row["mean"]["vcpus"]), "memory_gib": number(row["mean"]["memory"]), "storage_gib": number(row["mean"]["disk"]),
                     "backup_gib": number(row["mean"]["backup"]), "cost": {kind: number(row["cost"][kind]) for kind in (*KINDS, "sum")}}
                    for row in sorted(rows, key=lambda row: (row["customer"], row["name"]))]}
