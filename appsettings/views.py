import re
from pathlib import Path

from admin.decorators import needs, superuser_only
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
from logs.audit import audit
from operations.utils import BOUNDS
from vrtManager.util import OperationError

from appsettings import mail
from appsettings.models import AppSettings
from appsettings.settings import fixed


# the themes "manage.py build_themes" compiles; base.html links the chosen one
THEMES_DIR = Path(settings.BASE_DIR, "static", "css", "themes")

# the whole-number settings and their range: they are read as numbers, and a
# letter would break the page or the job that reads one
NUMBERS = {
    **{key: bounds[:2] for key, bounds in BOUNDS.items()},
    "LOGS_PER_PAGE": (1, 1000),
    **dict.fromkeys(("HOST_CPU_LIMIT", "HOST_MEMORY_LIMIT", "HOST_STORAGE_LIMIT"), (1, 100)),
    "LOGIN_FAILURE_LIMIT": (1, 1000),
    "LOGIN_LOCKOUT_MINUTES": (1, 10080),
    "LOGIN_SESSION_HOURS": (1, 8760),
    "SNAPSHOT_FREE_SPACE_PERCENT": (0, 100),
    "SNAPSHOT_FREE_SPACE_MIN_GIB": (0, 100000),
    "PATCH_SNAPSHOT_DAYS": (0, 365),
    "WASTEBASKET_DAYS": (0, 30),
    "INSTANCE_VOLUME_DEFAULT_OWNER_UID": (0, 4294967294),
    "INSTANCE_VOLUME_DEFAULT_OWNER_GID": (0, 4294967294),
}


# the Settings page's tabs, in order, each with its sections; a setting in none shows under Other.
# The titles stay English here: the page links the tabs by slug and translates them
GROUPS = [
    (gettext_noop("General"), [
        (gettext_noop("Lists and pages"), ["VIEW_INSTANCES_LIST_STYLE", "VM_DRBD_STATUS", "LOGS_PER_PAGE", "SETUP_CHECKLIST"]),
        (gettext_noop("Notifications"), ["BROWSER_NOTIFICATIONS"]),
    ]),
    (gettext_noop("Virtual machines"), [
        (gettext_noop("New VM defaults"), ["INSTANCE_ARCH_DEFAULT_TYPE", "INSTANCE_MACHINE_DEFAULT_TYPE",
                                           "INSTANCE_FIRMWARE_DEFAULT_TYPE", "INSTANCE_CPU_DEFAULT_MODE", "INSTANCE_NIC_DEFAULT_TYPE",
                                           "INSTANCE_VIDEO_DEFAULT_TYPE", "INSTANCE_INPUT_DEFAULT_DEVICE", "INSTANCE_CDROM_ADD"]),
        (gettext_noop("New disk defaults"), ["INSTANCE_VOLUME_DEFAULT_BUS", "INSTANCE_VOLUME_DEFAULT_FORMAT",
                                             "INSTANCE_VOLUME_DEFAULT_CACHE", "INSTANCE_VOLUME_DEFAULT_IO",
                                             "INSTANCE_VOLUME_DEFAULT_DISCARD", "INSTANCE_VOLUME_DEFAULT_DETECT_ZEROES",
                                             "INSTANCE_VOLUME_DEFAULT_SCSI_CONTROLLER", "INSTANCE_VOLUME_DEFAULT_OWNER_UID",
                                             "INSTANCE_VOLUME_DEFAULT_OWNER_GID"]),
        (gettext_noop("Deleted VMs"), ["WASTEBASKET_DAYS"]),
        (gettext_noop("Clones"), ["CLONE_INSTANCE_AUTO_NAME", "CLONE_INSTANCE_DEFAULT_PREFIX"]),
        (gettext_noop("What users see"), ["SHOW_ACCESS_ROOT_PASSWORD", "SHOW_ACCESS_SSH_KEYS", "QUOTA_DEBUG"]),
    ]),
    (gettext_noop("Console"), [
        (None, ["SERIAL_CONSOLE", "CONSOLE_SCALE", "CONSOLE_VIEW_ONLY", "CONSOLE_RESIZE_SESSION", "CONSOLE_CLIP_VIEWPORT"]),
    ]),
    (gettext_noop("Jobs and history"), [
        (gettext_noop("Snapshots"), ["SNAPSHOT_FREE_SPACE_PERCENT", "SNAPSHOT_FREE_SPACE_MIN_GIB", "PATCH_SNAPSHOT_DAYS"]),
        (gettext_noop("Jobs"), ["WORKER_CONCURRENCY", "MIGRATION_BANDWIDTH"]),
        (gettext_noop("History"), ["JOB_RETENTION_DAYS", "LOG_RETENTION_DAYS"]),
    ]),
    (gettext_noop("Login"), [
        (gettext_noop("Ways to sign in"), ["TWO_FACTOR", "TWO_FACTOR_REQUIRED", "PASSKEYS"]),
        (gettext_noop("Limits"), ["LOGIN_FAILURE_LIMIT", "LOGIN_LOCKOUT_MINUTES", "LOGIN_SESSION_HOURS", "LOGIN_NOTICE"]),
    ]),
    (gettext_noop("Monitoring"), [
        (gettext_noop("A host is short of"), ["HOST_CPU_LIMIT", "HOST_MEMORY_LIMIT", "HOST_STORAGE_LIMIT"]),
        (gettext_noop("Tell when the panel itself is down"), ["HEARTBEAT_URL"]),
    ]),
]
# how users sign in: who manages the settings but is no superuser sees these and changes none, as they guard the superusers' accounts too
SUPERUSERS = {"TWO_FACTOR", "TWO_FACTOR_REQUIRED", "PASSKEYS", "LOGIN_FAILURE_LIMIT", "LOGIN_LOCKOUT_MINUTES", "LOGIN_SESSION_HOURS"}
# what a choice is called; the others are said as they are
DEFAULT = {"default": gettext_noop("Default")}
CHOICES = {
    "TWO_FACTOR_REQUIRED": {"nobody": gettext_noop("Nobody"), "administrators": gettext_noop("Administrators"), "everyone": gettext_noop("Everyone")},
    "VIEW_INSTANCES_LIST_STYLE": {"grouped": gettext_noop("Group by host"), "nongrouped": gettext_noop("One list")},
    "INSTANCE_CDROM_ADD": {"None": gettext_noop("No CD-ROM drive")},
    "INSTANCE_INPUT_DEFAULT_DEVICE": {"None": gettext_noop("No input device")},
    "INSTANCE_VIDEO_DEFAULT_TYPE": {"None": gettext_noop("No video device")},
}
# a tab's former names, in links and bookmarks
FORMER = {"new-vm-defaults": "virtual-machines", "disks": "virtual-machines", "clones": "virtual-machines",
          "vm-access-and-owners": "virtual-machines", "snapshots-and-jobs": "jobs-and-history",
          "migrations": "jobs-and-history"}


def refusal(setting, value):
    """Why the value cannot be saved for the setting, or None."""
    if len(value) > AppSettings._meta.get_field("value").max_length:
        return _("%(setting)s takes at most %(length)s characters") % {
            "setting": _(setting.name), "length": AppSettings._meta.get_field("value").max_length}
    if setting.key == "BOOTSTRAP_THEME":
        from .context_processors import THEMES

        return None if value in THEMES else _("Unknown theme: %(theme)s") % {"theme": value}
    if setting.key == "HEARTBEAT_URL":
        from operations.heartbeat import valid

        return None if not value or valid(value) else _("Write a whole address, beginning with https:// or http://, or none.")
    if setting.key in NUMBERS:
        low, high = NUMBERS[setting.key]
        if not (value.isascii() and value.isdigit() and len(value) <= 10 and low <= int(value) <= high):
            return _("%(setting)s must be a whole number between %(low)s and %(high)s") % {
                "setting": _(setting.name), "low": low, "high": high}
    elif setting.choices and value not in setting.choices_as_list():
        return _("%(setting)s must be one of %(choices)s") % {
            "setting": _(setting.name), "choices": ", ".join(setting.choices_as_list())}
    elif setting.key == "CLONE_INSTANCE_DEFAULT_PREFIX" and not re.fullmatch(r"[a-zA-Z0-9-]+", value):
        # a clone's name is the prefix and a number, and takes only these
        return _("%(setting)s takes letters, digits and '-' only") % {"setting": _(setting.name)}
    return None


def combined_refusal(values):
    """Why settings that work only together cannot be saved as values
    (key: value, saved or new), untranslated, or None."""
    # libvirt refuses such a disk: every new VM would fail
    if values["INSTANCE_VOLUME_DEFAULT_IO"] == "native" and values["INSTANCE_VOLUME_DEFAULT_CACHE"] not in ("none", "directsync"):
        return gettext_noop("Disk I/O native needs disk cache none or directsync")
    return None


@needs("manage_settings")
def appsettings(request, mail_form=None):
    """The settings, in tabs; a tab's form saves its changed settings,
    or none of them when one is refused."""
    from .context_processors import DARK_THEMES, THEMES as themes_list
    settings_by_key = {s.key: s for s in AppSettings.objects.all()}
    bootstrap_theme = settings_by_key["BOOTSTRAP_THEME"]

    if request.method == "POST" and mail_form is None:
        # a field counts as changed against the value the page showed (was-KEY): one left
        # as it was does not undo what another administrator saved meanwhile
        posted = sorted(((s, request.POST[s.key]) for s in settings_by_key.values() if s.key in request.POST and fixed(s.key) is None),
                        key=lambda item: item[0].name)
        changed = [(s, value) for s, value in posted if value != request.POST.get(f"was-{s.key}", s.value)]
        if not request.user.is_superuser and any(s.key in SUPERUSERS for s, _v in changed):
            raise PermissionDenied
        refusals = [refused for refused in (refusal(s, value) for s, value in changed) if refused]
        # checked only when the pair changes: a pair saved before does not block other settings
        pair = {"INSTANCE_VOLUME_DEFAULT_IO", "INSTANCE_VOLUME_DEFAULT_CACHE"}
        pair_changed = bool(pair & {s.key for s, _v in changed})
        if not refusals and pair_changed and (refused := combined_refusal(
                {key: s.value for key, s in settings_by_key.items()} | {s.key: value for s, value in changed})):
            refusals = [_(refused)]
        for refused in refusals:
            messages.error(request, refused)
        if changed and not refusals:
            action = "change " + ", ".join(f"{s.name} to {value}" if s.key != "HEARTBEAT_URL" or not value else f"{s.name} to an address" for s, value in changed)
            try:
                # one row, and all of the group or none of it
                with audit(request, None, "Settings", action), transaction.atomic():
                    # the pair as saved now, locked: another administrator's save of its other half
                    # since this page was read must not make it one libvirt refuses
                    if pair_changed:
                        saved = AppSettings.objects.select_for_update().filter(key__in=pair).values_list("key", "value")
                        if refused := combined_refusal(dict(saved) | {s.key: value for s, value in changed}):
                            raise OperationError(refused)
                    for setting, value in changed:
                        setting.value = value
                        setting.save()
            except (DatabaseError, OperationError) as err:  # the audit row records it as failed
                messages.error(request, err)
            else:
                messages.success(request, _("Saved: %(settings)s") % {"settings": ", ".join(_(s.name) for s, _v in changed)})
        elif not refusals:
            messages.info(request, _("Nothing changed"))
        return HttpResponseRedirect(request.get_full_path())

    for key in ("BOOTSTRAP_THEME", "PANEL_LANGUAGE"):  # General has them under Appearance
        settings_by_key.pop(key, None)
    tabs = {}
    for title, sections in GROUPS:
        shown = [(heading, [settings_by_key.pop(key) for key in keys if key in settings_by_key]) for heading, keys in sections]
        tabs[slugify(title)] = (title, [section for section in shown if section[1]])
    if request.user.is_superuser:  # links to set up a one-time code are sent through it
        tabs["e-mail"] = (gettext_noop("E-mail"), [])
    if settings_by_key:
        tabs["other"] = (gettext_noop("Other"), [(None, sorted(settings_by_key.values(), key=lambda s: s.name))])
    selected = request.GET.get("section", "general") if mail_form is None else "e-mail"
    if selected == "alerts":  # links and bookmarks from before the notification targets
        return redirect("notify:targets")
    selected = FORMER.get(selected, selected)
    if selected not in tabs:
        selected = "general"
    title, sections = tabs[selected]
    for _heading, items in sections:
        for setting in items:
            setting.bounds = NUMBERS.get(setting.key)
            setting.fixed = fixed(setting.key)
            setting.locked = setting.key in SUPERUSERS and not request.user.is_superuser
            named = {**DEFAULT, **CHOICES.get(setting.key, {})}
            setting.options = [(choice, named.get(choice, choice)) for choice in setting.choices_as_list()]
    from computes.models import Compute
    from vrtManager.connection import CONN_SSH

    watched = Compute.objects.filter(type=CONN_SSH).order_by("name") if selected == "monitoring" and request.user.is_superuser else ()
    return render(request, "appsettings.html", {
        "ssh_hosts": watched,
        "bootstrap_theme": bootstrap_theme, "themes_list": themes_list, "dark_themes": DARK_THEMES,
        "tabs": [(key, tab[0]) for key, tab in tabs.items()],
        "selected": selected, "title": title, "sections": sections, **(mail.context(request, mail_form) if selected == "e-mail" else {}),
    })


@superuser_only
@require_POST
def watch_hardware(request):
    """The hosts whose hardware the worker reads over SSH; one the page did not show stays as it is."""
    from computes.models import Compute
    from vrtManager.connection import CONN_SSH

    shown, chosen = (set(filter(str.isdecimal, request.POST.getlist(name))) for name in ("shown", "host"))
    changed = [host for host in Compute.objects.filter(type=CONN_SSH, pk__in=shown).order_by("name") if host.watch_hardware != (str(host.pk) in chosen)]
    for host in changed:
        turned = not host.watch_hardware
        with audit(request, host, f"Compute {host.name}", f"turn {'on' if turned else 'off'} hardware monitoring"):
            Compute.objects.filter(pk=host.pk).update(watch_hardware=turned)
    if changed:
        messages.success(request, _("Saved. The next reading comes within five minutes."))
    else:
        messages.info(request, _("Nothing changed"))
    return redirect(reverse("appsettings") + "?section=monitoring#hardware")
