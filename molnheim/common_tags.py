import re

from django import template
from django.utils import formats
from django.utils.translation import gettext

register = template.Library()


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


@register.simple_tag
def administration_section(request):
    match = request.resolver_match
    if not match:
        return ""
    if match.view_name == "admin:health":
        return "health"
    if match.view_name == "vmbackups:panel":
        return "panel"
    if match.view_name == "appsettings":
        return "settings"
    if match.view_name in ("vm_roles", "admin:logs"):
        return "security"
    if match.view_name.startswith(("admin:user_", "admin:group_")):
        return "users"
    if match.view_name.startswith("admin:tag_"):
        return "tags"
    return ""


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


@register.filter
def percent(value):
    """A percentage as the page's language writes it: 13% in English, %13 in Turkish."""
    return gettext("%(percent)s%%") % {"percent": formats.number_format(value)}
