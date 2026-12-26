# Modified for Molnheim.
from contextlib import contextmanager
from datetime import timedelta

from accounts.lockout import client_ip, locked_usernames
from accounts.rights import CATALOG, RIGHT_NAMES, create_places, manages, sees_all, sources, visible_vms, vm_rights
from accounts.models import GroupQuota, Instance, Role, UserAttributes, UserInstance
from appsettings.settings import app_settings, switched_on
from computes.utils import lock_ownership, users_lock
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.models import Group, Permission, User
from accounts.sessions import end_sessions, forget_ways_in
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef, ProtectedError, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_post_parameters
from computes.models import Cluster, Tag
from instances.models import InstanceTombstone
from instances.report import workbook
from logs.audit import audit, changed_fields, snapshot
from molnheim.proxies import unnamed
from logs.models import Logs
from operations import claims
from operations.utils import busy_message
from vrtManager import util
from vmbackups.models import Backup, BackupPolicy

from . import forms
from .decorators import needs, superuser_only
from .installation import installation


def form_seen(*snapshots):
    """The fingerprint of what an edit form shows (snapshot()s), which it sends
    back: a form opened before another administrator's change would undo it.
    A password or a login of the user is no change of the form."""
    shown = [sorted((key, sorted(value) if isinstance(value, frozenset) else value)
                    for key, value in snap.items() if key not in ("password", "last_login")) for snap in snapshots]
    return util.digest(repr(shown))


STALE = _("%(name)s was changed meanwhile: here it is as it is now; make your change again")


def group_snapshot(group):
    """snapshot() of a group with its members, which are a reverse relation snapshot() does not see."""
    snap = snapshot(group) | {"users": frozenset(group.user_set.values_list("pk", flat=True)),
                              "roles": frozenset(group.roles.values_list("pk", flat=True)), "inventory": forms.inventory_value(group),
                              "quota": GroupQuota.objects.filter(group=group).values_list(*forms.GroupQuotaForm.units).first()}
    del snap["permissions"]  # they follow the roles
    return snap


@superuser_only
def role_list(request):
    roles = list(Role.objects.order_by("name").prefetch_related("permissions__content_type", "groups"))
    for role in roles:
        role.permission_names = forms.permission_names(role)
    return render(request, "admin/role_list.html", {"roles": roles})


@superuser_only
def role_create(request):
    form = forms.RoleForm(request.POST or None)
    if form.is_valid():
        with audit(request, None, f"Role {form.cleaned_data['name']}", "add"), transaction.atomic():
            form.save()
        return redirect("admin:role_list")
    return render(request, "admin/role_form.html", {"form": form, "otp_enabled": switched_on("TWO_FACTOR"), "title": _("Create role")})


@superuser_only
def role_update(request, pk):
    role = get_object_or_404(Role, pk=pk)
    form = forms.RoleForm(instance=role)
    if request.method == "POST":
        try:
            # as group_update
            with audit(request, None, f"Role {role.name}", "change") as entry, users_lock():
                role = Role.objects.get(pk=pk)
                before = snapshot(role)
                if request.POST.get("seen") != form_seen(before):
                    raise Stale("changed since the form was shown")
                form = forms.RoleForm(request.POST, instance=role)
                entry.skip = not form.is_valid()
                if form.is_valid():
                    form.save()
                    fields = changed_fields(before, snapshot(role))
                    entry.action = "change " + ", ".join(fields)
                    entry.skip = not fields
        except Stale:
            messages.error(request, STALE % {"name": role.name})
            return redirect(request.get_full_path())
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
            return redirect(request.get_full_path())
        if form.is_valid():
            return redirect("admin:role_list")
    return render(request, "admin/role_form.html", {
        "form": form, "role": role, "otp_enabled": switched_on("TWO_FACTOR"), "seen": form_seen(snapshot(Role.objects.get(pk=pk))), "title": _("Update role")})


@superuser_only
def role_delete(request, pk):
    role = get_object_or_404(Role, pk=pk)
    if request.method == "POST":
        with audit(request, None, f"Role {role.name}", "delete"), transaction.atomic():
            deleted, _rows = role.delete()
        if deleted:
            messages.success(request, _("Role %(role)s deleted") % {"role": role.name})
        return redirect("admin:role_list")
    return render(request, "common/confirm_delete.html", {
        "object": role, "consequence": _("The members of its groups lose the permissions it gave them. "
                                         "Rights already given on single VMs stay.")})


@superuser_only
def group_list(request):
    groups = Group.objects.annotate(members=Count("user")).order_by("name").select_related("inventory").prefetch_related(
        "roles", "inventory__clusters", "inventory__instances")
    clusters = Cluster.objects.in_bulk()
    for group in groups:
        if inventory := getattr(group, "inventory", None):
            vms = [vm.name for vm in inventory.instances.all()]
            group.inventory_names = [
                *(f"{org} / {site}" if org else site for org, site in inventory.sites),
                *map(str, inventory.clusters.all()),
                *(f"{clusters[pk].name}: {path}" for pk, path in inventory.vm_groups if pk in clusters),
                *vms[:5], *(["…"] if len(vms) > 5 else [])]
    return render(
        request,
        "admin/group_list.html",
        {
            "groups": groups,
        },
    )


@superuser_only
def group_create(request):
    form, quota_form = forms.GroupForm(request.POST or None), forms.GroupQuotaForm(request.POST or None)
    if form.is_valid() and quota_form.is_valid():
        with audit(request, None, f"Group {form.cleaned_data['name']}", "add"), transaction.atomic():
            quota_form.save_for(form.save())
        return redirect("admin:group_list")

    return render(
        request,
        "admin/group_form.html",
        {
            "form": form, "attributes_form": quota_form,
            "title": _("Create group"),
        },
    )


@superuser_only
def group_update(request, pk):
    group = get_object_or_404(Group, pk=pk)
    subject = f"Group {group.name}"
    if request.method == "POST":
        try:
            # as user_update: read, checked and saved while no other change of the users runs
            with audit(request, None, subject, "change") as entry, users_lock():
                group = Group.objects.get(pk=pk)
                before = group_snapshot(group)
                if request.POST.get("seen") != form_seen(before):
                    raise Stale("changed since the form was shown")
                form = forms.GroupForm(request.POST, instance=group)
                quota_form = forms.GroupQuotaForm(request.POST, instance=GroupQuota.objects.filter(group=group).first())
                valid = form.is_valid() & quota_form.is_valid()
                entry.skip = not valid
                if valid:
                    form.save()
                    quota_form.save_for(group)
                    fields = changed_fields(before, group_snapshot(group))
                    entry.action = "change " + ", ".join(fields)
                    entry.skip = not fields
        except Stale:
            messages.error(request, STALE % {"name": group.name})
            return redirect(request.get_full_path())
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
            return redirect(request.get_full_path())
        if valid:
            return redirect("admin:group_list")
    else:
        form = forms.GroupForm(instance=group)
        quota_form = forms.GroupQuotaForm(instance=GroupQuota.objects.filter(group=group).first())

    return render(
        request,
        "admin/group_form.html",
        {
            "form": form, "attributes_form": quota_form,
            "group": group,
            "seen": form_seen(group_snapshot(group)),
            "title": _("Update group"),
        },
    )


@superuser_only
def group_delete(request, pk):
    group = get_object_or_404(Group, pk=pk)
    if request.method == "POST":
        with audit(request, None, f"Group {group.name}", "delete"):
            deleted, _rows = group.delete()
        if deleted:  # not by another request just before
            messages.success(request, _("Group %(group)s deleted") % {"group": group.name})
        return redirect("admin:group_list")

    return render(
        request,
        "common/confirm_delete.html",
        {"object": group, "consequence": _("Its members stay but lose the permissions it gave them.")},
    )


# an administrator who blocks, deletes or demotes their own account is out of
# these pages at once, and may have been the last one
OWN_ACCOUNT = _("You cannot block, delete or demote your own account")
NO_SUPERUSER = _("This would leave no active superuser")


def managed_user(request, pk):
    """The user to change: one a user manager may (accounts.rights.manages), any for a superuser."""
    user = get_object_or_404(User, pk=pk)
    if not manages(request.user, user):
        raise PermissionDenied
    return user


class NoSuperuser(Exception):
    pass


@contextmanager
def users_change():
    """A change of the panel's users, saved only if an active superuser is
    left: two administrators blocking or demoting each other at once would
    each leave the other, and then none. One change at a time (users_lock)."""
    with users_lock():
        yield
        if not User.objects.filter(is_superuser=True, is_active=True).exists():
            raise NoSuperuser("no active superuser would be left")


def refused(request, err):
    """The message of a users_change() that was not made."""
    messages.error(request, NO_SUPERUSER if isinstance(err, NoSuperuser) else busy_message(err, request.user))


@needs("manage_users")
def user_list(request):
    # API tokens that still work: an expired one is deleted only at the user's next create
    live = Q(auth_token_set__expiry__isnull=True) | Q(auth_token_set__expiry__gt=timezone.now())
    # the clone permission, given to the user or to a group of the user: one
    # query for the list, not a has_perm (two queries) a user
    clone = Permission.objects.filter(content_type__app_label="instances", codename="clone_instances")
    users = User.objects.annotate(
        api_tokens=Count("auth_token_set", filter=live),
        can_clone=Exists(clone.filter(Q(user=OuterRef("pk")) | Q(group__user=OuterRef("pk")))),
    ).order_by("username").select_related("userattributes").prefetch_related("groups__inventory", "groups__permissions__content_type", "user_permissions__content_type")
    users = list(users)
    for user in users:
        user.managed = manages(request.user, user)
    return render(
        request,
        "admin/user_list.html",
        {
            "users": users,
            "locked": locked_usernames(),
            "title": _("Users"),
        },
    )


def ends_later(user_form, attributes_form):
    """Whether the last day the forms give the user is not past; a superuser and a blocked user take any."""
    day = attributes_form.cleaned_data.get("expires_on")
    if day and day < timezone.localdate() and user_form.cleaned_data["is_active"] and not user_form.instance.is_superuser:
        attributes_form.add_error("expires_on", _("This day has passed: choose a later one, or none."))
        return False
    return True


@sensitive_post_parameters()
@needs("manage_users")
def user_create(request):
    user_form = forms.UserCreateForm(request.POST or None, manager=request.user)
    attributes_form = forms.UserAttributesForm(request.POST or None)
    if user_form.is_valid() and attributes_form.is_valid() and ends_later(user_form, attributes_form):
        # the form's checks again (its e-mail address one user's, the default VMs' one owner), with the inserts
        try:
            with audit(request, None, f"User {user_form.cleaned_data['username']}", "add") as entry, users_lock():
                lock_ownership()
                user_form.full_clean()
                entry.skip = not user_form.is_valid()
                if user_form.is_valid():
                    user = user_form.save()
                    attributes = attributes_form.save(commit=False)
                    attributes.user = user
                    attributes.save()
                    UserInstance.objects.bulk_create(UserInstance(user=user, instance=instance)
                                                     for instance in user_form.default_instances)
        except claims.Busy as busy:  # the form again, with what was entered
            user_form.add_error(None, busy_message(busy, request.user))
        if user_form.is_valid():
            return redirect("admin:user_list")

    return render(
        request,
        "admin/user_form.html",
        {
            "user_form": user_form,
            "attributes_form": attributes_form,
            "title": _("Create user"),
        },
    )


class Stale(Exception):
    pass


def user_edit_forms(request, pk):
    """The user and quota forms of user pk as saved now, bound to the posted
    values, and the fingerprint and snapshots of what they hold."""
    user = managed_user(request, pk)  # as saved now: they may have been given more meanwhile
    attributes, _created = UserAttributes.objects.get_or_create(user=user)
    before = (snapshot(user), snapshot(attributes))
    data = request.POST if request.method == "POST" else None
    return (forms.UserForm(data, instance=user, manager=request.user), forms.UserAttributesForm(data, instance=attributes),
            form_seen(*before), before)


@sensitive_post_parameters()
@needs("manage_users")
def user_update(request, pk):
    user = managed_user(request, pk)
    subject = f"User {user.username}"
    valid = False
    if request.method == "POST":
        try:
            # read, checked and saved while no other change of the users runs: a change
            # saved since this form was shown is not undone, and its checks see what is saved
            with audit(request, None, subject, "change") as entry, users_change():
                user_form, attributes_form, seen, (before, before_attributes) = user_edit_forms(request, pk)
                if request.POST.get("seen") != seen:
                    raise Stale("changed since the form was shown")
                valid = user_form.is_valid() and attributes_form.is_valid() and ends_later(user_form, attributes_form)
                if valid and user == request.user and not (user_form.cleaned_data["is_active"]
                                                           and user_form.instance.is_superuser):
                    user_form.add_error(None, OWN_ACCOUNT)
                    valid = False
                entry.skip = not valid
                if valid:
                    user = user_form.save()
                    attributes = attributes_form.save()
                    if not user.is_active:  # as user_block
                        forget_ways_in(user, user.has_usable_password())
                        end_sessions(user)
                    fields = set(changed_fields(before, snapshot(user))) | set(changed_fields(before_attributes, snapshot(attributes)))
                    fields = sorted(fields - {"password", "last_login"})
                    entry.action = "change " + ", ".join(fields)
                    entry.skip = not fields
        except Stale:
            messages.error(request, STALE % {"name": user.username})
            return redirect(request.get_full_path())
        except (NoSuperuser, claims.Busy) as err:
            refused(request, err)
            return redirect(request.get_full_path())
    else:
        user_form, attributes_form, seen, _before = user_edit_forms(request, pk)
    if valid:
        next_url = request.GET.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            url=next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(next_url)
        return redirect("admin:user_list")

    return render(
        request,
        "admin/user_form.html",
        {
            "user_form": user_form,
            "attributes_form": attributes_form,
            "edited_user": user,
            "seen": seen,
            "title": _("Update user"),
        },
    )


@sensitive_post_parameters()
@needs("manage_users")
def user_update_password(request, pk):
    user = managed_user(request, pk)
    if request.method == "POST":
        form = forms.AdminPasswordForm(user, request.POST)
        valid = form.is_valid()
        if valid and user == request.user and not form.cleaned_data["set_usable_password"]:
            form.add_error(None, OWN_ACCOUNT)
            valid = False
        if valid:
            with audit(request, None, f"User {user.username}", "set password"), transaction.atomic():
                had = User.objects.get(pk=user.pk).has_usable_password()
                user = form.save()
                UserAttributes.objects.update_or_create(
                    user=user, defaults={"must_change_password": form.cleaned_data["must_change_password"]})
                # a reset closes a taken-over account: its tokens and passkeys would outlive the old password
                forget_ways_in(user, had and user.has_usable_password())
            update_session_auth_hash(request, user)  # Important!
            messages.success(
                request, _("Password changed for %(user)s") % {"user": user.username}
            )
            return redirect("admin:user_list")
    else:
        form = forms.AdminPasswordForm(user)

    return render(request, "admin/user_password_form.html", {"form": form, "edited_user": user})


@needs("manage_users")
def user_delete(request, pk):
    user = managed_user(request, pk)
    if user == request.user:
        messages.error(request, OWN_ACCOUNT)
        return redirect("admin:user_list")
    if request.method == "POST":
        try:
            with audit(request, None, f"User {user.username}", "delete"), users_change():
                deleted, _rows = user.delete()
            if deleted:  # not by another request just before
                messages.success(request, _("User %(user)s deleted") % {"user": user.username})
        except (NoSuperuser, claims.Busy) as err:
            refused(request, err)
        return redirect("admin:user_list")

    return render(
        request,
        "common/confirm_delete.html",
        {"object": user,
         "consequence": _("Their access to VMs, SSH keys and settings go; the VMs themselves stay.")},
    )


@needs("manage_users")
def user_access(request, pk):
    """What the user may do: their rights on each VM they see and where each comes from, where they
    may make VMs, and the panel permissions."""
    user = managed_user(request, pk) if not request.user.is_superuser else get_object_or_404(User, pk=pk)
    vms = Paginator(visible_vms(user).select_related("compute").order_by("name"), 100).get_page(request.GET.get("page"))
    names = {right: name for right, name in RIGHT_NAMES}
    rows = []
    for vm in vms:
        rights = vm_rights(user, vm) or frozenset()
        rows.append((vm, [name for right, name in RIGHT_NAMES if right in rights],
                     [(source, [names[right] for right, _name in RIGHT_NAMES if right in given and right in rights],
                       [names[right] for right, _name in RIGHT_NAMES if right in given and right not in rights])
                      for source, given in sources(user, vm)]))
    groups = list(user.groups.order_by("name").prefetch_related("permissions__content_type"))
    own = {(p.content_type.app_label, p.codename) for p in user.user_permissions.select_related("content_type")}
    held = [(group.name, {(p.content_type.app_label, p.codename) for p in group.permissions.all()}) for group in groups]
    panel = []
    for _section, permissions in CATALOG[1:]:
        for app, codename, name, _text in permissions:
            origin = [group for group, codes in held if (app, codename) in codes] + (
                [_("Extra permissions")] if (app, codename) in own else [])
            if user.is_superuser or origin:
                panel.append((name, [_("Superuser")] if user.is_superuser else origin))
    return render(request, "admin/user_access.html", {
        "shown": user, "vms": vms, "rows": rows, "panel": panel, "sees_all": sees_all(user),
        "places": [f"{host.name} · {path}" if path else host.name for host, path in create_places(user)] if not user.is_superuser else [],
        "title": _("Access of %(user)s") % {"user": user.username}})


@require_POST
@needs("manage_users")
def user_block(request, pk):
    user: User = managed_user(request, pk)
    if user == request.user:
        messages.error(request, OWN_ACCOUNT)
        return redirect("admin:user_list")
    try:
        with audit(request, None, f"User {user.username}", "block") as entry, users_change():
            entry.skip = not user.is_active  # already blocked
            user.is_active = False
            user.save(update_fields=["is_active"])  # not the rest as read before the lock
            # an unblock must not let in again someone who took the account over
            forget_ways_in(user, user.has_usable_password())
            end_sessions(user)
        messages.success(request, _("%(user)s is blocked: signed out, API tokens and passkeys deleted") % {"user": user.username})
    except (NoSuperuser, claims.Busy) as err:
        refused(request, err)
    return redirect("admin:user_list")


@require_POST
@needs("manage_users")
def user_unblock(request, pk):
    user: User = managed_user(request, pk)
    try:
        with audit(request, None, f"User {user.username}", "unblock") as entry, users_lock():
            entry.skip = user.is_active  # not blocked
            user.is_active = True
            user.save(update_fields=["is_active"])
            # one whose last day passed would be blocked again at once
            ended = UserAttributes.objects.filter(user=user, expires_on__lt=timezone.localdate()).update(expires_on=None)
            if ended:
                entry.action += ", access ends never"
        messages.success(request, _("%(user)s may sign in again") % {"user": user.username})
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    return redirect("admin:user_list")


# rows in one Logs download: the workbook is built in memory
EXPORT_ROWS = 100000


def _logs(request):
    """The Logs rows the search and the failed-only box choose, newest first,
    and the query that chooses them again."""
    rows = Logs.objects.order_by("-date", "-id")
    text = request.GET.get("q", "").strip()
    failed = bool(request.GET.get("failed"))
    if text:
        rows = rows.filter(Q(user__icontains=text) | Q(host__icontains=text) | Q(instance__icontains=text)
                           | Q(instance_uuid__icontains=text) | Q(message__icontains=text) | Q(ip__icontains=text))
    if failed:
        rows = rows.filter(success=False)
    query = urlencode([(key, value) for key, value in (("q", text), ("failed", "1" if failed else "")) if value])
    return rows, text, failed, query


def _result(success):
    return _("Unknown") if success is None else _("Done") if success else _("Failed")


@needs("read_logs")
def logs(request):
    rows, text, failed, query = _logs(request)
    logs = Paginator(rows, int(app_settings.LOGS_PER_PAGE)).get_page(request.GET.get("page"))
    # a VM's rows link to it while it is in the panel
    vms = dict(Instance.objects.filter(uuid__in={log.instance_uuid for log in logs if log.instance_uuid})
               .values_list("uuid", "pk"))
    for log in logs:
        log.vm_pk = vms.get(log.instance_uuid)
    return render(request, "admin/logs.html", {"logs": logs, "q": text, "failed": failed, "query": query,
                                               "time_zone": timezone.get_current_timezone_name()})


@needs("read_logs")
def logs_export(request):
    """The rows the Logs page shows for the same search, every page of them,
    as an Excel workbook."""
    rows, text, failed, _query = _logs(request)
    zone = timezone.get_current_timezone_name()
    header = [f"Date ({zone})", "User", "Host", "VM", "VM UUID", "Message", "Result", "IP"]
    # tuples, not model objects: up to EXPORT_ROWS of them are held at once
    logs = list(rows.values_list("date", "user", "host", "instance", "instance_uuid", "message", "success", "ip")
                [:EXPORT_ROWS + 1])
    data = [[timezone.localtime(date).strftime("%Y-%m-%d %H:%M:%S"), user, host, instance, uuid, message,
             str(_result(success)), ip or ""]
            for date, user, host, instance, uuid, message, success, ip in logs[:EXPORT_ROWS]]
    notes = [f"Search: {text}" if text else "Search: none", "Failed only" if failed else "All results",
             f"Rows: {len(data)}", f"Times in {zone}"]
    if len(logs) > EXPORT_ROWS:
        notes.append(f"Only the newest {EXPORT_ROWS} rows: narrow the search for the others")
    response = HttpResponse(workbook("Logs", header, data, "About", notes),
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    name = f"molnheim-logs-{timezone.localtime():%Y%m%d-%H%M%S}.xlsx"
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


@superuser_only
def tombstone_list(request):
    """The owners kept for VMs that vanished from their compute, in case the
    same UUID comes back."""
    if not getattr(settings, "REMOVED_VM_PAGES", False):
        raise Http404
    tombstones = list(InstanceTombstone.objects.order_by("-removed"))
    ids = {owner["user"] for tombstone in tombstones for owner in tombstone.owners}
    names = dict(User.objects.filter(id__in=ids).values_list("id", "username"))
    retention = timedelta(days=getattr(settings, "INSTANCE_OWNERSHIP_RETENTION_DAYS", 30))
    # what would come back (computes.utils._restore): schedules that choose their VMs one by one, backups unlinked
    policies = dict(BackupPolicy.objects.filter(pk__in={pk for t in tombstones for pk in t.policies}, compute=None,
                                                tag=None).values_list("pk", "name"))
    backups = set(Backup.objects.filter(pk__in={pk for t in tombstones for pk in t.backups}, instance=None)
                  .values_list("pk", flat=True))
    for tombstone in tombstones:
        tombstone.owner_names = [names.get(owner["user"], _("deleted user")) for owner in tombstone.owners]
        tombstone.policy_names = sorted(policies[pk] for pk in tombstone.policies if pk in policies)
        tombstone.backup_count = len(backups.intersection(tombstone.backups))
        tombstone.expires = tombstone.removed + retention
    return render(request, "admin/tombstone_list.html", {"tombstones": tombstones})


@superuser_only
def tombstone_delete(request, pk):
    if not getattr(settings, "REMOVED_VM_PAGES", False):
        raise Http404
    tombstone = get_object_or_404(InstanceTombstone, pk=pk)
    if request.method == "POST":
        with audit(request, tombstone.host or None, f"Removed VM {tombstone.name} ({tombstone.uuid})", "delete",
                   instance=tombstone.name, uuid=tombstone.uuid):
            tombstone.delete()
        messages.success(request, _("Removed VM %(name)s deleted") % {"name": tombstone.name})
        return redirect("admin:tombstone_list")

    return render(
        request,
        "common/confirm_delete.html",
        {"object": tombstone,
         "consequence": _("Its owners, tags, protection and schedules no longer come back if its UUID shows up again, nor are its backups linked to it again.")},
    )



@needs("manage_tags")
def tag_list(request):
    """The tags of VMs and hosts, with how many of each have them."""
    # in name order: a query that counts leaves the model's ordering out
    tags = Tag.objects.annotate(vm_count=Count("instances", distinct=True),
                                host_count=Count("computes", distinct=True)).order_by("name")
    return render(request, "admin/tag_list.html", {"tags": list(tags)})


def _retag_removed_vms(old, new):
    """The removed VMs' kept tag old named new, or dropped with None: a name
    made again later must not go to them. Under the ownership lock (computes.utils.forget)."""
    for tombstone in InstanceTombstone.objects.all():
        if old in tombstone.tags:
            if new:
                tombstone.tags = [new if name == old else name for name in tombstone.tags]
            else:
                tombstone.tags = [name for name in tombstone.tags if name != old]
            if tombstone.keeps_anything():
                tombstone.save(update_fields=["tags"])
            else:  # kept only for the tag (computes.utils._bury)
                tombstone.delete()


@needs("manage_tags")
def tag_update(request, pk):
    tag = get_object_or_404(Tag, pk=pk)
    old = tag.name
    form = forms.TagForm(request.POST or None, instance=tag)
    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["name"] == old:
            return redirect("admin:tag_list")
        try:
            with audit(request, None, f"Tag {old}", f"rename to {form.cleaned_data['name']}"), transaction.atomic():
                lock_ownership()
                current = get_object_or_404(Tag, pk=pk).name  # another rename or a delete may have come first
                form.save()
                _retag_removed_vms(current, tag.name)
        except IntegrityError:  # the name was given to another tag meanwhile
            form.add_error("name", form.fields["name"].error_messages["unique"])
        else:
            messages.success(request, _("Tag %(old)s renamed to %(tag)s") % {"old": current, "tag": tag.name})
            return redirect("admin:tag_list")
    return render(request, "common/form.html", {"form": form, "title": _("Rename tag %(tag)s") % {"tag": old}})


def _refuse_used(request, schedules):
    """Tells that the tag cannot go while schedules choose their VMs by it (models.PROTECT)."""
    messages.error(request, ngettext("%(schedules)s chooses its VMs by this tag: change it first",
                                     "%(schedules)s choose their VMs by this tag: change them first",
                                     len(schedules)) % {"schedules": ", ".join(schedules)})
    return redirect("admin:tag_list")


@needs("manage_tags")
def tag_delete(request, pk):
    tag = get_object_or_404(Tag, pk=pk)
    if request.method == "POST":
        try:
            with audit(request, None, f"Tag {tag.name}", "delete"), transaction.atomic():
                lock_ownership()
                tag = get_object_or_404(Tag, pk=pk)  # its name now: another rename may have come first
                tag.delete()
                _retag_removed_vms(tag.name, None)
        except ProtectedError as err:  # a schedule backs up its VMs, also one saved since the page was shown
            return _refuse_used(request, sorted(policy.name for policy in err.protected_objects))
        messages.success(request, _("Tag %(tag)s deleted") % {"tag": tag.name})
        return redirect("admin:tag_list")
    schedules = list(tag.backup_policies.values_list("name", flat=True))
    if schedules:
        return _refuse_used(request, schedules)
    vms, hosts = tag.instances.count(), tag.computes.count()
    return render(request, "common/confirm_delete.html", {
        "object": tag,
        "consequence": _("It is taken off %(vms)s and %(hosts)s.") % {
            "vms": ngettext("%(count)s VM", "%(count)s VMs", vms) % {"count": vms},
            "hosts": ngettext("%(count)s host", "%(count)s hosts", hosts) % {"count": hosts}},
    })


@needs("view_health")
def system_health(request):
    """Diagnostics deliberately exclude settings, names, addresses and job payloads."""
    import django
    from molnheim.build_info import VERSION, REVISION
    from shutil import disk_usage
    from django.db import connection
    from django.http import JsonResponse
    from operations.jobs import action_of
    from operations.models import Operation, last_seen, worker_gone

    now = timezone.now()
    seen = last_seen()
    jobs = Operation.visible_to(request.user)
    counts = jobs.aggregate(
        active=Count("pk", filter=Q(state__in=Operation.ACTIVE)),
        failed=Count("pk", filter=Q(state=Operation.FAILED, resolution="", finished_at__gte=now - timedelta(days=1))),
        unresolved=Count("pk", filter=Q(state=Operation.UNCERTAIN, resolved_at__isnull=True)),
    )
    storage = {}
    for folder in ("data", "config", "runtime-logs", "backups"):
        try:
            disk = disk_usage(settings.BASE_DIR / folder)
            storage[folder] = {"free": disk.free, "total": disk.total}
        except OSError:
            storage[folder] = None
    report = {
        "storage": storage, "version": VERSION, "commit": REVISION,
        "checked_at": now, "django": django.get_version(), "database": connection.vendor,
        "worker_online": not worker_gone(seen), "worker_seen": seen, "jobs": counts,
    }
    if request.GET.get("download") == "json":
        response = JsonResponse(report, json_dumps_params={"indent": 2})
        response["Content-Disposition"] = 'attachment; filename="molnheim-health.json"'
    else:
        from computes.diagnostics import identity
        from computes.models import Compute
        from computes.from_env import CONN_SSH

        keys = {}
        ssh_hosts = []
        for host in Compute.objects.filter(type=CONN_SSH).order_by("name"):
            if host.hostname not in keys:
                keys[host.hostname] = identity(host.hostname)
            ssh_hosts.append((host, keys[host.hostname]))
        recent = list(jobs.order_by("-created_at")[:6])
        for job in recent:
            job.action = _(action_of(job))
        response = render(request, "admin/health.html", {
            "ssh_hosts": ssh_hosts, "address": client_ip(request), "proxy": unnamed(request),
            **report, "installation": installation(settings.BASE_DIR), "recent": recent,
            "events": Logs.objects.order_by("-date")[:6],
        })
    response["Cache-Control"] = "private, no-store"
    return response
