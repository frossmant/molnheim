import re

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from .models import Ups

SERVER = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.:_-]{0,251}[A-Za-z0-9])?")
UNIT = re.compile(r"[A-Za-z0-9_.-]{1,64}")


class UpsForm(forms.ModelForm):
    class Meta:
        model = Ups
        fields = ["name", "server", "port", "unit", "enabled", "hosts", "after", "left", "guest", "power_off"]
        labels = {"name": _("Name"), "server": _("NUT server"), "port": _("Port"), "unit": _("Name of the UPS there"), "enabled": _("Read it every minute"),
                  "hosts": _("Hosts it feeds"), "after": _("Shut down after minutes on battery"), "left": _("Or when the battery lasts for fewer minutes than"),
                  "guest": _("Seconds each VM has to shut down"), "power_off": _("Power off the hosts too")}
        help_texts = {
            "server": _("What the UPS's USB cable goes to. A Synology or QNAP NAS is one once its UPS server is on; allow the panel's address there."),
            "unit": _("Synology calls it ups, QNAP qnapups."),
            "hosts": _("Their VMs are shut down. A host with two UPSes stops only when both say so. None chosen: the panel only tells of power cuts."),
            "after": _("0: not by the time. Choose less than the NAS itself waits, or the storage and the panel go before the VMs."),
            "left": _("As the UPS estimates it. 0: not by it."),
            "power_off": _("Over SSH, after their VMs. Its user must be root, or allowed to by sudo. Set the hosts' BIOS to start when power comes back."),
        }
        widgets = {"hosts": forms.SelectMultiple(attrs={"data-searchable": "1"}), "server": forms.TextInput(attrs={"placeholder": "nas.example.com", "autocomplete": "off"})}

    def clean_server(self):
        server = self.cleaned_data["server"].strip()
        if not SERVER.fullmatch(server):
            raise ValidationError(_("Enter a host name or an IP address."))
        return server

    def clean_unit(self):
        unit = self.cleaned_data["unit"].strip()
        if not UNIT.fullmatch(unit):
            raise ValidationError(_("Only letters, digits, dots, hyphens and underscores."))
        return unit

    def clean(self):
        data = super().clean()
        if data.get("hosts") and data.get("after") == 0 and data.get("left") == 0:
            raise ValidationError(_("Choose when to shut down: by the time on battery, by what the battery still lasts, or both."))
        return data
