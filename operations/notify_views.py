"""Administration, Notifications: the targets the panel tells of its events, and what each is told."""
from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from admin.decorators import needs, superuser_only
from logs.audit import audit

from . import alerts, notify, snmp
from .events import EVENTS, GROUPS, LEVELS, PROBLEMS, USUAL
from .models import Alert, Delivery, NotifyTarget, PushDevice
from .notify_forms import FORMS, SnmpForm, TargetForm

ICONS = {"rocketchat": "chat-dots", "webhook": "braces", "email": "envelope", "syslog": "journal-text", "snmp": "broadcast", "browser": "phone"}


def _where(target):
    """Where the target sends to, without its secrets."""
    config = target.config
    if target.kind == "rocketchat":
        server = config.get("server") or _("An incoming webhook")
        return f"{server} {config.get('channels', '')}".strip()
    if target.kind == "browser":
        return ngettext("%(count)s device", "%(count)s devices", count := PushDevice.objects.count()) % {"count": count}
    if target.kind in ("syslog", "snmp"):
        return f"{config['host']}:{config['port']} · {config.get('transport', '').upper() or 'v' + config['version']}"
    return config.get("to") or {"slack": _("Slack or Mattermost message"), "own": _("JSON of your own")}.get(config.get("format"), "JSON")


@never_cache
@needs("manage_settings")
@require_GET
def targets(request):
    found = list(NotifyTarget.objects.annotate(
        waiting=Count("deliveries", filter=Q(deliveries__sent_at=None, deliveries__tries__lt=alerts.TRIES)),
        failed=Count("deliveries", filter=Q(deliveries__sent_at=None, deliveries__tries__gte=alerts.TRIES))))
    now = timezone.now()
    for target in found:
        last = target.deliveries.exclude(sent_at=None).order_by("-sent_at").first()
        problem = target.deliveries.filter(sent_at=None).exclude(error="").order_by("-pk").first()
        target.last, target.problem = last and last.sent_at, problem.error if problem else ""
        target.quiet = target.quiet_at(now)
        target.icon, target.where, target.count = ICONS[target.kind], _where(target), len(set(target.events) & set(EVENTS))
        target.new = [EVENTS[slug] for slug in target.new_events]
    return render(request, "notify/targets.html", {"targets": found, "all": len(EVENTS), "kinds": [(kind, name, ICONS[kind]) for kind, name in NotifyTarget.KINDS]})


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def sent(request):
    """What was told, to whom, and what could not be; a target that gave up is tried again when asked."""
    pending = Delivery.objects.filter(sent_at=None)
    failed, waiting = pending.filter(tries__gte=alerts.TRIES), pending.filter(tries__lt=alerts.TRIES)
    if request.method == "POST":
        key = request.POST.get("id", "")
        if not key.isdecimal() or len(key) > 18 or request.POST.get("action") != "retry":
            return HttpResponse(status=400)
        if failed.filter(pk=int(key)).update(tries=0, error=""):
            messages.success(request, _("The notification is sent again."))
        else:
            messages.info(request, _("The status has already changed."))
        return redirect("notify:sent")
    mode = request.GET.get("delivery")
    mode = mode if mode in ("pending", "failed") else "all"
    notices = Alert.objects.prefetch_related("deliveries__target")
    if mode != "all":
        notices = notices.filter(pk__in=(failed if mode == "failed" else waiting).values("alert"))
    return render(request, "notify/sent.html", {
        "delivery": mode, "failed": failed.count(), "waiting": waiting.count(), "tries": alerts.TRIES,
        "targets": NotifyTarget.objects.filter(enabled=True).exists(), "notices": Paginator(notices.order_by("-pk"), 25).get_page(request.GET.get("page"))})


@never_cache
@needs("manage_settings")
@require_http_methods(["GET", "POST"])
def edit(request, pk=None):
    if pk:
        target = get_object_or_404(NotifyTarget, pk=pk)
    else:
        kind = request.GET.get("kind")
        if kind not in FORMS:
            raise Http404
        target = NotifyTarget(kind=kind, events=USUAL, address=request.build_absolute_uri("/").rstrip("/"))
    form = TargetForm(request.POST or None, instance=target)
    config = FORMS[target.kind](request.POST or None, saved=target.config)
    if request.method == "POST" and form.is_valid() & config.is_valid():
        # what is sent to, and the secrets, are not in the log
        with audit(request, None, f"Notification target {form.cleaned_data['name']}", "change" if pk else "add"):
            target.config = config.config()
            form.save()
        if "test" in request.POST:
            return test(request, target.pk)
        messages.success(request, _("The target %(name)s is saved.") % {"name": target.name})
        return redirect("notify:targets")
    chosen = set(form["events"].value() or ())
    return render(request, "notify/target.html", {
        "target": target, "form": form, "config": config, "kind": target.get_kind_display(), "icon": ICONS[target.kind],
        "engine": notify.engine().hex() if target.kind == "snmp" else "", "usual": USUAL, "problems": PROBLEMS,
        "zone": settings.TIME_ZONE,
        "groups": [(title, [(slug, event, LEVELS[event.level], slug in chosen) for slug, event in events.items()]) for title, events in GROUPS]})


@needs("manage_settings")
@require_POST
def test(request, pk):
    """Sends a test event to the target as saved."""
    target = get_object_or_404(NotifyTarget, pk=pk)
    error = alerts.test(target)
    if error is not None:
        messages.error(request, _("%(target)s did not take the test: %(error)s") % {"target": target.name, "error": error})
        return redirect("notify:target", pk)
    unsure = target.kind == "snmp" or target.kind == "syslog" and target.config.get("transport") == "udp"
    messages.success(request, (_("A test was sent to %(target)s. It gives no answer over UDP: look for it there.") if unsure
                               else _("%(target)s took the test.")) % {"target": target.name})
    return redirect("notify:targets")


@needs("manage_settings")
@require_POST
def change(request, pk):
    """Turns a target on or off, or deletes it with what waits for it."""
    target, action = get_object_or_404(NotifyTarget, pk=pk), request.POST.get("action")
    if action not in ("on", "off", "delete", "take", "leave"):
        raise Http404
    with audit(request, None, f"Notification target {target.name}", {"on": "turn on", "off": "turn off", "take": "add the new events", "leave": "leave out the new events"}.get(action, action)):
        if action == "delete":
            target.delete()
        elif action in ("take", "leave"):
            NotifyTarget.objects.filter(pk=pk).update(known=list(EVENTS), **({"events": [*target.events, *target.new_events]} if action == "take" else {}))
        else:
            NotifyTarget.objects.filter(pk=pk).update(enabled=action == "on")
    return redirect("notify:targets")


@needs("manage_settings")
@require_GET
def mib(request):
    """The MIB of the traps, for a target's OID or the usual one."""
    target = NotifyTarget.objects.filter(kind="snmp", pk=request.GET.get("target") if request.GET.get("target", "").isdecimal() else 0).first()
    base = target.config["oid"] if target else SnmpForm.base_fields["oid"].initial
    return HttpResponse(snmp.mib(base), content_type="text/plain; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="MOLNHEIM-MIB.txt"'})
