"""Compatibility API for panel forms. Only explicitly reviewed view names are callable."""
from copy import copy

from django.contrib import messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.http import Http404, QueryDict
from django.urls import URLResolver, get_resolver, resolve
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from drf_spectacular.utils import extend_schema
from lxml import html
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .client_api import ClientView


def names(namespace, entries):
    return {namespace + ":" + key for key in entries.split()}


# Each callback retains its own object-level and action permissions. Never proxy
# login, account recovery, device approval, token issuance, or arbitrary URLs.
USER = names("instances", """
    index states find_address instance bulk_power bulk_snapshot poweron powercycle
    poweroff suspend resume force_off destroy migrate status screen nic_addresses stats usage osinfo
    rootpasswd add_public_key resizevm_cpu resize_memory resize_disk grow_filesystem wastebasket wastebasket_change add_new_vol delete_vol
    add_existing_vol edit_volume detach_vol add_cdrom fstrim detach_cdrom unmount_iso
    mount_iso console_media set_console_media refresh_iso snapshot delete_snapshot revert_snapshot create_external_snapshot
    revert_external_snapshot delete_external_snapshot set_vcpu set_cpu_type set_vcpu_hotplug set_autostart
    unset_autostart set_bootmenu unset_bootmenu set_bootorder change_xml set_guest_agent
    set_video_model set_rng set_tpm set_on_crash set_switches set_defaults change_network add_network delete_network
    processor_form host_devices migrate_plan migrate_targets move_disk add_usb_hostdev delete_usb_hostdev
    add_pci_hostdev delete_pci_hostdev set_link_state set_qos unset_qos clone update_console
    change_options set_template getvvfile create_instance_select_type create_instance
    guess_mac_address guess_clone_name random_mac_address sshkeys
""") | names("operations", "jobs job cancel resolve acknowledge acknowledge_all") | {"vm_logs"} | names("vmbackups", "create delete restore restore_over")

ADMIN = names("accounts", "user_instance_create user_instance_update user_instance_delete") | names("admin", """
    health group_list group_create group_update group_delete user_list user_create user_update user_delete
    user_block user_unblock logs logs_export tag_list tag_update tag_delete
""") | names("vmbackups", """
    index panel verify restore_disk policies policy_new policy targets target_new pools target
""") | names("instances", """
    flavors flavor_create flavor_delete bulk_tag bulk_restart bulk_owner add_owner set_remote_restart set_protected set_expiry set_disk_limit set_tags
""") | set("""
    appsettings computes balance auto_balance availability plan_mail readiness start_order resources resource_settings resource_share resource_what_if resource_vms recovery_plan protection cover_add add_host overview
    compute_diagnostics host_room compute_sensor host_failure host_power compute_update compute_delete compute_maintenance compute_graph compute_capacity
    instances bulk_migrate nodedevs storages volumes storage download_volume networks network interfaces
    interface nwfilters nwfilter virtsecrets machines buses
""".split())


def catalog(patterns, allowed, prefix="", namespace=""):
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            if not route.startswith("api/"):
                scoped = namespace + (pattern.namespace + ":" if pattern.namespace else "")
                yield from catalog(pattern.url_patterns, allowed, route, scoped)
        elif pattern.name and namespace + pattern.name in allowed:
            yield {"name": namespace + pattern.name, "route": route}


class Features(ClientView):
    @extend_schema(operation_id="list_panel_features", responses=dict)
    def get(self, request):
        """Available route templates. VM permissions and host availability are checked on use."""
        allowed = USER | ADMIN if request.user.is_superuser else USER
        return Response({"features": list(catalog(get_resolver().url_patterns, allowed))})


def form_data(payload):
    if isinstance(payload, QueryDict):
        return payload
    if not isinstance(payload, dict):
        raise ValidationError("Expected an object.")
    fields = QueryDict(mutable=True)
    for name, value in payload.items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, (list, dict)):
                raise ValidationError("Only scalar fields and lists of scalars are accepted.")
            if item is not None and item is not False:
                fields.appendlist(name, "on" if item is True else str(item))
    return fields


def text(node):
    return " ".join(node.text_content().split())


def screen(content):
    """Project the panel's form controls and table cells to data. Never forward scripts or CSRF tokens."""
    doc = html.fromstring(content.decode("utf-8"))
    main = doc.get_element_by_id("main", doc)
    for node in main.xpath(".//script|.//style|.//noscript"):
        node.drop_tree()
    forms = []
    for form in main.xpath(".//form"):
        fields = []
        for field in form.xpath(".//input[@name]|.//select[@name]|.//textarea[@name]|.//button[@name]"):
            name = field.get("name")
            if name == "csrfmiddlewaretoken":
                continue
            kind = field.get("type", field.tag)
            entry = {"name": name, "type": kind, "required": "required" in field.attrib,
                     "disabled": "disabled" in field.attrib}
            if kind != "password" and not any(k in name.lower() for k in ("pass", "secret", "token", "private")):
                entry["value"] = field.text if field.tag == "textarea" else field.get("value", "")
                if kind in ("checkbox", "radio"):
                    entry["checked"] = "checked" in field.attrib
                if field.tag == "select":
                    entry["options"] = [{"value": opt.get("value", text(opt)), "label": text(opt),
                                         "selected": "selected" in opt.attrib} for opt in field.xpath(".//option")]
            fields.append(entry)
        forms.append({"method": form.get("method", "get").upper(), "action": form.get("action", ""), "fields": fields})
    tables = [[[text(cell) for cell in row.xpath("./th|./td")] for row in table.xpath(".//tr")]
              for table in main.xpath(".//table")]
    errors = [text(el) for el in main.xpath('.//*[contains(@class,"invalid-feedback") or contains(@class,"errorlist")]')
              if text(el)]
    return {"forms": forms, "tables": tables, "errors": errors}


@method_decorator(sensitive_post_parameters(), name="dispatch")
class Feature(ClientView):
    @extend_schema(responses=dict)
    def get(self, request, route):
        """Read a catalog route. JSON, file downloads and images retain their original format."""
        return self.call(request, route)

    @extend_schema(request=dict, responses=dict)
    def post(self, request, route):
        """Submit a catalog form with panel field names. Lists encode repeated fields."""
        return self.call(request, route)

    def call(self, request, route):
        if route.startswith(("/", "api/")) or "\\" in route or {"..", "."}.intersection(route.split("/")):
            raise Http404
        match = resolve("/" + route)
        if match.view_name not in USER and not (request.user.is_superuser and match.view_name in ADMIN):
            raise Http404
        fields = form_data(request.data) if request.method == "POST" else QueryDict()
        panel = copy(request._request)
        panel.path = panel.path_info = "/" + route
        panel.resolver_match = match
        panel.META = panel.META.copy()
        panel.META.pop("HTTP_REFERER", None)
        panel.META.pop("HTTP_AUTHORIZATION", None)
        panel.META.pop("HTTP_COOKIE", None)
        panel.session = {}
        panel._messages = FallbackStorage(panel)
        panel.COOKIES = {}
        panel.POST = fields
        result = match.func(panel, *match.args, **match.kwargs)
        if result.status_code >= 400:
            if result["Content-Type"].startswith("application/json"):
                return result
            return Response({"detail": result.reason_phrase}, status=result.status_code)
        if result.streaming or result.has_header("Content-Disposition") or result["Content-Type"].startswith(
                ("application/json", "image/png")):
            return result
        notices = list(messages.get_messages(panel))
        jobs = [row["id"] for row in panel.session.get("operations_shown", [])]
        jobs.extend(panel.session.get("last_bulk", {}).get("ids", []))
        data = {"messages": [{"level": n.level_tag, "text": str(n)} for n in notices], "jobs": jobs}
        if result.status_code == 200 and result.content:
            if result["Content-Type"].startswith("text/html"):
                data.update(screen(result.content))
            else:
                data["text"] = result.content.decode(result.charset)
        failed = data.get("errors") or any(n.level >= messages.ERROR for n in notices)
        return Response(data, status=202 if jobs else 400 if failed else 200)
