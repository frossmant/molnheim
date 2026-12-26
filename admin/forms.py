import json
from decimal import ROUND_HALF_UP, Decimal

from django import forms
from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.forms import AdminPasswordChangeForm
from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch
from django.utils.translation import gettext_lazy as _

from accounts.forms import UniqueEmailMixin
from accounts.models import GroupInventory, GroupQuota, Role, UserAttributes
from accounts.rights import CATALOG, gives_group
from computes.inventory import branches
from computes.models import Cluster, Compute, Tag
from instances.models import Instance

from .models import Permission

# the group a new user starts in, unless unticked (accounts.0021 makes it, with the role User)
DEFAULT_GROUP = "Users"


class PermissionsField(forms.ModelMultipleChoiceField):
    """The fixed permissions (accounts.rights.CATALOG), a switch each."""

    def __init__(self, **kwargs):
        super().__init__(Permission.objects.filter(content_type__model="permissionset").select_related("content_type"),
                         widget=forms.CheckboxSelectMultiple, label=_("Permissions"), required=False, **kwargs)


def permission_sections(field):
    """The catalog's sections with each permission's checkbox of a bound field, name and help."""
    boxes = {}
    for box in field:
        permission = box.data["value"].instance
        boxes[permission.content_type.app_label, permission.codename] = box
    return [(section, [(boxes[app, codename], name, text) for app, codename, name, text in rows if (app, codename) in boxes])
            for section, rows in CATALOG]


class TagForm(forms.ModelForm):
    class Meta:
        model = Tag
        fields = ["name"]
        error_messages = {"name": {"unique": _("There is a tag with this name already")}}

    def clean_name(self):
        return self.cleaned_data["name"].strip().lower()


class RoleForm(forms.ModelForm):
    permissions = PermissionsField()

    class Meta:
        model = Role
        fields = ["name", "permissions", "require_otp"]
        labels = {"require_otp": _("Require two-factor sign-in")}

    def permission_sections(self):
        return permission_sections(self["permissions"])


class GroupForm(forms.ModelForm):
    """A group: its roles and its members. Its own permissions follow its roles (accounts.apps)."""
    roles = forms.ModelMultipleChoiceField(
        widget=forms.CheckboxSelectMultiple,
        queryset=Role.objects.order_by("name").prefetch_related("permissions__content_type"),
        label=_("Roles"),
        required=False,
    )

    users = forms.ModelMultipleChoiceField(
        widget=forms.CheckboxSelectMultiple,
        queryset=User.objects.order_by("username"),
        required=False,
    )

    # its inventory (accounts.models.GroupInventory): none, everything, or what is chosen below
    scope = forms.ChoiceField(widget=forms.RadioSelect, initial="given", required=False, choices=[
        ("given", _("Only VMs already assigned to each member")), ("everything", _("The full inventory")),
        ("chosen", _("Chosen sites, clusters, VM groups and virtual machines"))])
    sites = forms.MultipleChoiceField(required=False)
    clusters = forms.ModelMultipleChoiceField(queryset=Cluster.objects.all(), required=False)
    vm_groups = forms.MultipleChoiceField(required=False)
    instances = forms.ModelMultipleChoiceField(queryset=Instance.objects.all(), required=False)

    class Meta:
        model = Group
        fields = ["name"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hosts = list(Compute.objects.order_by("name").prefetch_related(
            "tags", Prefetch("instance_set", queryset=Instance.objects.order_by("name"))))
        self.clusters = list(Cluster.objects.all())
        inventory = getattr(self.instance, "inventory", None) if self.instance.pk else None
        # what is chosen already is always there to keep, empty or not
        self.pairs = sorted({(org, site) for org, site in branches(self.hosts, self.clusters) if site}  # not an organization without sites
                            | {tuple(pair) for pair in (inventory.sites if inventory else ())})
        self.fields["sites"].choices = [(json.dumps(pair), " / ".join(pair)) for pair in self.pairs]
        self.paths = {}  # each cluster's VM groups, with those they are inside
        for cluster in self.clusters:
            names = {*cluster.vm_groups, *(vm.vm_group for host in self.hosts if cluster.contains(host) for vm in host.instance_set.all())}
            names |= {path for pk, path in (inventory.vm_groups if inventory else ()) if pk == cluster.pk}
            self.paths[cluster.pk] = sorted({" / ".join(parts[:n]) for parts in (name.split(" / ") for name in names if name)
                                             for n in range(1, len(parts) + 1)}, key=lambda path: path.split(" / "))
        self.fields["vm_groups"].choices = [(json.dumps((pk, path)), path) for pk, paths in self.paths.items() for path in paths]
        if self.instance.pk:
            self.fields["users"].initial = self.instance.user_set.all()
            self.fields["roles"].initial = self.instance.roles.all()
            if inventory:
                self.initial["scope"] = "everything" if inventory.everything else "chosen"
                self.initial["sites"] = [json.dumps(site) for site in inventory.sites]
                self.initial["vm_groups"] = [json.dumps(group) for group in inventory.vm_groups]
                self.initial["clusters"] = [cluster.pk for cluster in inventory.clusters.all()]
                self.initial["instances"] = [vm.pk for vm in inventory.instances.all()]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("scope") == "chosen" and not any(
                cleaned.get(name) for name in ("sites", "clusters", "vm_groups", "instances")):
            self.add_error("scope", _("Choose at least one site, cluster, VM group or virtual machine"))
        return cleaned

    def inventory_tree(self):
        """Mirror logical placement using the same scope values as the permission checks."""
        chosen = {name: {str(value) for value in self[name].value() or ()}
                  for name in ("sites", "clusters", "vm_groups", "instances")}

        def node(field, value, label, icon):
            return dict(field=field, value=value, label=label, icon=icon,
                        checked=str(value) in chosen[field], children=[])

        def add_vm(parent, vm):
            leaf = node("instances", vm.pk, vm.name, "display")
            leaf["template"] = vm.is_template
            parent["children"].append(leaf)

        organizations = {}
        for org, site in self.pairs:
            root = node("sites", json.dumps((org, site)), site, "buildings")
            organizations.setdefault(org, []).append(root)
            hosts = [h for h in self.hosts if (h.customer, h.site_name) == (org, site)]
            placed = set()
            for cluster in self.clusters:
                if (cluster.customer, cluster.datacenter) != (org, site):
                    continue
                branch = node("clusters", cluster.pk, cluster.name, "diagram-3")
                root["children"].append(branch)
                folders = {"": branch}
                for path in self.paths[cluster.pk]:
                    parent, _, name = path.rpartition(" / ")
                    folder = node("vm_groups", json.dumps((cluster.pk, path)), name, "folder")
                    folders[parent]["children"].append(folder)
                    folders[path] = folder
                members = [h for h in hosts if cluster.contains(h)]
                placed.update(h.pk for h in members)
                for vm in sorted((v for h in members for v in h.instance_set.all()), key=lambda v: v.name):
                    add_vm(folders.get(vm.vm_group, branch), vm)
            for host in hosts:
                if host.pk not in placed:
                    for vm in host.instance_set.all():
                        add_vm(root, vm)
        def count_vms(item):
            item["count"] = int(item["field"] == "instances") + sum(count_vms(c) for c in item["children"])
            return item["count"]

        return [(org, sites, sum(count_vms(site) for site in sites)) for org, sites in organizations.items()]

    def role_rows(self):
        """Each role's checkbox and the names of its permissions."""
        return [(box, permission_names(box.data["value"].instance)) for box in self["roles"]]

    def save(self, *args, **kwargs):
        with transaction.atomic():
            group = super().save()
            group.user_set.set(self.cleaned_data["users"])
            group.roles.set(self.cleaned_data["roles"])
            self.save_inventory(group)
        return group

    def save_inventory(self, group):
        scope = self.cleaned_data.get("scope") or "given"
        if scope == "given":
            for inventory in GroupInventory.objects.filter(group=group):
                inventory.delete()
            return
        chosen = scope == "chosen"
        inventory, _created = GroupInventory.objects.update_or_create(group=group, defaults={
            "everything": not chosen, "sites": [json.loads(site) for site in self.cleaned_data["sites"]] if chosen else [],
            "vm_groups": [json.loads(group) for group in self.cleaned_data["vm_groups"]] if chosen else []})
        inventory.clusters.set(self.cleaned_data["clusters"] if chosen else [])
        inventory.instances.set(self.cleaned_data["instances"] if chosen else [])


def inventory_value(group):
    """A group's inventory as it is saved now, to see whether it changed."""
    inventory = GroupInventory.objects.filter(group=group).first()
    return None if inventory is None else (
        inventory.everything, sorted(map(tuple, inventory.sites)), sorted(map(tuple, inventory.vm_groups)), sorted(inventory.clusters.values_list("pk", flat=True)),
        sorted(inventory.instances.values_list("pk", flat=True)))


def permission_names(role):
    """The names of a role's permissions, as the catalog has them."""
    given = {(p.content_type.app_label, p.codename) for p in role.permissions.all()}
    return [name for _section, rows in CATALOG for app, codename, name, _text in rows if (app, codename) in given]


class UserForm(UniqueEmailMixin, forms.ModelForm):
    is_superuser = forms.BooleanField(label=_("Superuser"), required=False)
    user_permissions = PermissionsField()

    groups = forms.ModelMultipleChoiceField(
        widget=forms.CheckboxSelectMultiple,
        queryset=Group.objects.order_by("name").prefetch_related("roles"),
        label=_("Groups"),
        required=False,
    )

    class Meta:
        model = User
        fields = [
            "username",
            "groups",
            "first_name",
            "last_name",
            "email",
            "user_permissions",
            "is_active",
            "is_superuser",
            "is_staff",
        ]
        labels = {"is_staff": _("Template editor")}

    def __init__(self, *args, manager, **kwargs):
        """manager: who fills the form in. One who is no superuser makes no superusers, and gives only
        the groups they may (accounts.rights.gives_group)."""
        super().__init__(*args, **kwargs)
        # who edits templates by a role is not staff: only one who is, by LDAP or from
        # before roles, has the switch, to take it away. For a superuser it means nothing
        if self.instance.is_superuser or not self.instance.is_staff:
            self.fields.pop("is_staff", None)
        if not manager.is_superuser:
            for name in ("is_superuser", "is_staff", "user_permissions"):
                self.fields.pop(name, None)
            groups = Group.objects.select_related("inventory").prefetch_related("permissions__content_type")
            self.fields["groups"].queryset = self.fields["groups"].queryset.filter(
                pk__in=[group.pk for group in groups if gives_group(manager, group)])

    def clean(self):
        cleaned = super().clean()
        # a superuser made one no more is no template editor by what createsuperuser set
        if "is_superuser" in self.fields and self.initial.get("is_superuser") and not cleaned.get("is_superuser"):
            self.instance.is_staff = False
        return cleaned

    def permission_sections(self):
        return permission_sections(self["user_permissions"])

    def superuser(self):
        return "is_superuser" in self.fields and self["is_superuser"].value()

    def extra_permissions(self):
        """How many permissions the user has besides the groups'."""
        return len(self["user_permissions"].value() or [])


class UserCreateForm(UserForm):
    password = forms.CharField(label=_("Password"), widget=forms.PasswordInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # may change their own password and open their VMs' consoles without one
        self.fields["groups"].initial = Group.objects.filter(name=DEFAULT_GROUP)

    def clean(self):
        # the VMs a new user owns, by name: a name may repeat across hosts
        cleaned = super().clean()
        self.default_instances = []
        for name in settings.NEW_USER_DEFAULT_INSTANCES:
            found = list(Instance.objects.filter(name=name)[:2])
            if len(found) != 1:
                raise ValidationError(_("NEW_USER_DEFAULT_INSTANCES: %(name)s is not exactly one VM") % {"name": name})
            self.default_instances += found
        return cleaned

    def _post_clean(self):
        # The validators in AUTH_PASSWORD_VALIDATORS, as on the password change
        # forms; after the instance has the form's values (username, email).
        super()._post_clean()
        password = self.cleaned_data.get("password")
        if password:
            try:
                password_validation.validate_password(password, self.instance)
            except ValidationError as error:
                self.add_error("password", error)

    def save(self, commit=True):
        # hashed before the user is first written: the raw password never
        # reaches the database
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password"])
        if commit:
            user.save()
            self.save_m2m()
        return user

    class Meta(UserForm.Meta):
        fields = [
            "username",
            "password",
            "groups",
            "first_name",
            "last_name",
            "email",
            "user_permissions",
            "is_active",
            "is_superuser",
        ]


# the quota's limits, with the unit each is entered in (memory in GiB, kept in MiB)
QUOTA_UNITS = {"max_instances": "", "max_cpus": "", "max_memory": "GiB", "max_disk_size": "GiB", "max_backup_size": "GiB"}


class UserAttributesForm(forms.ModelForm):
    """The quota: each limit a number from 0 (none allowed) or No limit,
    which is kept as -1; memory is entered in GiB and kept in MiB."""

    units = QUOTA_UNITS
    empty = None  # what a limit left empty means: an error here
    max_instances = forms.IntegerField(label=_("VMs"), min_value=0, required=False)
    max_cpus = forms.IntegerField(label=_("vCPUs"), min_value=0, required=False)
    max_memory = forms.DecimalField(label=_("Memory"), min_value=0, required=False)
    max_disk_size = forms.IntegerField(label=_("Disk"), min_value=0, required=False)
    max_backup_size = forms.IntegerField(label=_("Backups"), min_value=0, required=False)

    class Meta:
        model = UserAttributes
        fields = [*QUOTA_UNITS, "expires_on"]
        widgets = {"expires_on": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in self.units:
            limit = getattr(self.instance, name)  # a new user's: the model's default
            self.fields[f"{name}_unlimited"] = forms.BooleanField(label=_("No limit"), required=False, initial=limit == -1)
            if limit == -1:
                self.initial[name] = None
            elif name == "max_memory":
                # exact: a MiB count over 1024 always ends, so saving it again changes nothing
                self.initial[name] = format(Decimal(limit) / 1024, "f")
            else:
                self.initial[name] = limit

    def clean(self):
        cleaned = super().clean()
        for name in self.units:
            if cleaned.get(f"{name}_unlimited"):
                cleaned[name] = -1
            elif cleaned.get(name) is None:
                if name not in self.errors and self.empty is not None:
                    cleaned[name] = self.empty
                elif name not in self.errors:
                    self.add_error(name, _("Enter a limit or choose No limit."))
            elif name == "max_memory":
                cleaned[name] = int((cleaned[name] * 1024).to_integral_value(ROUND_HALF_UP))
        return cleaned

    def quota_rows(self):
        """Each limit's field, its No limit box and its unit, for the form page."""
        return [(self[name], self[f"{name}_unlimited"], unit) for name, unit in self.units.items()]


class GroupQuotaForm(UserAttributesForm):
    """A group's quota: what its VMs may have together. No limits: the group has none."""
    units = {name: unit for name, unit in QUOTA_UNITS.items() if name != "max_backup_size"}
    empty = -1
    max_backup_size = None

    class Meta:
        model = GroupQuota
        fields = ["max_instances", "max_cpus", "max_memory", "max_disk_size"]

    def save_for(self, group):
        limits = {name: self.cleaned_data[name] for name in self.units}
        if all(limit == -1 for limit in limits.values()):
            GroupQuota.objects.filter(group=group).delete()
        else:
            GroupQuota.objects.update_or_create(group=group, defaults=limits)


class AdminPasswordForm(AdminPasswordChangeForm):
    """A password an administrator sets; the user may have to change it at their next login."""
    must_change_password = forms.BooleanField(label=_("The user must change it at their next login"), required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["must_change_password"] = self.fields.pop("must_change_password")  # last, after Django's own
        # Django's "Password-based authentication: Enabled/Disabled", said as how the user signs in
        if "usable_password" in self.fields:  # not for a user without a password, who gets one here
            self.fields["usable_password"].choices = [("true", _("With a password")), ("false", _("Without a password"))]

    def clean(self):
        cleaned = super().clean()
        # the change form asks for the old password: a user without one could never pass it
        if cleaned.get("must_change_password") and not cleaned.get("set_usable_password", True):
            raise ValidationError(_("A user without a password cannot be made to change it"))
        return cleaned
