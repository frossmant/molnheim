"""Which VMs a backup schedule or a snapshot schedule is for: single ones, or, as they are at each moment, those of VM groups of the
inventory, with a tag, or on a host. Both have the same fields for it: instances, vm_groups, tag and compute."""
import json

from django import forms
from django.db.models import Q
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from accounts.rights import in_vm_group
from admin.decorators import superuser_only
from computes.models import Cluster, Compute

from .models import Instance

SCOPES = {"instances": gettext_lazy("These VMs"), "group": gettext_lazy("Every VM in a VM group"), "tag": gettext_lazy("Every VM with a tag"),
          "compute": gettext_lazy("Every VM of a host")}
NAMED = 8  # VMs that are named of a choice
FIELDS = {"instances": "instances", "group": "vm_groups", "tag": "tag", "compute": "compute"}


def scope_of(row):
    return "compute" if row.compute_id else "tag" if row.tag_id else "group" if row.vm_groups else "instances"


def in_groups(pairs):
    """The VMs in these VM groups, [[cluster's key, path]], and in those inside them."""
    clusters, hosts = Cluster.objects.in_bulk({pk for pk, _path in pairs}), list(Compute.objects.prefetch_related("tags"))
    wanted = Q(pk__in=[])
    for pk, path in pairs:
        if pk in clusters:
            wanted |= Q(compute__in=[host.pk for host in hosts if clusters[pk].contains(host)]) & (Q(vm_group=path) | Q(vm_group__startswith=path + " / "))
    return Instance.objects.filter(wanted)


def vms_of(row):
    """The VMs of one that names no single ones; templates are left out."""
    scope = scope_of(row)
    found = in_groups(row.vm_groups) if scope == "group" else Instance.objects.filter(compute_id=row.compute_id) if scope == "compute" else Instance.objects.filter(tags=row.tag_id)
    return found.filter(is_template=False)


def covering(model, vm):
    """The rows of the model that are for the VM now, by name."""
    cluster = Cluster.of(vm.compute)
    found = {row.pk: row for row in model.objects.filter(Q(instances=vm) | Q(tag__in=vm.tags.all()) | Q(compute=vm.compute_id)).distinct()}
    if cluster and vm.vm_group:
        found |= {row.pk: row for row in model.objects.exclude(vm_groups=[]) if any(pk == cluster.pk and in_vm_group(vm.vm_group, path) for pk, path in row.vm_groups)}
    return sorted(found.values(), key=lambda row: row.name.casefold())


def told(row, count=None):
    """For which VMs it is, in words. count: how many single ones it has."""
    scope = scope_of(row)
    if scope == "compute":
        return _("Every VM of %(compute)s") % {"compute": row.compute.name}
    if scope == "tag":
        return _("VMs tagged %(tag)s") % {"tag": row.tag.name}
    if scope == "group":
        return _("VM groups: %(names)s") % {"names": ", ".join(path for _pk, path in row.vm_groups)}
    return ngettext("%(count)s VM", "%(count)s VMs", count or 0) % {"count": count or 0}


def _models():
    from vmbackups.models import BackupPolicy

    from .models import SnapshotPolicy

    return BackupPolicy, SnapshotPolicy


def users_of(cluster, path):
    """The names of those that are for the VM group, or one inside it: it is not removed under them."""
    return sorted({row.name for model in _models() for row in model.objects.exclude(vm_groups=[]) if any(pk == cluster.pk and in_vm_group(one, path) for pk, one in row.vm_groups)})


def rename(cluster, old, new):
    """The VM group of the cluster, with those inside it, has another path."""
    for model in _models():
        for row in model.objects.exclude(vm_groups=[]):
            groups = [[pk, new + path[len(old):]] if pk == cluster.pk and in_vm_group(path, old) else [pk, path] for pk, path in row.vm_groups]
            if groups != row.vm_groups:
                model.objects.filter(pk=row.pk).update(vm_groups=groups)


def group_choices():
    """[(value of a form, "cluster · path")] of the VM groups there are."""
    rows, vms = [], {}
    for host, path in Instance.objects.exclude(vm_group="").filter(is_template=False).values_list("compute", "vm_group").distinct():
        vms.setdefault(host, set()).add(path)
    hosts = list(Compute.objects.prefetch_related("tags"))
    for one in Cluster.objects.order_by("customer", "datacenter", "name"):
        paths = set(one.vm_groups) | {path for host in hosts if one.contains(host) for path in vms.get(host.pk, ())}
        paths |= {" / ".join(path.split(" / ")[:upto]) for path in paths for upto in range(1, path.count(" / ") + 1)}
        rows += [(json.dumps([one.pk, path]), f"{one.name} · {path}") for path in sorted(paths, key=str.casefold)]
    return rows


@superuser_only
@never_cache
@require_GET
def preview(request):
    """Which VMs a choice in a schedule's form is for now, in a line (static/js/vm_choice.js)."""
    scope, groups, tag, host = request.GET.get("scope"), [], None, None
    if scope == "group":
        asked = set(request.GET.getlist("vm_groups"))
        groups = [json.loads(value) for value, _label in group_choices() if value in asked]
        found = in_groups(groups)
    else:
        key = request.GET.get({"tag": "tag", "compute": "compute"}.get(scope, ""), "")
        key = int(key) if key.isdecimal() and len(key) <= 18 else None
        tag, host = (key, None) if scope == "tag" else (None, key)
        found = Instance.objects.filter(tags=tag) if tag else Instance.objects.filter(compute=host) if host else Instance.objects.none()
    if not (groups or tag or host):
        return JsonResponse({"text": ""})
    names = list(found.filter(is_template=False).order_by("name").values_list("name", flat=True))
    if not names:
        return JsonResponse({"text": _("No VM now.")})
    text = ngettext("%(count)s VM now: %(names)s", "%(count)s VMs now: %(names)s", len(names)) % {"count": len(names), "names": ", ".join(names[:NAMED])}
    return JsonResponse({"text": text + (" " + _("and %(count)s more") % {"count": len(names) - NAMED} if len(names) > NAMED else "")})


class ScopeMixin:
    """The fields of a form that say which VMs. Those of the scopes that are not chosen, hidden, are not read: what was left in them is not saved."""

    def scope_fields(self, row):
        self.fields["scope"] = forms.ChoiceField(label=_("Which VMs"), choices=SCOPES.items(), widget=forms.RadioSelect, initial=scope_of(row) if row.pk else "instances")
        choices = group_choices()
        known = {value for value, _label in choices}
        for pair in row.vm_groups:  # one whose last VM is gone
            if (value := json.dumps(list(pair))) not in known:
                choices.append((value, pair[1]))
        self.fields["vm_groups"] = forms.MultipleChoiceField(label=_("VM groups"), choices=choices, required=False, widget=forms.SelectMultiple(attrs={"data-searchable": "1"}),
                                                             help_text=_("With the groups inside them. A VM that comes into one later is included by itself."))
        if row.vm_groups:
            self.initial["vm_groups"] = [json.dumps(list(pair)) for pair in row.vm_groups]
        for name in ("tag", "compute"):
            self.fields[name].required = False
        if self.is_bound:
            self.data = self.data.copy()
            for scope, name in FIELDS.items():
                if scope != self.data.get("scope"):
                    self.data.pop(name, None)

    def clean_vm_groups(self):
        return [json.loads(value) for value in self.cleaned_data["vm_groups"]]

    def refuse_empty(self, data, text):
        scope = data.get("scope")
        if scope and not data.get(FIELDS[scope]):
            self.add_error(FIELDS[scope], text)
