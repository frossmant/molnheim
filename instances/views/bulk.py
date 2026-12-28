# Modified for Molnheim.
from accounts.models import UserInstance
from admin.decorators import superuser_only
from computes import focus, pool, spare
from computes.forms import TagsForm
from computes.models import Tag
from computes.utils import lock_ownership
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponseRedirect
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from libvirt import libvirtError
from logs.audit import audit_vm
from operations import claims, jobs
from operations.jobs import KEY_RE
from operations.utils import busy_message
from molnheim.middleware import error_text
from vrtManager import util
from vrtManager.instance import check_snapshot_name
from instances.models import Instance
from . import BULK_MAX, _visible_name, _visible_vms, owner_flags


def _back_to_list(request):
    """The VM list the bulk form was sent from (its next field): the VM list or a host's Instances page."""
    url = request.POST.get("next", "")
    # a path of this site; not "?page=2", which is the bulk view's own address, nor redirect()'s view names
    if url.startswith("/") and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
        return HttpResponseRedirect(url)
    return redirect("instances:index")


def _chosen_vms(request):
    """The VMs chosen on the VM list (its bulk form's boxes), as ids, each once."""
    return list(dict.fromkeys(int(pk) for pk in request.POST.getlist("vm") if pk.isascii() and pk.isdigit() and len(pk) <= 10))


@require_POST
@superuser_only
@transaction.atomic
def bulk_group(request):
    ids = _chosen_vms(request)
    name = request.POST.get("vm_group", "").strip()
    if request.POST.get("action") == "group_clear":
        name = ""
    elif request.POST.get("action") != "group_set" or not name or len(name) > 80 or not name.isprintable():
        messages.error(request, _("Choose a VM group"))
        return _back_to_list(request)
    if not 0 < len(ids) <= BULK_MAX:
        messages.error(request, _("Choose at most %(count)s VMs at once") % {"count": BULK_MAX})
        return _back_to_list(request)
    lock_ownership()
    vms = list(Instance.objects.select_for_update().filter(pk__in=ids, is_template=False).order_by("pk"))
    if len(vms) != len(ids) or (name and len({(v.compute.site_name, v.compute.customer, v.compute.cluster) for v in vms}) != 1):
        messages.error(request, _("Select VMs in one cluster."))
        return _back_to_list(request)
    with pool.sharing(vms), spare.keeping_rules(vms):
        for vm in vms:
            if vm.vm_group != name:
                with audit_vm(request, vm, f"group {name}" if name else "clear group"):
                    vm.vm_group = name
                    vm.save(update_fields=["vm_group"])
    messages.success(request, _("VM group updated"))
    return _back_to_list(request)


@require_POST
@superuser_only
def bulk_tag(request):
    """Adds a tag to, or removes it from, the VMs chosen on the VM list, as each VM's Settings tab
    does: a log row for each VM changed, not while the VM's tags are kept or given back (forget)
    nor while a tag is renamed or deleted (the tag checked under the same lock)."""
    action, vms = request.POST.get("action"), _chosen_vms(request)
    if action not in ("tag_add", "tag_remove") or not vms:
        messages.error(request, _("Choose the VMs and write the tag"))
        return _back_to_list(request)
    if len(vms) > BULK_MAX:
        messages.error(request, _("Choose at most %(count)s VMs at once") % {"count": BULK_MAX})
        return _back_to_list(request)
    remove, changed = action == "tag_remove", 0
    with transaction.atomic():
        lock_ownership()
        form = TagsForm({"tags": [request.POST.get("tag", "")]})
        instances = Instance.objects.filter(pk__in=vms).select_related("compute")
        if not form.is_valid() or not form.cleaned_data["tags"] or not instances.exists():
            messages.error(request, " ".join(form.errors.get("tags", [])) or _("Choose the VMs and write the tag"))
            return _back_to_list(request)
        (name,) = form.cleaned_data["tags"]
        tag = Tag.objects.filter(name=name).first() if remove else Tag.named([name])[0]
        if tag is None:
            messages.error(request, _("There is no tag %(tag)s") % {"tag": name})
            return _back_to_list(request)
        # those it changes: with the tag to remove it from, without it to add it
        with spare.keeping_rules(instances):
            for instance in instances.filter(tags=tag) if remove else instances.exclude(tags=tag):
                with audit_vm(request, instance, f"{'untag' if remove else 'tag'} {name}"):
                    (instance.tags.remove if remove else instance.tags.add)(tag)
                changed += 1
    text = (ngettext("Tag %(tag)s removed from %(count)s VM", "Tag %(tag)s removed from %(count)s VMs", changed) if remove
            else ngettext("Tag %(tag)s added to %(count)s VM", "Tag %(tag)s added to %(count)s VMs", changed))
    messages.success(request, text % {"tag": name, "count": changed})
    return _back_to_list(request)


@require_POST
@superuser_only
def bulk_restart(request):
    """Sets the redundancy of the VMs chosen, or whether the panel moves them, on the VM list, as each VM's Settings tab does."""
    choice, ids = request.POST.get("action", "").removeprefix("restart_"), _chosen_vms(request)
    pin = {"pin_on": True, "pin_off": False}.get(choice)
    if choice not in focus.CHOICES and pin is None or not 0 < len(ids) <= BULK_MAX:
        messages.error(request, _("Choose at most %(count)s VMs at once") % {"count": BULK_MAX})
        return _back_to_list(request)
    on, vms = choice == "on", list(Instance.objects.filter(pk__in=ids, is_template=False).select_related("compute"))
    if pin is not None:
        changed = focus.pin(request, vms, pin)
        messages.success(request, ngettext("Changed for %(count)s VM", "Changed for %(count)s VMs", changed) % {"count": changed})
        return _back_to_list(request)
    alone = {host.pk for host in {vm.compute for vm in vms} if on and not focus.beside(host)}
    if names := [vm.name for vm in vms if vm.compute_id in alone]:
        messages.error(request, _("The hosts of these VMs are in no redundancy group: %(vms)s") % {"vms": ", ".join(sorted(names))})
    try:
        changed = focus.set_restart(request, [vm for vm in vms if vm.compute_id not in alone], focus.CHOICES[choice], group=request.POST.get("redundancy_group", "")[:12] if on else "")
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
        return _back_to_list(request)
    messages.success(request, ngettext("Redundancy changed for %(count)s VM", "Redundancy changed for %(count)s VMs", changed) % {"count": changed})
    return _back_to_list(request)


@require_POST
@superuser_only
@transaction.atomic
def bulk_owner(request):
    """Gives the chosen VMs to a user with a role's rights, or takes them from the user, as each VM's Access tab does. One who
    has a VM already keeps the rights there."""
    action, ids, key = request.POST.get("action"), _chosen_vms(request), request.POST.get("user_id", "")
    user = User.objects.filter(pk=key if key.isdecimal() and len(key) <= 10 else 0, is_superuser=False).first()
    if action not in ("owner_add", "owner_remove") or user is None or not ids:
        messages.error(request, _("Choose the VMs and a user"))
        return _back_to_list(request)
    if len(ids) > BULK_MAX:
        messages.error(request, _("Choose at most %(count)s VMs at once") % {"count": BULK_MAX})
        return _back_to_list(request)
    flags, changed = owner_flags(request) if action == "owner_add" else {}, 0
    lock_ownership()
    vms = Instance.objects.filter(pk__in=ids, is_template=False).select_related("compute")
    own = UserInstance.objects.filter(user=user).values("instance")
    for vm in vms.filter(pk__in=own) if action == "owner_remove" else vms.exclude(pk__in=own):
        with audit_vm(request, vm, f"{'remove' if action == 'owner_remove' else 'add'} owner {user.username}"):
            if action == "owner_remove":
                UserInstance.objects.filter(instance=vm, user=user).delete()
            else:
                UserInstance.objects.create(instance=vm, user=user, **flags)
        changed += 1
    text = (ngettext("%(count)s VM taken from %(user)s", "%(count)s VMs taken from %(user)s", changed) if action == "owner_remove"
            else ngettext("%(count)s VM given to %(user)s", "%(count)s VMs given to %(user)s", changed))
    messages.success(request, text % {"user": user.username, "count": changed})
    return _back_to_list(request)


def _queue_each(request, vms, kind, raw, refused):
    """A job of kind for each of vms (raw: its parameters, the VM given), followed on the Jobs page.
    A VM refused (refused: the words, with %(vm)s), gone or held by another job is named, if the
    user may see it; the others are queued. One key per VM: a resent form queues none twice."""
    key = request.POST.get("submission_key", "")
    seen = dict(_visible_vms(request, vms).values_list("pk", "name"))
    queued = 0
    batch = []
    for pk in vms:
        name = seen.get(pk) or _("a chosen VM")  # one the user may not see is not named
        try:
            job = jobs.submit(kind, request.user, {**raw, "instance": pk}, f"{key}-{pk}")
            batch.append(str(job.pk))
            queued += 1
        except claims.Busy as busy:
            messages.error(request, f"{name}: {busy_message(busy, request.user)}")
        except (Http404, PermissionDenied, Instance.DoesNotExist):
            messages.error(request, refused % {"vm": name})
        except (jobs.SubmissionConflict, libvirtError) as err:
            messages.error(request, f"{name}: {error_text(request, err)}")
    if not queued:
        return _back_to_list(request)
    messages.success(request, ngettext("%(count)s VM is queued; the Jobs page follows it.",
                                       "%(count)s VMs are queued; the Jobs page follows them.", queued) % {"count": queued})
    request.session["last_bulk"] = {"kind": kind, "ids": batch}
    return redirect(reverse("operations:jobs") + f"?kind={kind}")


def _bulk_refused(request, vms, text):
    """Why the VM list's bulk form cannot be taken (text when nothing fits), or None."""
    key = request.POST.get("submission_key", "")
    if not vms or not KEY_RE.fullmatch(key) or len(key) > 50:
        return text
    if len(vms) > BULK_MAX:
        return _("Choose at most %(count)s VMs at once") % {"count": BULK_MAX}
    return None


@require_POST
def bulk_power(request):
    """Starts, shuts down or forces off the VMs chosen on the VM list: a job each
    (instances.jobs.POWER), as their pages' buttons do."""
    from instances.jobs import POWER  # instances.jobs imports this module

    action, vms = request.POST.get("action", ""), _chosen_vms(request)
    refusal = _bulk_refused(request, vms, _("Choose the VMs you may power, and Start, Shut down or Force off"))
    if action not in POWER or refusal:
        messages.error(request, refusal or _("Choose the VMs you may power, and Start, Shut down or Force off"))
        return _back_to_list(request)
    return _queue_each(request, vms, POWER[action], {}, _("%(vm)s: you may not power it now"))


@require_POST
def bulk_snapshot(request):
    """An external snapshot, of one name and without memory, of each VM chosen on the VM list: a
    snapshot.create job each, as on its Snapshots tab, which has the other choices."""
    name, vms = request.POST.get("snapshot_name", "").strip(), _chosen_vms(request)
    refusal = _bulk_refused(request, vms, _("Choose the VMs and write the snapshot's name"))
    if not name or refusal:
        messages.error(request, refusal or _("Choose the VMs and write the snapshot's name"))
        return _back_to_list(request)
    try:
        check_snapshot_name(name)
    except util.OperationError as err:
        messages.error(request, error_text(request, err))
        return _back_to_list(request)
    # a template's page has no snapshot controls: none is taken here either
    # of the VMs the user sees: one they do not see is refused as any other they may not snapshot
    templates = set(_visible_vms(request, vms).filter(is_template=True).values_list("pk", flat=True))
    for pk in templates:
        messages.error(request, _("%(vm)s: a template's snapshots are not taken here") % {"vm": _visible_name(request, pk)})
    if templates and not set(vms) - templates:
        return _back_to_list(request)
    return _queue_each(request, [pk for pk in vms if pk not in templates], "snapshot.create",
                       {"name": name, "external": True}, _("%(vm)s: you may not snapshot it"))
