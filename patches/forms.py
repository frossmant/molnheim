import ssl
import urllib.parse

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from operations.notify_forms import SecretField

from .models import PatchServer


class ServerForm(forms.ModelForm):
    password = SecretField(label=_("Password"))

    class Meta:
        model = PatchServer
        fields = ["url", "username", "password", "ca", "enabled", "installs"]
        labels = {"url": _("Address"), "username": _("User"), "ca": _("CA certificate"), "enabled": _("Read the patches every six hours"),
                  "installs": _("Install patches from the panel")}
        help_texts = {"url": _("Such as https://manager.example.com"),
                      "username": _("Make an API user for the panel there. It sees the systems that user sees. Read-only is enough while the panel installs nothing."),
                      "installs": _("Administrators can then have the server install patches on VMs and hosts. Its user there must not be read-only."),
                      "ca": _("PEM. Only when its certificate is signed by a CA the panel does not trust, as a new server's is. On the server: /srv/www/htdocs/pub/RHN-ORG-TRUSTED-SSL-CERT")}
        widgets = {"ca": forms.Textarea(attrs={"rows": 5, "spellcheck": "false", "class": "font-monospace small", "placeholder": "-----BEGIN CERTIFICATE-----"}),
                   "username": forms.TextInput(attrs={"autocomplete": "off"}), "url": forms.TextInput(attrs={"inputmode": "url"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.saved = (self.instance.url, self.instance.username, self.instance.password)
        self.initial.pop("password", None)
        if self.instance.password:
            self.fields["password"].widget.attrs["placeholder"] = _("Saved. Leave empty to keep it.")

    def clean_url(self):
        url = self.cleaned_data["url"].strip()
        try:
            parts = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
            port = parts.port
        except ValueError:
            parts = None
        if not parts or parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise ValidationError(_("Enter an address that starts with https://"))
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return f"https://{host}" + (f":{port}" if port else "")

    def clean_ca(self):
        text = self.cleaned_data["ca"].strip()
        if text:
            try:
                ssl.create_default_context(cadata=text)
            except (ssl.SSLError, ValueError):
                raise ValidationError(_("This is not a certificate in PEM format.")) from None
        return text

    def clean(self):
        data = super().clean()
        if not data.get("password") and "password" not in self.errors:
            url, _user, password = self.saved
            if password and url != data.get("url"):  # the saved one is not sent to another server
                self.add_error("password", _("Enter the password again: the address is another one."))
            elif not password:
                self.add_error("password", self.fields["password"].error_messages["required"])
            data["password"] = password
        return data
