from django import forms
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from vrtManager.connection import CONN_SOCKET

from computes.models import TAG_LENGTH, TAG_NAME, Cluster, Compute, Organization, Tag
from computes.utils import lock_ownership

from .validators import validate_hostname


class TagsWidget(forms.SelectMultiple):
    """The tags there are and those given, to choose from or add to (Tom Select)."""

    def __init__(self):
        # Tom Select's line for a new name typed, and for one that cannot be a tag (searchable_select.js)
        super().__init__(attrs={"data-tags": "", "data-add": _("Add tag %(tag)s"), "data-rule": _(
            "A new tag: letters a-z, digits, dots, dashes and underscores, beginning with a letter or digit; "
            "at most 12 characters")})

    def optgroups(self, name, value, attrs=None):
        self.choices = [(n, n) for n in sorted(set(Tag.objects.values_list("name", flat=True)) | set(value))]
        return super().optgroups(name, value, attrs)


class TagsField(forms.Field):
    """Tag names, each once and in lower case; the tags are made when saved (Tag.named).
    The form carries the names it showed: sent back unchanged, they are not set again,
    so a form shown before a tag was renamed or deleted does not undo that."""

    widget = TagsWidget
    hidden_widget = forms.MultipleHiddenInput

    def __init__(self, **kwargs):
        super().__init__(required=False, label=_("Tags"), show_hidden_initial=True, **kwargs)

    def to_python(self, value):
        names = [str(name).strip().lower() for name in value or ()]
        return list(dict.fromkeys(name for name in names if name))

    def has_changed(self, initial, data):
        return set(self.to_python(initial)) != set(self.to_python(data))

    def validate(self, value):
        existing = set(Tag.objects.filter(name__in=value).values_list("name", flat=True))
        for name in value:
            if name not in existing:  # a tag made before the limit can still be given
                TAG_LENGTH(name)
            TAG_NAME(name)


class TagsForm(forms.Form):
    tags = TagsField()


class ComputeTagsMixin:
    """The compute's tags on its form."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["tags"] = TagsField()
        if self.is_bound:  # shown again (an error): the tags first shown, still to tell them from a change
            self.initial["tags"] = self["tags"].field.hidden_widget().value_from_datadict(
                self.data, self.files, self["tags"].html_initial_name)
        elif self.instance.pk:
            self.initial["tags"] = list(self.instance.tags.values_list("name", flat=True))

    def save(self, commit=True):
        # the host and its tags in one step, not while the Tags page deletes or renames one
        with transaction.atomic():
            lock_ownership()
            compute = super().save(commit)
            if commit and "tags" in self.changed_data:
                compute.tags.set(Tag.named(self.cleaned_data["tags"]))
        return compute


class PlacementWidget(forms.Select):
    """The clusters; host_form.js offers those of the organization and site chosen before."""

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        cluster = getattr(value, "instance", None)
        if cluster:
            option["attrs"].update({"data-name": cluster.name, "data-organization": "o:" + cluster.customer, "data-site": "s:" + cluster.datacenter})
        return option


class HostForm(ComputeTagsMixin, forms.ModelForm):
    """A host, reached over SSH. One that is the panel's own machine, by its socket (local), can be changed, and none is added.
    The BMC's stored password is never shown: left empty on an edit, it stays as it is."""

    hostname = forms.CharField(validators=[validate_hostname], label=_("FQDN/IP"))
    placement = forms.ModelChoiceField(Cluster.objects.all(), label=_("Cluster"), widget=PlacementWidget, empty_label=_("Choose…"))

    class Meta:
        model = Compute
        fields = ["name", "hostname", "login", "details", "migration_address", "migration_tls", "watch_hardware", "bmc_address", "bmc_login", "bmc_password"]
        widgets = {"bmc_password": forms.PasswordInput(attrs={"autocomplete": "new-password"})}
        labels = {"login": _("SSH user"), "details": _("Description")}
        help_texts = {"details": _("Shown on the hosts list")}

    def __init__(self, *args, testing=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.local = self.instance.type == CONN_SOCKET
        if self.local:
            for name in ("hostname", "login", "watch_hardware"):
                del self.fields[name]
        else:
            self.fields["login"].required = True
            if not self.instance.pk:
                self.initial.setdefault("login", "root")
        if self.instance.pk:
            self.current = Cluster.objects.filter(datacenter=self.instance.site_name, customer=self.instance.customer, name=self.instance.cluster).first()
            self.initial.setdefault("placement", self.current)
        # a test saves nothing, and an edit that names no cluster leaves the host where it is
        self.fields["placement"].required = not self.instance.pk and not testing
        self.fields["bmc_password"].strip = False
        if self.instance.bmc_password:
            self.fields["bmc_password"].widget.attrs["placeholder"] = _("Stored, leave empty to keep")

    def placements(self):
        """(organization, site) of the inventory, also those without a cluster yet; and those of the one chosen."""
        chosen = self["placement"].value()
        chosen = chosen if isinstance(chosen, Cluster) else Cluster.objects.filter(pk=chosen).first() if str(chosen or "").isdecimal() else None
        pairs = {(cluster.customer, cluster.datacenter) for cluster in Cluster.objects.all()}
        pairs.update(Organization.objects.values_list("name", "site"))
        return {"organizations": sorted({organization for organization, _site in pairs}, key=str.casefold),
                "sites": sorted(pairs, key=lambda pair: pair[1].casefold()),
                "organization": chosen.customer if chosen else None, "site": chosen.datacenter if chosen else None}

    def clean_bmc_password(self):
        return self.cleaned_data["bmc_password"] or self.instance.bmc_password

    def clean(self):
        cleaned = super().clean()
        if "bmc_address" in cleaned and not cleaned["bmc_address"]:  # without one nothing of it is kept
            cleaned["bmc_login"] = cleaned["bmc_password"] = ""
        elif "bmc_address" in cleaned and cleaned["bmc_address"] != self.instance.__class__.objects.filter(pk=self.instance.pk).values_list(
                "bmc_address", flat=True).first() and self.instance.pk and not self.data.get("bmc_password"):
            self.add_error("bmc_password", _("Write the password again for another BMC."))  # the kept one is not sent to a new address
        if cluster := cleaned.get("placement"):
            self.instance.datacenter, self.instance.customer, self.instance.cluster = cluster.datacenter, cluster.customer, cluster.name
        return cleaned
