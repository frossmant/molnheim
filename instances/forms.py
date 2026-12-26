import re

from appsettings.settings import switched_on
from django import forms
from django.conf import settings
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext_lazy as _

from .models import Flavor
from .utils import nic_macs


class FlavorForm(forms.ModelForm):
    # the units the create form fills in from a flavor
    memory = forms.IntegerField(label=_("Memory (MiB)"), min_value=1)
    vcpu = forms.IntegerField(label=_("vCPUs"), min_value=1)
    disk = forms.IntegerField(label=_("Disk (GiB)"), min_value=1)

    class Meta:
        model = Flavor
        fields = ("label", "memory", "vcpu", "disk")

    def clean_label(self):
        label = self.cleaned_data["label"]
        if Flavor.objects.filter(cluster_id=self.instance.cluster_id, label=label).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError(_("This cluster already has a flavor with this label."))
        return label


def console_seen(console_type, listener, keymap, passwd):
    """The fingerprint of the console settings a page shows, which it sends
    back: a page opened before another change would undo it."""
    return salted_hmac("instances.console_seen", repr((console_type, listener, keymap, passwd)), algorithm="sha256").hexdigest()


class ConsoleForm(forms.Form):
    console_type = forms.ChoiceField(
        label=_("Console type"), required=False, widget=forms.Select(attrs={"class": "form-select"})
    )
    password_action = forms.ChoiceField(
        label=_("Password"),
        choices=[
            ("keep", _("Keep the password")),
            ("generate", _("Generate a new one")),
            ("set", _("Set a new one")),
            ("none", _("No password")),
        ],
        widget=forms.RadioSelect(attrs={"class": "form-check-input"}),
    )
    password = forms.CharField(
        label=_("New password"),
        widget=forms.PasswordInput(attrs={"class": "form-control", "autocomplete": "new-password"}),
        required=False,
        strip=False,
    )
    seen = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, instance, is_superuser, **kwargs):
        # the VM's settings as the initial values: a save changes only the fields edited
        self.instance = instance
        self.is_superuser = is_superuser
        listener = instance.config_console_listener_address
        kwargs["initial"] = {
            "console_type": instance.config_console_type,
            "listen_on": listener,
            "password_action": "keep",
            "keymap": instance.config_console_keymap or "auto",
        }
        kwargs["initial"]["seen"] = console_seen(*(kwargs["initial"][k] for k in ("console_type", "listen_on", "keymap")),
                                                 instance.config_console_passwd)
        super(ConsoleForm, self).__init__(*args, **kwargs)
        types = [("vnc", "VNC")]
        if switched_on("SERIAL_CONSOLE"):
            types.append(("pty", _("Serial (xterm; the guest needs a getty on ttyS0)")))
        # a type the panel does not create (SPICE) is offered, so a save keeps it
        if instance.config_console_type not in (None, "pty", "vnc"):
            types.append((instance.config_console_type, instance.config_console_type.upper()))
        self.fields["console_type"].choices = types
        # the VNC settings are shown and saved while the console is VNC; a
        # switch to Serial ignores them
        if "pty" in (instance.config_console_type, self.data.get("console_type")):
            del self.fields["password_action"], self.fields["password"]
            return
        keymap_choices = [("auto", _("Auto"))] + list((c, c) for c in settings.QEMU_KEYMAPS)
        # Only administrators choose the listen address: beyond localhost the
        # console is reachable from the network. A disabled field ignores
        # posted values.
        listeners = list(settings.QEMU_CONSOLE_LISTENER_ADDRESSES)
        # an address set elsewhere (the XML editor) is offered, so a save keeps it
        if listener and listener not in dict(listeners):
            listeners.append((listener, listener))
        self.fields["listen_on"] = forms.ChoiceField(
            label=_("Listen on"),
            choices=listeners,
            disabled=not is_superuser,
            required=is_superuser,
            widget=forms.Select(attrs={"class": "form-select"}),
        )
        self.fields["keymap"] = forms.ChoiceField(
            label=_("Keymap"), choices=keymap_choices, widget=forms.Select(attrs={"class": "form-select"})
        )

    def clean(self):
        data = super().clean()
        if data.get("seen") != self.initial["seen"]:
            raise forms.ValidationError(_("The console settings were changed meanwhile; check them and save again."))
        action = data.get("password_action")
        if action == "set":
            password = data.get("password", "")
            if not password:
                self.add_error("password", _("Enter the new password."))
            # VNC takes 8 bytes, and the browser console sends only ASCII as typed
            elif (data.get("console_type") or self.initial["console_type"]) == "vnc" and (
                    len(password) > 8 or not all(" " <= c <= "~" for c in password)):
                self.add_error("password", _("A VNC password takes up to 8 letters, digits or symbols, without accents."))
            elif not password.isprintable():  # a SPICE password
                self.add_error("password", _("A password takes no line breaks or other control characters."))
        # refused before anything is saved; a new console type gets an address listener
        if ("listen_on" in self.changed_data and data.get("console_type") in ("", self.initial["console_type"])
                and self.instance.proxy.get_console_listen_type(config=True) in ("network", "socket", "none")):
            self.add_error("listen_on", _("The console listens on no address (on a network, a socket or nowhere); "
                                          "change it in the XML editor"))
        # A console that listens beyond localhost (set by an administrator)
        # keeps its password unless an administrator removes it.
        if action == "none" and not self.is_superuser and not self.instance.proxy.console_listens_locally():
            self.add_error(
                "password_action",
                _("The console listens beyond localhost; only an administrator can remove its password."),
            )
        return data


SIZE_UNITS = {"MB": 1, "GB": 1024, "TB": 1048576}
GUEST_PROFILES = (
    ("linux", _("Other Linux")),
    ("windows2022", "Microsoft Windows Server 2022"),
    ("windows2025", "Microsoft Windows Server 2025"),
    ("windows", _("Other Windows")),
    ("leap15", "openSUSE Leap 15"), ("leap16", "openSUSE Leap 16"),
    ("sles15", "SUSE SLES 15"), ("sles16", "SUSE SLES 16"),
    ("rhel8", "Red Hat RHEL 8"), ("rhel9", "Red Hat RHEL 9"), ("rhel10", "Red Hat RHEL 10"),
    ("ubuntu2610", "Canonical Ubuntu 26.10"), ("ubuntu26041", "Canonical Ubuntu 26.04.1"),
)


def wizard_size(value, unit, disk=False):
    """Use whole MiB, returning GiB for the existing disk creation job."""
    amount = forms.DecimalField(max_digits=32, decimal_places=20).clean(value)
    if unit not in SIZE_UNITS:
        raise forms.ValidationError(_("Choose MB, GB or TB."))
    mib = amount * SIZE_UNITS[unit]
    if mib < 1:
        raise forms.ValidationError(_("Ensure this value is greater than or equal to 1 MB."))
    if mib != int(mib) or mib > 99999999 * 1024:
        raise forms.ValidationError(_("Choose a size in whole MB up to 99999999 GB."))
    if not disk:
        return int(mib)
    return int(mib) // 1024 if mib % 1024 == 0 else int(mib) / 1024


class NewVMForm(forms.Form):
    """The new VM form (create_instance_w2.html); the API takes CreateInstanceSerializer."""

    name = forms.CharField(label=_("Name"), max_length=64)
    # empty: the machine's own, for an architecture with no firmware choice
    firmware = forms.CharField(label=_("Firmware"), max_length=64, required=False)
    # an emulated TPM 2.0, as Windows 11 needs
    tpm = forms.BooleanField(label=_("TPM 2.0"), required=False)
    vcpu = forms.IntegerField(label=_("vCPUs"), min_value=1)
    # a mode of libvirt's (host-model, host-passthrough, maximum) or a CPU model's name
    vcpu_mode = forms.CharField(label=_("CPU mode"), max_length=64)
    disk = forms.IntegerField(label=_("Disk"), required=False)
    units = tuple((unit, unit[0] + "iB") for unit in SIZE_UNITS)  # as the API and the tests send them, and as they are shown
    guest_profile = forms.ChoiceField(label=_("Operating system"), choices=GUEST_PROFILES, required=False, initial="linux")
    memory = forms.CharField(label=_("Current RAM"), max_length=40)
    max_memory = forms.CharField(label=_("Maximum RAM"), max_length=40, required=False)

    def clean_max_memory(self):
        value = self.cleaned_data["max_memory"]
        if not value:
            return self.cleaned_data.get("memory")
        maximum = wizard_size(value, self.data.get("max_memory_unit", "MB"))
        if maximum < self.cleaned_data.get("memory", 0):
            raise forms.ValidationError(_("Maximum RAM must be at least current RAM."))
        return maximum

    def clean_memory(self):
        return wizard_size(self.cleaned_data["memory"], self.data.get("memory_unit", "MB"))

    def clean_hdd_size(self):
        value = self.cleaned_data["hdd_size"]
        return wizard_size(value, self.data.get("disk_unit", "GB"), True) if value else None

    networks = forms.CharField(label=_("Add networks"), max_length=256)
    nwfilter = forms.CharField(label=_("Network filter"), max_length=256, required=False)
    net_model = forms.CharField(label=_("NIC type"), max_length=256, required=False)
    storage = forms.CharField(label=_("Storage pool"), max_length=256, required=False)
    template = forms.CharField(label=_("Template volume"), max_length=256, required=False)
    template_pool = forms.CharField(label=_("Template pool"), max_length=256, required=False)
    images = forms.CharField(label=_("Volumes"), max_length=256, required=False)  # existing volumes, each "pool/volume"
    cache_mode = forms.CharField(label=_("Disk cache mode"), max_length=16)
    hdd_size = forms.CharField(label=_("Size"), max_length=40, required=False)
    meta_prealloc = forms.BooleanField(label=_("Preallocate metadata (qcow2)"), required=False)
    virtio = forms.BooleanField(label=_("VirtIO devices"), required=False, initial=True)
    qemu_ga = forms.BooleanField(label=_("Guest agent"), required=False)
    mac = forms.CharField(label=_("MAC address"), max_length=255, required=False)  # one per NIC, comma separated
    add_cdrom = forms.CharField(label=_("CD-ROM"), max_length=16)
    import_pool = forms.CharField(label=_("Import method"), max_length=128, required=False)
    cloud_hostname = forms.CharField(label=_("Cloud-init hostname"), max_length=63, required=False)
    cloud_identity_id = forms.CharField(label=_("SSH public key"), max_length=20, required=False)
    cloud_template = forms.CharField(label=_("Cloud-init template"), max_length=20, required=False)
    cloud_init = forms.BooleanField(label=_("Cloud-init seed"), required=False)
    add_input = forms.CharField(label=_("Input device"), max_length=16)
    video = forms.CharField(label=_("Video"), max_length=16)
    listener_addr = forms.ChoiceField(label=_("Console access"), choices=settings.QEMU_CONSOLE_LISTENER_ADDRESSES)

    def clean_name(self):
        name = self.cleaned_data["name"]
        have_symbol = re.match("^[a-zA-Z0-9._-]+$", name)
        if not have_symbol:
            raise forms.ValidationError(
                _(
                    "The name of the virtual machine must not contain any special characters"
                )
            )
        return name

    def clean(self):
        # one MAC per NIC at most, each a MAC address, as the job checks
        cleaned = super().clean()
        if hasattr(self.data, "getlist"):
            sizes = self.data.getlist("extra_disk")
            units = self.data.getlist("extra_unit") or ["GB"] * len(sizes)
            try:
                if len(units) != len(sizes) or len(sizes) > 15:
                    raise forms.ValidationError(_("Check the additional disks and their units."))
                cleaned["extra_disks"] = [wizard_size(v, u, True) for v, u in zip(sizes, units)]
                cleaned["extra_disks"] = [str(s) if isinstance(s, int) else s for s in cleaned["extra_disks"]]
            except forms.ValidationError as err:
                self.add_error("hdd_size", err)
        try:
            nic_macs(cleaned.get("mac") or "", cleaned.get("networks") or "")
        except ValueError as err:
            self.add_error("mac", str(err))
        return cleaned
