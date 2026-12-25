from django import forms
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from vrtManager.connection import CONN_SOCKET, CONN_SSH, CONN_TCP, CONN_TLS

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


KINDS = (
    (CONN_SSH, "SSH", _("libvirt over SSH, with the panel's SSH key")),
    (CONN_TCP, "TCP", _("libvirt over TCP, with a SASL login")),
    (CONN_TLS, "TLS", _("libvirt over TLS, with certificates")),
)
# of a host added before that is the panel's own machine: it can be changed, and none is added
LOCAL = (CONN_SOCKET, _("Local"), _("the libvirt of the host the panel runs on, by its socket"))


class PlacementWidget(forms.Select):
    """The clusters; host_form.js offers those of the organization and site chosen before."""

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        cluster = getattr(value, "instance", None)
        if cluster:
            option["attrs"].update({"data-name": cluster.name, "data-organization": "o:" + cluster.customer, "data-site": "s:" + cluster.datacenter})
        return option


class HostForm(ComputeTagsMixin, forms.ModelForm):
    """A host, however the panel reaches it: the page shows the fields of the connection type chosen (host_form.js).
    The stored password and gstfsd key are never shown: left empty on an edit, they stay as they are."""

    type = forms.TypedChoiceField(coerce=int, label=_("Connection type"), widget=forms.RadioSelect)
    hostname = forms.CharField(validators=[validate_hostname], label=_("FQDN/IP"))
    placement = forms.ModelChoiceField(Cluster.objects.all(), label=_("Cluster"), widget=PlacementWidget, empty_label=_("Choose…"))

    class Meta:
        model = Compute
        fields = ["type", "name", "hostname", "login", "password", "details", "migration_address", "migration_tls", "gstfsd_key", "watch_hardware", "bmc_address", "bmc_login", "bmc_password"]
        widgets = {"password": forms.PasswordInput(), "gstfsd_key": forms.PasswordInput(), "bmc_password": forms.PasswordInput(attrs={"autocomplete": "new-password"})}
        labels = {"login": _("Login"), "password": _("SASL password"), "details": _("Description")}
        help_texts = {"details": _("Shown on the hosts list")}

    def __init__(self, *args, testing=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.was = self.instance.type if self.instance.pk else None
        self.kinds = (*KINDS, LOCAL) if self.was == CONN_SOCKET else KINDS
        self.fields["type"].choices = [(value, name) for value, name, _about in self.kinds]
        if self.was is None:
            self.initial.setdefault("type", CONN_SSH)
        else:
            self.current = Cluster.objects.filter(datacenter=self.instance.site_name, customer=self.instance.customer, name=self.instance.cluster).first()
            self.initial.setdefault("placement", self.current)
        # a test saves nothing, and an edit that names no cluster leaves the host where it is
        self.fields["placement"].required = self.was is None and not testing
        self.fields["bmc_password"].strip = False
        self.fields["password"].strip = False  # a SASL password may begin or end with a space
        for name in ("password", "gstfsd_key", "bmc_password"):
            if getattr(self.instance, name):
                self.fields[name].widget.attrs["placeholder"] = _("Stored, leave empty to keep")

    def placements(self):
        """(organization, site) of the inventory, also those without a cluster yet; and those of the one chosen."""
        chosen = self["placement"].value()
        chosen = chosen if isinstance(chosen, Cluster) else Cluster.objects.filter(pk=chosen).first() if str(chosen or "").isdecimal() else None
        pairs = {(cluster.customer, cluster.datacenter) for cluster in Cluster.objects.all()}
        pairs.update(Organization.objects.values_list("name", "site"))
        return {"organizations": sorted({organization for organization, _site in pairs}, key=str.casefold),
                "sites": sorted(pairs, key=lambda pair: pair[1].casefold()),
                "organization": chosen.customer if chosen else None, "site": chosen.datacenter if chosen else None}

    def clean_password(self):
        return self.cleaned_data["password"] or self.instance.password

    def clean_bmc_password(self):
        return self.cleaned_data["bmc_password"] or self.instance.bmc_password

    def clean_gstfsd_key(self):
        return self.cleaned_data["gstfsd_key"] or self.instance.gstfsd_key

    def clean(self):
        cleaned = super().clean()
        if "bmc_address" in cleaned and not cleaned["bmc_address"]:  # without one nothing of it is kept
            cleaned["bmc_login"] = cleaned["bmc_password"] = ""
        elif "bmc_address" in cleaned and cleaned["bmc_address"] != self.instance.__class__.objects.filter(pk=self.instance.pk).values_list(
                "bmc_address", flat=True).first() and self.instance.pk and not self.data.get("bmc_password"):
            self.add_error("bmc_password", _("Write the password again for another BMC."))  # the kept one is not sent to a new address
        if cleaned.get("type") == CONN_SSH:  # it has none; one kept from before stays, so that it is no change
            cleaned["password"] = self.instance.password if self.was == CONN_SSH else ""
        if cluster := cleaned.get("placement"):
            self.instance.datacenter, self.instance.customer, self.instance.cluster = cluster.datacenter, cluster.customer, cluster.name
        return cleaned
