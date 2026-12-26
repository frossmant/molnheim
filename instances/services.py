"""Service checks: a VM may run while what it is for does not answer. The worker opens a web page, a port or a TLS connection in the VM itself, from the
panel, and tells when it fails and when it is back. A VM that is shut off is no fault."""
import logging
import re
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit

import urllib3
from cryptography import x509
from django import forms
from django.contrib import messages
from django.db import close_old_connections, connections
from django.db.models import F, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from libvirt import libvirtError

from admin.decorators import superuser_only
from logs.audit import audit_vm
from operations.alerts import alert
from operations.utils import safe_text, say, words
from vrtManager.util import OperationError

from .models import Instance, ServiceCheck, ServiceDay
from .views import get_instance

logger = logging.getLogger(__name__)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)  # a check that does not verify was set so
TIMEOUT = 10  # seconds for each step
READ = 1 << 20  # of a page
AT_ONCE = 16
SHOWN = 30  # days of the share of answers
OK, SOON, DOWN, OFF = ServiceCheck.OK, ServiceCheck.SOON, ServiceCheck.DOWN, ServiceCheck.OFF
_running = None


class Failed(Exception):
    def __init__(self, text, /, **values):
        super().__init__(text)
        self.message = say(text, **values)


# -- one try -----------------------------------------------------------------

def _reason(error):
    """What a connection that failed is told as."""
    while isinstance(error, urllib3.exceptions.HTTPError) and isinstance(getattr(error, "reason", None), Exception):
        error = error.reason
    error = error.__cause__ if isinstance(error, urllib3.exceptions.HTTPError) and error.__cause__ else error
    if isinstance(error, ssl.SSLCertVerificationError):
        return Failed(gettext_noop("The certificate is not trusted: %(error)s"), error=error.verify_message)
    if isinstance(error, ssl.SSLError):
        return Failed(gettext_noop("No TLS connection: %(error)s"), error=error.reason or safe_text(error))
    if isinstance(error, (TimeoutError, urllib3.exceptions.TimeoutError)):
        return Failed(gettext_noop("No answer within %(seconds)s seconds"), seconds=TIMEOUT)
    if isinstance(error, ConnectionRefusedError):
        return Failed(gettext_noop("Nothing listens on this port"))
    if isinstance(error, (socket.gaierror, urllib3.exceptions.NameResolutionError)):
        return Failed(gettext_noop("The name is not known"))
    return Failed(gettext_noop("No connection: %(error)s"), error=safe_text(error)[:200])


def certificate_ends(host, port, verify):
    """When the certificate of the server ends; verify: it must be a trusted one of that name."""
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=TIMEOUT) as plain, context.wrap_socket(plain, server_hostname=host) as secure:
        return x509.load_der_x509_certificate(secure.getpeercert(True)).not_valid_after_utc


def attempt(check):
    """(ms it took, when the certificate ends or None); raises Failed."""
    begun, ends = time.monotonic(), None
    try:
        if check.kind == "tcp":
            socket.create_connection((check.host, check.port), timeout=TIMEOUT).close()
        elif check.kind == "tls":
            ends = certificate_ends(check.host, check.port, check.verify)
        else:
            parts = urlsplit(check.url)
            if parts.scheme == "https":
                ends = certificate_ends(parts.hostname, parts.port or 443, check.verify)
            begun = time.monotonic()
            with urllib3.PoolManager(timeout=urllib3.Timeout(connect=TIMEOUT, read=TIMEOUT), retries=False,
                                     cert_reqs="CERT_REQUIRED" if check.verify else "CERT_NONE", assert_hostname=None if check.verify else False) as pool:
                answer = pool.request("GET", check.url, headers={"User-Agent": "Molnheim service check", "Accept-Encoding": "identity"}, preload_content=False, redirect=False)
                try:
                    if not 200 <= answer.status < 400:
                        raise Failed(gettext_noop("The server answers %(status)s"), status=f"{answer.status} {answer.reason or ''}".strip()[:100])
                    if check.contains and check.contains not in answer.read(READ).decode("utf-8", "replace"):
                        raise Failed(gettext_noop("The page does not have the text “%(wanted)s”"), wanted=check.contains)
                finally:
                    answer.close()
    except (OSError, urllib3.exceptions.HTTPError, ValueError) as error:
        raise _reason(error) from None
    return round((time.monotonic() - begun) * 1000), ends


# -- what comes of it --------------------------------------------------------

def _is_off(vm):
    """Whether the VM is shut off, or its host switched off: its services do not answer then, and that is no fault."""
    if vm.compute.off_since:
        return True
    try:
        return vm.proxy.get_status() == 5
    except (libvirtError, OperationError):
        return False


def note(check, took=None, ends=None, failed=None):
    """Keeps the result of a try, and tells a change."""
    now, before = timezone.now(), check.state
    failures = check.failures + 1 if failed else 0
    state, said = OK, []
    if failed:
        said = failed.message
        state = OFF if _is_off(check.instance) else DOWN if failures >= check.tries else before or OK
        failures = 0 if state == OFF else failures
    elif ends is not None and ends - now < timedelta(days=check.warn_days):
        state, said = SOON, say(gettext_noop("The certificate ends on %(date)s"), date=f"{timezone.localtime(ends):%Y-%m-%d}") if ends > now else say(
            gettext_noop("The certificate ended on %(date)s"), date=f"{timezone.localtime(ends):%Y-%m-%d}")
    kept = ServiceCheck.objects.filter(pk=check.pk, tried_at=check.tried_at).update(
        state=state, failures=failures, said=said, took=took, tried_at=now, **({"ends": ends} if ends else {}), **({"since": now} if state != before else {}))
    if not kept:  # changed or tried by another meanwhile
        return
    if state != OFF:
        ServiceDay.objects.get_or_create(check_of=check, day=timezone.localdate())
        ServiceDay.objects.filter(check_of=check, day=timezone.localdate()).update(tried=F("tried") + 1, answered=F("answered") + (0 if failed else 1))
    if state != before:
        _tell(check, before, state, said)


def _tell(check, before, state, said):
    vm, values = check.instance, {"service": check.name, "vm": check.instance.name}
    if state == DOWN:
        alert(say(gettext_noop("%(service)s on %(vm)s does not answer"), **values), said, event="service.down", vm=vm, path=reverse("instances:services", args=[vm.pk]))
    elif before == DOWN and state != OFF:
        alert(say(gettext_noop("%(service)s on %(vm)s answers again"), **values), say(gettext_noop("It answers as it should.")), event="service.down", resolved=True, vm=vm,
              path=reverse("instances:services", args=[vm.pk]))
    if state == SOON:
        alert(say(gettext_noop("The certificate of %(service)s on %(vm)s ends soon"), **values), said, event="service.certificate", vm=vm, path=reverse("instances:services", args=[vm.pk]))


def look(check):
    try:
        took, ends = attempt(check)
    except Failed as error:
        note(check, failed=error)
    else:
        note(check, took, ends)


def due(now):
    return [check for check in ServiceCheck.objects.filter(enabled=True, instance__is_template=False).select_related("instance__compute")
            if check.tried_at is None or now - check.tried_at >= timedelta(minutes=check.every) - timedelta(seconds=20)]


def _alone(check):
    try:
        look(check)
    except Exception:
        logger.exception("the service check %s failed", check.pk)
    finally:
        connections.close_all()


def run():
    """The worker's periodic task: the checks go on in threads of their own, as a service may take its whole time to fail."""
    global _running
    if _running and _running.is_alive():
        return
    checks = due(timezone.now())
    if not checks:
        return

    def work():
        try:
            with ThreadPoolExecutor(AT_ONCE, "service") as pool:
                list(pool.map(_alone, checks))
            ServiceDay.objects.filter(day__lt=timezone.localdate() - timedelta(days=400)).delete()
        except Exception:
            logger.exception("the service checks failed")
        finally:
            close_old_connections()

    _running = threading.Thread(target=work, name="service-checks", daemon=True)
    _running.start()


# -- the pages ---------------------------------------------------------------

def shown(checks):
    """The checks with what a page says of them: answers, the percent of the last month's tries."""
    checks, days = list(checks), {}
    since = timezone.localdate() - timedelta(days=SHOWN - 1)
    sums = {row["check_of"]: row for row in ServiceDay.objects.filter(check_of__in=checks, day__gte=since).values("check_of").annotate(all=Sum("tried"), good=Sum("answered"))}
    for row in ServiceDay.objects.filter(check_of__in=checks, day__gte=since):
        days[row.check_of_id, row.day] = row
    for check in checks:
        check.strip = [{"day": day, "row": row, "level": "" if not row or not row.tried else "good" if row.answered == row.tried else "some" if row.answered else "none"}
                       for day in (since + timedelta(days=number) for number in range(SHOWN)) for row in [days.get((check.pk, day))]]
        row = sums.get(check.pk)
        check.answers = round(100 * row["good"] / row["all"], 2) if row and row["all"] else None
        check.text = words(check.said) if check.said else ""
        check.at = check.url if check.kind == "http" else f"{check.host}:{check.port}"
    return checks


def failing():
    """Those to look at, for the Needs attention page."""
    return ServiceCheck.objects.filter(enabled=True, state__in=(DOWN, SOON)).select_related("instance__compute").order_by("state", "name")


class CheckForm(forms.ModelForm):
    class Meta:
        model = ServiceCheck
        fields = ["name", "kind", "url", "contains", "host", "port", "verify", "warn_days", "every", "tries", "enabled"]
        labels = {"name": gettext_lazy("Name"), "kind": gettext_lazy("Check"), "url": gettext_lazy("Address"), "contains": gettext_lazy("The page has this text"),
                  "host": gettext_lazy("Host name or address"), "port": gettext_lazy("Port"), "verify": gettext_lazy("Verify the certificate"),
                  "warn_days": gettext_lazy("Tell this many days before the certificate ends"), "every": gettext_lazy("Try every (minutes)"),
                  "tries": gettext_lazy("Tell after failures in a row"), "enabled": gettext_lazy("On")}
        help_texts = {"contains": gettext_lazy("Optional. Without it, any answer from 200 to 399 is good."), "host": gettext_lazy("As the panel reaches it, not the name inside the guest alone."),
                      "verify": gettext_lazy("Turn it off only for a certificate of its own making.")}
        widgets = {"url": forms.TextInput(attrs={"placeholder": "https://app.example.com/login", "inputmode": "url"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, most in (("warn_days", 365), ("every", 1440), ("tries", 20)):
            self.fields[name].widget.attrs.update(min=1, max=most)
        self.fields["port"].widget.attrs.update(min=1, max=65535)

    def clean(self):
        from computes.validators import validate_hostname

        data = super().clean()
        for name, most in (("warn_days", 365), ("every", 1440), ("tries", 20)):
            if data.get(name) is not None and not 1 <= data[name] <= most:
                self.add_error(name, _("A number from 1 to %(most)s") % {"most": most})
        if data.get("kind") == "http":
            data.update(host="", port=None)
            try:
                parts = urlsplit(data.get("url", "").strip())
                good = parts.scheme in ("http", "https") and parts.hostname and not parts.username and not re.search(r"\s", data["url"]) and parts.port != 0
            except ValueError:
                good = False
            if not good:
                self.add_error("url", _("Give an http or https address"))
        else:
            data.update(url="", contains="")
            if not data.get("port") or data["port"] > 65535:
                self.add_error("port", _("A port is a number from 1 to 65535"))
            try:
                validate_hostname(data.get("host", ""))
            except forms.ValidationError as error:
                self.add_error("host", error)
        return data


def _addresses(vm):
    """The VM's IPv4 addresses, offered in the form."""
    try:
        return sorted({address.partition("/")[0] for ipv4, _ipv6 in vm.proxy.get_addresses().values() for address in ipv4 or [] if not address.startswith("127.")})
    except (libvirtError, OperationError):
        return []


@never_cache
@require_http_methods(["GET", "POST"])
def services(request, pk):
    """The checks of a VM: whoever sees the VM sees how they are, a superuser changes them."""
    vm = get_instance(request.user, pk, perm_type="details")
    changes = request.user.is_superuser
    if request.method == "POST" and not changes:
        return superuser_only(services)(request, pk)
    chosen = get_object_or_404(ServiceCheck, pk=request.GET["check"], instance=vm) if changes and request.GET.get("check", "").isdecimal() else None
    form = CheckForm(request.POST or None, instance=chosen or ServiceCheck(instance=vm)) if changes else None
    if request.method == "POST" and form.is_valid():
        action = ("change" if chosen else "add") + f" service check {form.cleaned_data['name']}: {form.cleaned_data['url'] or '{host}:{port}'.format(**form.cleaned_data)}"
        with audit_vm(request, vm, action):
            check = form.save(commit=False)
            check.state, check.failures, check.said, check.tried_at, check.ends = "", 0, [], None, None  # what was found is of another service
            check.save()
        if check.enabled:
            look(ServiceCheck.objects.select_related("instance__compute").get(pk=check.pk))
        messages.success(request, _("Service check saved."))
        return redirect("instances:services", vm.pk)
    return render(request, "instances/services.html", {
        "instance": vm, "checks": shown(vm.service_checks.all()), "form": form, "chosen": chosen, "days": SHOWN, "addresses": _addresses(vm) if changes else [],
        "open": chosen or form is not None and form.is_bound or changes and not vm.service_checks.exists()})


@require_POST
@superuser_only
def change(request, pk, check_id):
    vm = get_instance(request.user, pk)
    check = get_object_or_404(ServiceCheck.objects.select_related("instance__compute"), pk=check_id, instance=vm)
    if "delete" in request.POST:
        with audit_vm(request, vm, f"delete service check {check.name}"):
            check.delete()
        messages.success(request, _("Service check deleted."))
    else:
        look(check)
    return redirect("instances:services", vm.pk)


@never_cache
@superuser_only
@require_GET
def overview(request):
    """Every check, those that fail first."""
    order = {DOWN: 0, SOON: 1, "": 2, OK: 3, OFF: 4}
    checks = shown(ServiceCheck.objects.select_related("instance__compute"))
    checks.sort(key=lambda check: (not check.enabled, order[check.state], check.instance.name.casefold(), check.name.casefold()))
    return render(request, "instances/services_all.html", {"tab": "services", "checks": checks, "days": SHOWN, "vms": Instance.objects.filter(is_template=False).exists()})
