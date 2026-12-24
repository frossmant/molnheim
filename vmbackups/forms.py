from django import forms
from django.core.validators import MaxValueValidator
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from computes.models import Compute
from instances.models import Instance

from vrtManager.backup import TARGET_TYPES

from .models import BackupPolicy, BackupTarget, both_targets


def offer_pools(field, types=()):
    """The pool field offers the chosen compute's active file pools (of these types), as
    pool_choices.js reads them (views.pools)."""
    field.widget.attrs["data-pools"] = reverse("vmbackups:pools", args=[0]) + "?types=" + ",".join(types)


class TargetPoolForm(forms.Form):
    """A compute's storage pool for a target; computes that have one already are not offered."""

    compute = forms.ModelChoiceField(Compute.objects.all(), label=_("Compute"))
    pool = forms.CharField(label=_("Storage pool"), max_length=128, strip=False,
                           widget=forms.Select(choices=[("", _("Choose…"))]))

    def __init__(self, *args, target=None, **kwargs):
        super().__init__(*args, **kwargs)
        offer_pools(self.fields["pool"], TARGET_TYPES)
        # Re-select only if the submitted name is returned by this host.
        self.fields["pool"].widget.attrs.update({
            "data-initial": self["pool"].value() or "",
            "data-loading": _("Loading pools…"),
            "data-empty": _("No active directory or NFS pools available"),
            "data-error": _("Unable to load pools"),
        })
        if target is not None:
            self.fields["compute"].queryset = Compute.objects.exclude(backuptargetpool__target=target)


class TargetLimitForm(forms.ModelForm):
    class Meta:
        model = BackupTarget
        fields = ["max_backups", "max_speed"]
        labels = {"max_backups": _("Backups at once"), "max_speed": _("Speed limit (MiB/s)")}
        help_texts = {"max_backups": _("More wait in Jobs and start by themselves. Several at once share the storage's "
                                       "speed."),
                      "max_speed": _("For all backups into this target together. 0: no limit. It holds for running VMs, also "
                                     "for a backup under way; the disks of a VM that is off are copied at full speed.")}


class RestoreForm(forms.Form):
    """A backup restored as a new VM, on a compute that has its target's pool."""

    name = forms.CharField(label=_("Name"), max_length=64)
    compute = forms.ModelChoiceField(Compute.objects.none(), label=_("Compute"))
    pool = forms.CharField(label=_("Storage pool for the disks"), max_length=128, initial="default")
    connect = forms.BooleanField(label=_("Connect the network"), required=False,
                                 help_text=_("The restored guest keeps the VM's addresses and host name: "
                                             "connected beside the VM, they clash."))
    start = forms.BooleanField(label=_("Start after restore"), required=False)

    def __init__(self, *args, backup, place=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["compute"].queryset = Compute.objects.filter(backuptargetpool__target=backup.target).order_by("name")
        self.fields["name"].initial = f"{backup.vm_name}-restored"
        offer_pools(self.fields["pool"])
        if backup.instance_id:  # the VM's host, when it has the target's pool
            self.fields["compute"].initial = self.fields["compute"].queryset.filter(instance=backup.instance_id).first()
        if place:  # a VM owner's: the VM's compute and pool, shown on the page
            del self.fields["compute"], self.fields["pool"]


class RestoreDiskForm(forms.Form):
    """One disk of a backup restored as a new volume, attached to no VM."""

    dev = forms.ChoiceField(label=_("Disk"))
    compute = forms.ModelChoiceField(Compute.objects.none(), label=_("Compute"))
    pool = forms.CharField(label=_("Storage pool"), max_length=128, initial="default")
    name = forms.CharField(label=_("Volume name"), max_length=255)

    def __init__(self, *args, backup, **kwargs):
        super().__init__(*args, **kwargs)
        disks = list(backup.files.filter(role="disk").order_by("dev"))
        self.fields["dev"].choices = [(d.dev, d.dev) for d in disks]
        offer_pools(self.fields["pool"])
        self.fields["compute"].queryset = Compute.objects.filter(backuptargetpool__target=backup.target).order_by("name")
        if backup.instance_id:  # the VM's host, when it has the target's pool
            self.fields["compute"].initial = self.fields["compute"].queryset.filter(instance=backup.instance_id).first()
        if disks:
            first = disks[0]
            self.fields["name"].initial = f"{backup.vm_name}-{first.dev}-restored.{'qcow2' if first.format == 'qcow2' else 'raw'}"


class PolicyForm(forms.ModelForm):
    """A backup schedule: a compute's VMs, chosen VMs or a tag's VMs, as scope says, all on
    hosts that have a pool of its target (a tag's: those that have it now). The fields of
    the other two are not read: a choice left in them is not saved."""

    SCOPES = {"compute": _("Every VM of a host"), "instances": _("These VMs"), "tag": _("Every VM with a tag")}
    scope = forms.ChoiceField(label=_("Which VMs"), choices=SCOPES.items(), widget=forms.RadioSelect, initial="compute")

    class Meta:
        model = BackupPolicy
        fields = ["name", "target", "scope", "compute", "instances", "tag", "time", "keep", "keep_weekly", "keep_monthly", "full_every",
                  "test_weekly", "copy_target", "copy_keep", "copy_keep_weekly", "copy_keep_monthly", "frozen", "enabled"]
        labels = {"name": _("Name"), "target": _("Backup target"), "compute": _("Compute"),
                  "instances": _("VMs"), "tag": _("Tag"), "time": _("Daily at"), "keep": _("Backups kept per VM"),
                  "keep_weekly": _("Weekly backups kept"), "keep_monthly": _("Monthly backups kept"),
                  "full_every": _("A full backup every N backups"),
                  "test_weekly": _("Restore tests a week"), "copy_target": _("Copy to a second target"),
                  "copy_keep": _("Copies kept per VM"), "copy_keep_weekly": _("Weekly copies kept"),
                  "copy_keep_monthly": _("Monthly copies kept"),
                  "frozen": _("Require frozen file systems"), "enabled": _("Enabled")}
        widgets = {"time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
                   "instances": forms.SelectMultiple(attrs={"data-searchable": "1"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound:  # the other scopes' fields, hidden, are not read: a VM deleted meanwhile is no error there
            self.data = self.data.copy()
            for name in ("compute", "instances", "tag"):
                if name != self.data.get("scope"):
                    self.data.pop(name, None)
        if self.instance.tag_id:
            self.fields["scope"].initial = "tag"
        elif self.instance.pk and not self.instance.compute_id:
            self.fields["scope"].initial = "instances"
        self.fields["instances"].queryset = Instance.objects.filter(is_template=False).select_related("compute").order_by(
            "name")
        self.fields["instances"].label_from_instance = lambda vm: f"{vm.name} ({vm.compute.name})"
        for name in ("keep", "full_every", "copy_keep"):
            self.fields[name].validators.append(_min_one)
            self.fields[name].widget.attrs["min"] = 1
        for name in ("keep_weekly", "keep_monthly", "copy_keep_weekly", "copy_keep_monthly"):
            self.fields[name].widget.attrs["min"] = 0
        self.fields["keep_weekly"].help_text = _("Also the newest backup of each of the N newest weeks that have one; 0: none")
        self.fields["keep_monthly"].help_text = _("Also the newest backup of each of the N newest months that have one; 0: none")
        for name in ("test_weekly", "copy_keep", "copy_keep_weekly", "copy_keep_monthly"):
            self.fields[name].required = False  # empty: as it is (clean)
        self.fields["test_weekly"].validators.append(MaxValueValidator(7))
        self.fields["test_weekly"].widget.attrs.update(min=0, max=7)
        self.fields["test_weekly"].help_text = _(
            "Each restores one VM's newest backup under another name with its network unplugged, starts it, waits for its "
            "guest agent and removes it. At most one a day; 0: none")
        self.fields["copy_target"].empty_label = _("No copies")
        self.fields["copy_target"].help_text = _(
            "Such as an NFS share at another site. Each VM's newest backup is copied there as a full one, by a host "
            "that has a pool of both targets.")
        self.fields["full_every"].help_text = _("1: every backup is full. Above 1, the backups between copy only what "
                                                "changed (running VMs with qcow2 disks).")

    def clean(self):
        data = super().clean()
        for name in ("test_weekly", "copy_keep", "copy_keep_weekly", "copy_keep_monthly"):
            if data.get(name) is None and name not in self.errors:
                data[name] = getattr(self.instance, name)
        scope = data.get("scope")
        if scope and not data.get(scope):
            self.add_error(scope, _("Choose the VMs to back up"))
        compute, vms, tag, target = data.get("compute"), data.get("instances"), data.get("tag"), data.get("target")
        if target is not None and (compute or vms or tag):
            if compute:
                hosts = {compute}
            elif tag:
                hosts = {vm.compute for vm in tag.instances.filter(is_template=False).select_related("compute")}
            else:
                hosts = {vm.compute for vm in vms}
            for host in sorted(hosts, key=lambda c: c.name):
                from storages.models import storage_for
                settings = storage_for(host)
                if settings and settings.backup_id and settings.backup_id != target.pk:
                    raise forms.ValidationError(_("Choose the cluster backup pool."))
                if target.pool_on(host) is None:
                    raise forms.ValidationError(_("Backup target %(target)s has no storage pool on %(compute)s"),
                                                params={"target": target.name, "compute": host.name})
        copies = data.get("copy_target")
        if copies is not None and target is not None:
            if copies.pk == target.pk:
                self.add_error("copy_target", _("Choose another target than the backups' own."))
            elif not both_targets(target, copies):
                self.add_error("copy_target", _("No host has a storage pool of both targets."))
        return data


def _min_one(value):
    if value < 1:
        raise forms.ValidationError(_("Keep one backup at least"))
