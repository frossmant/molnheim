from django import forms
from django.core.validators import MaxValueValidator
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from computes.models import Compute
from instances.chosen import ScopeMixin, days_field, in_groups
from instances.setup import paths
from instances.models import Instance

from vrtManager.backup import TARGET_TYPES

from .models import BackupPolicy, BackupTarget, both_targets


def offer_pools(field, types=()):
    """The pool field offers the chosen compute's active file pools (of these types), as
    pool_choices.js reads them (views.pools)."""
    field.widget.attrs["data-pools"] = reverse("vmbackups:pools", args=[0]) + "?types=" + ",".join(types)


class TargetPoolForm(forms.Form):
    """A compute's storage pool for a target; computes that have one already are not offered."""

    compute = forms.ModelChoiceField(Compute.objects.all(), label=_("Host"))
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
    compute = forms.ModelChoiceField(Compute.objects.none(), label=_("Host"))
    pool = forms.CharField(label=_("Storage pool for the disks"), max_length=128, initial="default")
    vm_group = forms.ChoiceField(label=_("VM group"), required=False, help_text=_("Its rules, its share and the backup schedules for it hold for the restored VM too."))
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
        known = {}
        for host in self.fields["compute"].queryset:
            for path in paths(host):
                known.setdefault(path, []).append(host)
        self.known, there = known, backup.instance.vm_group if backup.instance_id else ""
        self.fields["vm_group"].choices = [("", _("None")), *((path, path) for path in sorted(known, key=str.casefold))]
        self.fields["vm_group"].initial = there if there in known else ""
        if place or not known:  # a VM owner's: the VM's compute, pool and group, shown on the page
            del self.fields["vm_group"]
        if place:
            del self.fields["compute"], self.fields["pool"]

    def clean(self):
        data = super().clean()
        if data.get("vm_group") and data.get("compute") and data["compute"] not in self.known.get(data["vm_group"], ()):
            self.add_error("vm_group", _("This host is in a cluster without that VM group."))
        return data


class RestoreDiskForm(forms.Form):
    """One disk of a backup restored as a new volume, attached to no VM."""

    dev = forms.ChoiceField(label=_("Disk"))
    compute = forms.ModelChoiceField(Compute.objects.none(), label=_("Host"))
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


def check_hosts(target, hosts):
    """Raises a ValidationError when VMs of these hosts cannot be backed up to the target."""
    from storages.models import storage_for

    for host in sorted(hosts, key=lambda c: c.name):
        settings = storage_for(host)
        if settings and settings.backup_id and settings.backup_id != target.pk:
            raise forms.ValidationError(_("Choose the cluster backup pool."))
        if target.pool_on(host) is None:
            raise forms.ValidationError(_("Backup target %(target)s has no storage pool on %(compute)s"), params={"target": target.name, "compute": host.name})


class PolicyForm(ScopeMixin, forms.ModelForm):
    """A backup schedule. Its VMs, as scope says (instances.chosen), are all on hosts that have a pool of its target now."""
    kind = "backup"  # for vm_choice.html
    weekdays = days_field()

    class Meta:
        model = BackupPolicy
        fields = ["name", "target", "compute", "instances", "tag", "vm_groups", "time", "weekdays", "keep", "keep_weekly", "keep_monthly", "full_every",
                  "test_weekly", "copy_target", "copy_keep", "copy_keep_weekly", "copy_keep_monthly", "frozen", "enabled"]
        labels = {"name": _("Name"), "target": _("Backup target"), "compute": _("Host"),
                  "instances": _("VMs"), "tag": _("Tag"), "time": _("At"), "keep": _("Backups kept per VM"),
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
        self.scope_fields(self.instance)
        self.initial["weekdays"] = list(self.instance.weekdays)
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

    @property
    def more(self):
        """Whether something under More options is set, or wrong."""
        hidden = {"keep_weekly": 0, "keep_monthly": 0, "full_every": 1, "test_weekly": 0, "copy_target": None, "frozen": False}
        return any(name in self.errors for name in (*hidden, "copy_keep", "copy_keep_weekly", "copy_keep_monthly")) or any((self[name].value() or 0) not in (usual, str(usual), 0, "0") for name, usual in hidden.items())

    def clean_weekdays(self):
        return "".join(sorted(self.cleaned_data["weekdays"]))

    def clean(self):
        data = super().clean()
        for name in ("test_weekly", "copy_keep", "copy_keep_weekly", "copy_keep_monthly"):
            if data.get(name) is None and name not in self.errors:
                data[name] = getattr(self.instance, name)
        self.refuse_empty(data, _("Choose the VMs to back up"))
        groups = data.get("vm_groups")
        compute, vms, tag, target = data.get("compute"), data.get("instances"), data.get("tag"), data.get("target")
        if target is not None and (compute or vms or tag or groups):
            if compute:
                hosts = {compute}
            elif tag:
                hosts = {vm.compute for vm in tag.instances.filter(is_template=False).select_related("compute")}
            else:
                hosts = {vm.compute for vm in vms or in_groups(groups).filter(is_template=False).select_related("compute")}
            check_hosts(target, hosts)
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
