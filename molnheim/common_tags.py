import re
from datetime import timezone

from django import template
from django.utils import formats
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

register = template.Library()


@register.filter
def when(value, precision="m"):
    """A time as the reader's own (static/js/local_time.js), and in UTC on hover: to the minute, "s" to the second or "t" the time alone."""
    if not value:
        return ""
    at = value.astimezone(timezone.utc)
    day, clock = f"{at:%Y-%m-%d}", f"{at:%H:%M}" if precision == "m" else f"{at:%H:%M:%S}"
    if precision == "t":
        return format_html('<time datetime="{}" data-local="t" title="{} {} UTC">{} UTC</time>',
                           at.isoformat(timespec="seconds"), day, clock, clock)
    # narrow, it breaks between the day and the time alone
    return format_html('<time datetime="{0}" data-local="{1}" title="{2} {3} UTC"><span class="text-nowrap">{2}</span> '
                       '<span class="text-nowrap">{3} UTC</span></time>', at.isoformat(timespec="seconds"), precision, day, clock)


@register.simple_tag(takes_context=True)
def inventory_branches(context):
    """Reuse the page's tree or supply the selected host on its subpages."""
    from computes.inventory import detail
    from computes.models import Compute

    branches = context.get("branches")
    request = context.get("request")
    host = context.get("compute")
    if branches or not isinstance(host, Compute) or not host.pk or not request:
        return branches
    match = request.resolver_match
    if match and str(match.kwargs.get("compute_id")) == str(host.pk):
        return detail(request, host).get("branches")
    return branches


# the Administration pages by group: section, permission (None: a superuser's), first page, icon, title
ADMINISTRATION = [
    (pgettext_lazy("a group of the Administration pages", "System"), [
        ("settings", "manage_settings", "appsettings", "gear", gettext_lazy("Settings")),
        ("power", None, "power:index", "battery-charging", gettext_lazy("Power cuts")),
        ("panel", "manage_panel_backup", "vmbackups:panel", "archive", gettext_lazy("Molnheim backup")),
        ("health", "view_health", "admin:health", "activity", gettext_lazy("System health")),
    ]),
    (gettext_lazy("Access"), [
        ("users", "manage_users", "admin:user_list", "people", gettext_lazy("Users and access")),
        ("logs", "read_logs", "admin:logs", "card-list", gettext_lazy("Logs")),
    ]),
    (pgettext_lazy("a group of the Administration pages", "Connections"), [
        ("notify", "manage_settings", "notify:targets", "bell", gettext_lazy("Notifications")),
        ("patches", "manage_settings", "patches:settings", "shield-check", gettext_lazy("Patch management")),
    ]),
    (gettext_lazy("Virtual machines"), [
        ("tags", "manage_tags", "admin:tag_list", "tag", gettext_lazy("Tags")),
        ("cloud", None, "instances:cloud_templates", "cloud", gettext_lazy("Cloud-init")),
    ]),
]


# those that set up the backups, by the tab they are under in their panel
BACKUP_PAGES = {
    **dict.fromkeys(("vmbackups:policies", "vmbackups:policy", "vmbackups:policy_new"), "vmbackups:policies"),
    **dict.fromkeys(("vmbackups:targets", "vmbackups:target", "vmbackups:target_new"), "vmbackups:targets"),
    **dict.fromkeys(("instances:snapshot_schedules", "instances:snapshot_schedule", "instances:snapshot_schedule_new"), "instances:snapshot_schedules"),
}


# those of one thing that open in the same panel (vm_panel.js), with what it is headed by
PANELS = [
    (gettext_lazy("Restore"), {"vmbackups:restore", "vmbackups:restore_over", "vmbackups:restore_disk", "vmbackups:browse"}),
    (gettext_lazy("Job"), {"operations:job"}),
    (gettext_lazy("Cluster"), {"cluster_new", "placement", "cluster_redundancy", "redundancy_others", "restart_rule", "keep_apart", "auto_balance", "cover_add", "resource_settings", "resource_share", "resource_what_if", "resource_vms", "plan_mail"}),
    (gettext_lazy("Service checks"), {"instances:services"}),
    (gettext_lazy("Host"), {"compute_diagnostics", "compute_live", "compute_sensor", "host_failure", "host_power", "bulk_migrate", "compute_delete"}),
    (gettext_lazy("Profile"), {f"accounts:{name}" for name in (
        "profile", "change_password", "otp_enroll", "api_token_create", "api_token_created", "api_token_delete", "ssh_key_create", "ssh_key_delete")}),
]


def panel_of(match):
    """The heading of the panel a view's page opens in, or None for a page that has none."""
    if section_of(match):
        return gettext_lazy("Administration")
    if match.view_name in BACKUP_PAGES:
        return gettext_lazy("Backups")
    return next((title for title, pages in PANELS if match.view_name in pages), None)


@register.simple_tag
def panel_title(request):
    return panel_of(request.resolver_match)


@register.simple_tag
def backup_tabs(request):
    """[(address, title, whether it is the open one)] of a page that sets up the backups; none on another page."""
    here = BACKUP_PAGES.get(request.resolver_match.view_name) if request.resolver_match else None
    return [(reverse(name), title, name == here) for name, title in (
        ("vmbackups:policies", gettext_lazy("Backup schedules")), ("instances:snapshot_schedules", gettext_lazy("Snapshot schedules")),
        ("vmbackups:targets", gettext_lazy("Backup targets")))] if here else []


@register.simple_tag
def administration_groups(request):
    """[(title, the Administration pages the user may open)], without the groups that have none."""
    groups = [(title, [{"section": section, "url": reverse(url), "icon": icon, "title": name}
                       for section, codename, url, icon, name in pages if request.user.has_perm(f"accounts.{codename}")])
              for title, pages in ADMINISTRATION]
    return [(title, pages) for title, pages in groups if pages]


@register.simple_tag
def in_backups(request):
    """Whether the page is of the main menu's Backups: not a cluster's own, which is under Infrastructure, nor the panel's backup."""
    name = request.resolver_match.view_name if request.resolver_match else ""
    if name == "protection":
        return "cluster" not in request.GET
    return name != "vmbackups:panel" and name.startswith(("vmbackups:", "instances:snapshot_schedule"))


@register.simple_tag
def administration_section(request):
    return section_of(request.resolver_match) if request.resolver_match else ""


def section_of(match):
    """The page of Administration a view belongs to, or ""."""
    if match.view_name.startswith(("admin:user_", "admin:group_", "admin:role_")):
        return "users"
    if match.view_name.startswith("admin:tag_"):
        return "tags"
    if match.view_name.startswith("notify:"):
        return "notify"
    if match.view_name.startswith("power:"):
        return "power"
    if match.view_name.startswith("instances:cloud_template"):
        return "cloud"
    return next((section for _group, pages in ADMINISTRATION for section, _codename, url, _icon, _title in pages if url == match.view_name), "")


@register.simple_tag
def app_active(request, app_name):
    # resolver_match is None on error pages such as 404
    match = request.resolver_match
    return "active" if match and match.app_name == app_name else ""


@register.simple_tag
def view_active(request, view_name):
    match = request.resolver_match
    return "active" if match and match.view_name == view_name else ""


@register.simple_tag
def class_active(request, pattern):
    # Not sure why 'class="active"' returns class=""active""
    return "active" if re.search(pattern, request.path) else ""




BINARY_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


@register.filter
def rate(value):
    """MB/s, with a decimal while it is small."""
    return formats.number_format(round(value) if value >= 100 else value, 0 if value >= 100 else 1)


@register.simple_tag
def missing_tools(hardware):
    """The programs the host lacks for its hardware to be read (computes.tools), and what installs them."""
    from computes import tools

    has = (hardware or {}).get("tools")
    rows = tools.missing(has)
    return {"rows": rows, "command": tools.command(rows, has) if rows else ""}


@register.simple_tag
def in_wastebasket(user):
    """How many deleted VMs the user could put back."""
    from instances.wastebasket import seen_by

    return seen_by(user).count()


@register.filter
def network_rate(value):
    """Mbit/s in the unit that says it with a figure or more."""
    number, unit = (value / 1000, "Gbit/s") if value >= 1000 else (value, "Mbit/s") if value >= 1 or not value else (value * 1000, "kbit/s")
    return f"{rate(number)}\xa0{unit}"


@register.filter
def pool_usage(pool):
    size, free = pool.get("size"), pool.get("free")
    if not isinstance(size, (int, float)) or not isinstance(free, (int, float)) or not size or not 0 <= free <= size:
        return None
    used = size - free
    return dict(pool, used=used, used_percent=100 * used / size)


@register.filter
def binary_size(value):
    """A size in bytes with the binary unit the forms ask in: 1536 -> 1.5 KiB, 2 GiB -> 2 GiB."""
    size, unit = float(value or 0), 0
    while abs(round(size, 1)) >= 1024 and unit < len(BINARY_UNITS) - 1:
        size, unit = size / 1024, unit + 1
    size = round(size, 1)
    return f"{formats.number_format(size, 0 if size.is_integer() else 1)}\xa0{BINARY_UNITS[unit]}"


@register.simple_tag
def pool_options(pools, facts, chosen="", without=""):
    """The options of a pool's select, each with its free space (vrtManager.connection.pool_facts)."""
    def name(pool):
        free = (facts or {}).get(pool, {}).get("free")
        return pool if free is None else gettext("%(pool)s · %(size)s free") % {"pool": pool, "size": binary_size(free)}

    return format_html_join("\n", '<option value="{}"{}>{}</option>', ((pool, mark_safe(" selected") if pool == chosen else "", name(pool)) for pool in pools if pool != without))


@register.filter
def last_part(path):
    """The file's name of a path: a disk outside every pool is named by its path."""
    return (path or "").rsplit("/", 1)[-1]


@register.simple_tag
def kib_size(kib):
    """{% kib_size n %}: a size in KiB, as libvirt gives a VM's memory."""
    return binary_size((kib or 0) * 1024)


@register.inclusion_tag("memory_field.html")
def memory_field(name, mib, ref, about=""):
    """A field for memory with its unit beside it (instances.utils.in_mib), shown in GiB when it is a quarter of one or more."""
    mib = str(mib if mib is not None else "").strip()
    big = mib.isdecimal() and int(mib) >= 1024 and int(mib) % 256 == 0
    return {"name": name, "id": ref, "about": about, "big": big, "value": f"{int(mib) / 1024:g}" if big else mib}


@register.filter
def mib_size(mib):
    """A size in MiB, as a VM's memory is kept: 4096 -> 4 GiB."""
    return binary_size((mib or 0) * 1048576)


@register.filter
def percent(value):
    """A percentage as the page's language writes it: 13% in English, %13 in Turkish."""
    return gettext("%(percent)s%%") % {"percent": formats.number_format(value)}


@register.simple_tag
def vm_notices(instance, may, admin=False):
    """What the VM's Notifications would say (instances/notifications.html), as the monitor last read it, for one with
    these rights on it, admin a superuser: a word each."""
    if not may or not instance.info or instance.is_template:
        return []
    notices = []
    if "details" in may and instance.config_differs and instance.info[0] != 5:
        notices.append(gettext("The running configuration of this virtual machine differs from its saved settings."))
    found = instance.open_findings if admin and not instance.compute.read_only else []
    if "snapshot" in may and instance.disk_warning and not (
            admin and (instance.disk_acknowledged or any(row[0].startswith("snapshot-") for row in found))):
        notices.append(instance.disk_warning)
    if admin and instance.info[0] == 1 and instance.agent_issue and not instance.agent_acknowledged:
        missing = instance.agent_issue == "missing"
        notices.append(gettext("Guest agent channel missing") if missing else gettext("Guest agent not connected"))
        found = [row for row in found if not missing or row[0] != "guest-agent"]
    if found:
        from instances.rules import title_of

        notices.extend(title_of(*row) for row in found)
    return notices


@register.filter
def alarm_words(detail):
    """What the monitor found, in the reader's language."""
    from instances.alarm_words import told

    return told(detail)


@register.filter
def log_words(log):
    """What a row of the log says, in words; of a VM without its name, which stands beside it."""
    from logs.words import told

    return told(log.message, f"VM {log.instance}")[0] if log.instance and log.message.startswith(f"VM {log.instance}: ") else log.message


@register.inclusion_tag("setup_choice.html", takes_context=True)
def setup_choice(context, compute, template=None, groups=False):
    """What a VM that is made on the host is given (instances.setup): as sent before, as the template has it, or nothing. template: the VM that is cloned; groups: whether its VM group is chosen here
    for one without a template too."""
    from computes.forms import TagsForm
    from instances import setup

    request = context["request"]
    kept, sent = setup.defaults(template) if template else {}, request.POST
    group, tags = (sent.get("vm_group") or request.GET.get("group", ""))[:80] if not template else kept.get("vm_group", ""), sent.getlist("vm-tags") or kept.get("tags", [])
    return {**setup.backups(compute, group, tags, sent.get("backup_policy", kept.get("backup_policy"))), "tags_form": TagsForm(initial={"tags": tags}, prefix="vm"),
            "paths": setup.paths(compute) if template or groups else [], "group_chosen": group, "more": setup.more(kept), "redundant": sent.get("redundant", kept.get("redundant", ""))}


@register.inclusion_tag("share_left.html")
def share_left(instance, part):
    """What its VM group's share leaves to a VM that is given more; part: "memory" or "cpus"."""
    from computes.pool import left_for

    rows = left_for(instance.compute, instance.vm_group)
    return {"shares": [(group, memory if part == "memory" else None, cpus if part == "cpus" else None) for group, memory, cpus in rows if (memory if part == "memory" else cpus) is not None]}


@register.inclusion_tag("redundancy_choice.html")
def redundancy_choice(compute, chosen=""):
    """In which redundancy group of its host a VM is that is made there (computes.focus.start_as); nothing when the host is in none."""
    from computes.failover import everyone, group_of, groups_of, key
    from computes.models import Cluster

    cluster = Cluster.of(compute)
    groups, usual = groups_of(cluster, compute.pk), group_of(cluster, compute.pk)
    rows = [("yes" if group is usual else key(group), group["name"]) for group in groups]
    return {"groups": rows, "room": any(group.get("room") for group in groups), "chosen": chosen if chosen in {value for value, _name in rows} else "no" if chosen == "no" or not everyone(groups) else "yes"}


@register.simple_tag
def redundancy_groups():
    """[(the key of a redundancy group, its name and cluster)] where a host is in more than one, so that one has to be chosen; else nothing."""
    from computes.failover import groups_of, hosts_in, key
    from computes.models import Cluster

    clusters = list(Cluster.objects.exclude(redundancy=[]))
    if not any(len(groups_of(cluster, pk)) > 1 for cluster in clusters for group in cluster.redundancy for pk in hosts_in(group)):
        return []
    return [(key(group), f"{group['name']} · {cluster.name}" if len(clusters) > 1 else group["name"]) for cluster in clusters for group in cluster.redundancy]
