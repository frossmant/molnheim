"""Which VMs a backup schedule, a snapshot schedule or a power saving group is for: single ones, or, as they are at each moment, those of VM groups of the
inventory, with a tag, or on a host. The three have the same fields for it: instances (the first two), vm_groups, tag and compute."""
import json

from django import forms
from django.db.models import Q
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from accounts.rights import in_vm_group
from computes.models import Cluster, Compute, Tag

from .models import Instance

SCOPES = {"instances": gettext_lazy("These VMs"), "group": gettext_lazy("Every VM in a VM group"), "tag": gettext_lazy("Every VM with a tag"),
          "compute": gettext_lazy("Every VM of a host")}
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
    single = {"instances": vm} if hasattr(model, "instances") else {}
    sure = Q(tag__in=vm.tags.all()) | Q(compute=vm.compute_id) | Q(**single) if single else Q(tag__in=vm.tags.all()) | Q(compute=vm.compute_id)
    found = {row.pk: row for row in model.objects.filter(sure).distinct()}
    if cluster and vm.vm_group:
        found |= {row.pk: row for row in model.objects.exclude(vm_groups=[]) if any(pk == cluster.pk and in_vm_group(vm.vm_group, path) for pk, path in row.vm_groups)}
    return sorted(found.values(), key=lambda row: row.name.casefold())


def told(row, count=None):
    """For which VMs it is, in words. count: how many single ones it has."""
    from django.utils.translation import ngettext

    scope = scope_of(row)
    if scope == "compute":
        return _("Every VM of %(compute)s") % {"compute": row.compute.name}
    if scope == "tag":
        return _("VMs tagged %(tag)s") % {"tag": row.tag.name}
    if scope == "group":
        return _("VM groups: %(names)s") % {"names": ", ".join(path for _pk, path in row.vm_groups)}
    return ngettext("%(count)s VM", "%(count)s VMs", count or 0) % {"count": count or 0}


def _models():
    from computes.models import PowerGroup
    from vmbackups.models import BackupPolicy

    from .models import SnapshotPolicy

    return BackupPolicy, SnapshotPolicy, PowerGroup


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


def group_choices(cluster=None):
    """[(value of a form, "cluster · path")] of the VM groups there are; of one cluster without its name."""
    rows, vms = [], {}
    for host, path in Instance.objects.exclude(vm_group="").filter(is_template=False).values_list("compute", "vm_group").distinct():
        vms.setdefault(host, set()).add(path)
    hosts = list(Compute.objects.prefetch_related("tags"))
    for one in [cluster] if cluster else Cluster.objects.order_by("customer", "datacenter", "name"):
        paths = set(one.vm_groups) | {path for host in hosts if one.contains(host) for path in vms.get(host.pk, ())}
        paths |= {" / ".join(path.split(" / ")[:upto]) for path in paths for upto in range(1, path.count(" / ") + 1)}
        rows += [(json.dumps([one.pk, path]), path if cluster else f"{one.name} · {path}") for path in sorted(paths, key=str.casefold)]
    return rows


class ScopeMixin:
    """The fields of a form that say which VMs. Those of the scopes that are not chosen, hidden, are not read: what was left in them is not saved."""

    def scope_fields(self, row=None, cluster=None, first="instances"):
        self.fields["scope"] = forms.ChoiceField(label=_("Which VMs"), choices=SCOPES.items(), widget=forms.RadioSelect, initial=scope_of(row) if row and row.pk else first)
        choices = group_choices(cluster)
        known = {value for value, _label in choices}
        for pair in row.vm_groups if row else ():  # one whose last VM is gone
            if (value := json.dumps(list(pair))) not in known:
                choices.append((value, pair[1]))
        self.fields["vm_groups"] = forms.MultipleChoiceField(label=_("VM groups"), choices=choices, required=False, widget=forms.SelectMultiple(attrs={"data-searchable": "1"}),
                                                             help_text=_("With the groups inside them. A VM that comes into one later is included by itself."))
        if row and row.vm_groups:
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
            self.add_error(FIELDS[scope] if FIELDS[scope] in self.fields else None, text)


class ScopeForm(ScopeMixin, forms.Form):
    """Only these fields, of the VMs of one cluster; its single VMs are listed by the page itself (computes.powersave)."""

    tag = forms.ModelChoiceField(Tag.objects.order_by("name"), label=gettext_lazy("Tag"))
    compute = forms.ModelChoiceField(Compute.objects.none(), label=gettext_lazy("Host"))

    def __init__(self, data, row, cluster, hosts):
        super().__init__(data, initial={"tag": row.tag_id, "compute": row.compute_id})
        self.fields["compute"].queryset = Compute.objects.filter(pk__in=[host.pk for host in hosts]).order_by("name")
        self.scope_fields(row, cluster)

    def clean(self):
        data = super().clean()
        if data.get("scope") != "instances":
            self.refuse_empty(data, _("Choose the VMs."))
        return data
