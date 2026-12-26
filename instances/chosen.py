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
from computes.models import Cluster, Compute, Tag

from .models import Instance

SCOPES = {"instances": gettext_lazy("These VMs"), "group": gettext_lazy("Every VM in a VM group"), "tag": gettext_lazy("Every VM with a tag"),
          "compute": gettext_lazy("Every VM of a host")}
WEEKDAYS = [("0", gettext_lazy("Monday")), ("1", gettext_lazy("Tuesday")), ("2", gettext_lazy("Wednesday")), ("3", gettext_lazy("Thursday")), ("4", gettext_lazy("Friday")),
            ("5", gettext_lazy("Saturday")), ("6", gettext_lazy("Sunday"))]
NAMED = 8  # VMs that are named of a choice
FIELDS = {"instances": "instances", "group": "vm_groups", "tag": "tag", "compute": "compute"}


def days_field():
    return forms.MultipleChoiceField(label=gettext_lazy("Days"), choices=WEEKDAYS, widget=forms.CheckboxSelectMultiple, initial=[key for key, _label in WEEKDAYS])


def days_of(row):
    """The days of a schedule, or nothing when it is every day."""
    return "" if len(row.weekdays) == 7 else ", ".join(str(dict(WEEKDAYS)[day]) for day in row.weekdays)


def scope_of(row):
    return "compute" if getattr(row, "compute_id", None) else "tag" if row.tag_id else "group" if row.vm_groups else "instances"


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
    from computes.models import ApartRule, RestartRule
    from vmbackups.models import BackupPolicy

    from .models import SnapshotPolicy

    return BackupPolicy, SnapshotPolicy, ApartRule, RestartRule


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


def named_few(names):
    return ", ".join(names[:NAMED]) + (" " + _("and %(count)s more") % {"count": len(names) - NAMED} if len(names) > NAMED else "")


def twice(model, keys, but=None, days=""):
    """In words, which of the VMs a schedule in use is for already: each would then be backed up, or have its snapshot, by both. but: the schedule asked about; days: its."""
    told_ = []
    for row in model.objects.filter(enabled=True).exclude(pk=but).order_by("name"):
        if days and not set(days) & set(row.weekdays):
            continue
        if names := list(row.vms().filter(pk__in=keys).order_by("name").values_list("name", flat=True)):
            told_.append(ngettext("%(names)s is already in %(schedule)s, at %(time)s.", "%(names)s are already in %(schedule)s, at %(time)s.", len(names)) % {
                "names": named_few(names), "schedule": row.name, "time": f"{row.time:%H:%M}"})
    return told_


def of_place(model, compute, vm_group="", tags=()):
    """The schedules in use that a VM made there is in by itself: for its host, its VM group or one of its tags (names)."""
    cluster = Cluster.of(compute)
    return [row for row in model.objects.filter(enabled=True).select_related("compute", "tag").order_by("name") if row.compute_id == compute.pk or row.tag_id and row.tag.name in tags or vm_group and cluster and any(
        pk == cluster.pk and in_vm_group(vm_group, path) for pk, path in row.vm_groups)]


@superuser_only
@never_cache
@require_GET
def preview(request):
    """Which VMs a choice in a schedule's form is for now, in a line, and which of them have such a schedule already (static/js/vm_choice.js)."""
    from vmbackups.models import BackupPolicy

    from .models import SnapshotPolicy

    def key(value):
        return int(value) if value.isdecimal() and len(value) <= 18 else None

    scope, asked = request.GET.get("scope"), False
    found = Instance.objects.none()
    if scope == "group":
        values = set(request.GET.getlist("vm_groups"))
        if groups := [json.loads(value) for value, _label in group_choices() if value in values]:
            asked, found = True, in_groups(groups)
    elif scope in ("tag", "compute"):
        if one := key(request.GET.get(scope, "")):
            asked, found = True, Instance.objects.filter(**{"tags" if scope == "tag" else "compute": one})
    elif scope == "instances":
        found = Instance.objects.filter(pk__in=[one for value in request.GET.getlist("instances") if (one := key(value))])
    if cluster := Cluster.objects.filter(pk=key(request.GET.get("cluster", ""))).first():  # a rule is only for the VMs there
        found = found.filter(compute__in=[host.pk for host in Compute.objects.prefetch_related("tags") if cluster.contains(host)])
    vms = list(found.filter(is_template=False).order_by("name").values_list("pk", "name"))
    text = ""
    if asked:
        text = ngettext("%(count)s VM now: %(names)s", "%(count)s VMs now: %(names)s", len(vms)) % {"count": len(vms), "names": named_few([name for _pk, name in vms])} if vms else _("No VM now.")
    model = {"backup": BackupPolicy, "snapshot": SnapshotPolicy}.get(request.GET.get("kind"))
    return JsonResponse({"text": text, "twice": twice(model, [pk for pk, _name in vms], key(request.GET.get("policy", "")), "".join(request.GET.getlist("weekdays"))) if model and vms else []})


class ScopeMixin:
    """The fields of a form that say which VMs. Those of the scopes that are not chosen, hidden, are not read: what was left in them is not saved."""

    def scope_fields(self, row, cluster=None, scopes=tuple(SCOPES)):
        """cluster: only of its VMs; scopes: the ways that there are."""
        self.fields["scope"] = forms.ChoiceField(label=_("Which VMs"), choices=[(name, SCOPES[name]) for name in scopes], widget=forms.RadioSelect, initial=scope_of(row) if row and row.pk else scopes[0])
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
            if name in self.fields:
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


class RuleForm(ScopeMixin, forms.Form):
    """Which VMs of a cluster a rule is for (computes.apart, computes.availability)."""

    instances = forms.ModelMultipleChoiceField(Instance.objects.none(), label=gettext_lazy("VMs"), required=False, widget=forms.SelectMultiple(attrs={"data-searchable": "1"}))
    tag = forms.ModelChoiceField(Tag.objects.order_by("name"), label=gettext_lazy("Tag"))

    def __init__(self, data, cluster, hosts, scopes, row=None):
        """row: the rule that is changed."""
        super().__init__(data, initial={"tag": row.tag_id, "instances": list(row.instances.values_list("pk", flat=True)) if "instances" in scopes else []} if row else None)
        self.cluster = cluster
        if "instances" in scopes:
            self.fields["instances"].queryset = Instance.objects.filter(compute__in=hosts, is_template=False).order_by("name")
        else:
            del self.fields["instances"]
        self.scope_fields(row, cluster, scopes)

    def clean(self):
        data = super().clean()
        self.refuse_empty(data, _("Choose the VMs."))
        return data

    def vms(self):
        """Those it is for now."""
        data = self.cleaned_data
        found = data["instances"] if data["scope"] == "instances" else in_groups(data["vm_groups"]) if data["scope"] == "group" else Instance.objects.filter(tags=data["tag"])
        return found.filter(is_template=False)
