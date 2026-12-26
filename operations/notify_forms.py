"""The forms of the notification targets: one for what they share, one for each kind's own settings."""
import json
import re
import string
import time
from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from computes.models import Cluster, Tag

from . import notify, snmp
from .events import EVENTS
from .models import NotifyTarget

HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.:_-]{0,252}[A-Za-z0-9])?")


class TargetForm(forms.ModelForm):
    events = forms.MultipleChoiceField(choices=[(slug, event.name) for slug, event in EVENTS.items()], required=False)
    tags = forms.MultipleChoiceField(label=_("Only VMs with a tag"), required=False, widget=forms.SelectMultiple(attrs={"data-searchable": "1"}),
                                     help_text=_("Events of a host are sent whatever its VMs' tags are."))
    language = forms.ChoiceField(label=_("Language"), required=False)

    class Meta:
        model = NotifyTarget
        fields = ["name", "enabled", "recoveries", "repeat", "quiet_from", "quiet_to", "clusters", "language", "address"]
        labels = {"clusters": _("Only hosts of these clusters")}
        widgets = {"clusters": forms.SelectMultiple(attrs={"data-searchable": "1"}),
                   **{name: forms.TimeInput(format="%H:%M", attrs={"type": "time"}) for name in ("quiet_from", "quiet_to")}}
        help_texts = {"repeat": _("The same event of the same VM or host is not sent again for this long. 0 sends each."),
                      "clusters": _("None chosen: every cluster, and what is of no host, such as sign-ins.")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["clusters"].queryset = Cluster.objects.all()
        names = set(Tag.objects.values_list("name", flat=True)) | set(self.instance.tags)
        self.fields["tags"].choices = [(name, name) for name in sorted(names)]
        self.fields["tags"].initial, self.fields["events"].initial = self.instance.tags, self.instance.events
        self.fields["language"].choices = [("", _("The panel's")), *settings.LANGUAGES]
        self.fields["repeat"].validators.append(_at_most_a_week)

    def clean(self):
        data = super().clean()
        start, end = data.get("quiet_from"), data.get("quiet_to")
        if "quiet_from" in data and "quiet_to" in data and ((start is None) != (end is None) or start is not None and start == end):
            self.add_error("quiet_to", _("Give two different times, or leave both empty."))
        return data

    def clean_address(self):
        return _url(self.cleaned_data["address"]).rstrip("/")

    def save(self, commit=True):
        self.instance.events, self.instance.tags = self.cleaned_data["events"], self.cleaned_data["tags"]
        self.instance.known = list(EVENTS)
        return super().save(commit)


def _at_most_a_week(value):
    if value > 10080:
        raise ValidationError(_("At most 10080 minutes, a week."))


class SecretField(forms.CharField):
    """What is not shown again: left empty, the one saved stays."""

    def __init__(self, **kwargs):
        super().__init__(widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}), max_length=2000, **{"required": False, **kwargs})


class ConfigForm(forms.Form):
    """The settings of a kind; needs: {field: (another field, its values)} it is asked for with only."""
    prefix = "to"
    needs = {}
    must = ()  # fields that may not be empty while they are asked for
    where = ""  # the field with the address the secrets are sent to

    def __init__(self, *args, saved=None, **kwargs):
        self.saved = saved or {}
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if isinstance(field, SecretField):
                if self.saved.get(name):
                    field.widget.attrs["placeholder"] = _("Saved. Leave empty to keep it.")
            elif name in self.saved:
                field.initial = self.saved[name]
            if name in self.needs:
                other, values = self.needs[name]
                field.widget.attrs.update({"data-needs": f"{self.prefix}-{other}", "data-needs-values": " ".join(values)})

    def asked(self, name):
        if name not in self.needs:
            return True
        other, values = self.needs[name]
        return self.asked(other) and str(self.cleaned_data.get(other)) in values

    def goes_elsewhere(self):
        """Whether what is sent goes to another server than the saved one: the secrets kept are not for that one."""
        def server(address):
            return urlsplit(address)[:2] if "://" in address else address

        there, before = self.cleaned_data.get(self.where), self.saved.get(self.where)
        return bool(there and before) and server(there) != server(before)

    def kept(self, name):
        """The saved secret, for one left empty; refused for another server: whoever may change the address must not get to read it there."""
        if self.saved.get(name) and self.asked(name) and name != self.where and self.goes_elsewhere():
            self.add_error(name, _("It is not sent to another server: write it again."))
            return ""
        return self.saved.get(name, "")

    def clean(self):
        data = super().clean()
        for name, field in self.fields.items():
            if isinstance(field, SecretField) and not data.get(name) and name not in self.errors:
                data[name] = self.kept(name)
            if name in self.must and self.asked(name) and not data.get(name) and name not in self.errors:
                self.add_error(name, field.error_messages["required"])
        return data

    def config(self):
        """What the target keeps: of what is asked for with the choices made."""
        return {name: self.cleaned_data[name] for name in self.fields if self.asked(name)}

    def clean_host(self):
        if not HOST.fullmatch(self.cleaned_data["host"]):
            raise ValidationError(_("Enter a host name or an address."))
        return self.cleaned_data["host"]


def _verify():
    return forms.BooleanField(label=_("Verify the certificate"), required=False, initial=True,
                              help_text=_("Turn it off for a server with a certificate of its own making only."))


def _url(value):
    value = value.strip()
    if value and (not re.fullmatch(r"https?://[^\s/@]+(/\S*)?", value)):
        raise ValidationError(_("Enter an http or https address without a user name or password in it."))
    return value


class RocketChatForm(ConfigForm):
    way = forms.ChoiceField(label=_("Send as"), choices=[("api", _("A bot user (REST API)")), ("webhook", _("An incoming webhook"))], widget=forms.RadioSelect,
                            initial="api", help_text=_("A bot can write to several channels. A webhook has the channel chosen in Rocket.Chat."))
    server = forms.CharField(label=_("Server"), max_length=300, required=False, widget=forms.TextInput(attrs={"placeholder": "https://chat.example.com"}))
    user_id = forms.CharField(label=_("User ID"), max_length=100, required=False,
                              help_text=_("Of the bot user: its My Account, Personal Access Tokens page shows it with the token."))
    token = SecretField(label=_("Personal access token"), help_text=_("Made with Ignore two factor authentication, or it is refused."))
    url = SecretField(label=_("Webhook address"), help_text=_("Workspace, Integrations, New, Incoming. Turn on Enabled there."))
    channels = forms.CharField(label=_("Channels"), max_length=500, required=False, widget=forms.TextInput(attrs={"placeholder": "#ops, #backups, @tommy"}),
                               help_text=_("Separated by commas; @name writes to a user. The bot must be in the channel. A webhook may write to another "
                                           "channel only when it is allowed to in Rocket.Chat; leave it empty for its own."))
    mention = forms.CharField(label=_("Mention on critical events"), max_length=100, required=False, widget=forms.TextInput(attrs={"placeholder": "@here"}))
    alias = forms.CharField(label=_("Shown as"), max_length=60, required=False,
                            help_text=_("Needs the permission message-impersonate; empty: the bot's or the webhook's own name."))
    emoji = forms.CharField(label=_("Emoji as its picture"), max_length=40, required=False, widget=forms.TextInput(attrs={"placeholder": ":sailboat:"}))
    verify = _verify()
    needs = {"server": ("way", ["api"]), "user_id": ("way", ["api"]), "token": ("way", ["api"]), "url": ("way", ["webhook"])}
    must = ("server", "user_id", "token", "url")
    where = "server"

    def clean_server(self):
        return _url(self.cleaned_data["server"]).rstrip("/")

    def clean_url(self):
        return _url(self.cleaned_data["url"])

    def clean(self):
        data = super().clean()
        channels = [part.strip() for part in data.get("channels", "").split(",") if part.strip()]
        if data.get("way") == "api" and not channels and "channels" not in self.errors:
            self.add_error("channels", _("Name at least one channel or user."))
        if any(not re.fullmatch(r"[#@]?[\w.-]+", part) for part in channels):
            self.add_error("channels", _("Write the channels as #name and the users as @name."))
        return data


SAMPLE = '{"title": "$subject", "message": "$text", "severity": "$level", "host": "$host", "vm": "$vm"}'


class WebhookForm(ConfigForm):
    url = SecretField(label=_("Address"), help_text=_("An http or https address. It is not shown again: many hold a secret."))
    format = forms.ChoiceField(label=_("Format"), choices=[("json", _("JSON with every field")), ("slack", _("Slack or Mattermost message")), ("own", _("JSON of your own"))])
    body = forms.CharField(label=_("The JSON to send"), max_length=8000, required=False, widget=forms.Textarea(attrs={"rows": 6, "class": "font-monospace", "spellcheck": "false"}),
                           initial=SAMPLE, help_text=_("Within quotes: $subject, $text, $event, $name, $level, $time, $host, $vm, $uuid, $user, $url. Without: $resolved."))
    method = forms.ChoiceField(label=_("Method"), choices=[("POST", "POST"), ("PUT", "PUT")])
    headers = forms.CharField(label=_("More headers"), max_length=2000, required=False, widget=forms.Textarea(attrs={"rows": 2, "class": "font-monospace", "spellcheck": "false"}),
                              help_text=_("One a line, as Authorization: Bearer … They are not shown again; leave it empty to keep them."))
    secret = SecretField(label=_("Signing secret"), help_text=_("The header X-Molnheim-Signature then has the HMAC-SHA256 of the body, so the receiver knows it is from here."))
    verify = _verify()
    needs = {"body": ("format", ["own"])}
    must = ("url", "body")
    where = "url"

    def __init__(self, *args, saved=None, **kwargs):
        super().__init__(*args, saved=saved, **kwargs)
        if self.saved.get("headers"):  # a token, mostly
            self.fields["headers"].initial = ""
            self.fields["headers"].widget.attrs["placeholder"] = _("Saved. Leave empty to keep it.")

    def clean_url(self):
        return _url(self.cleaned_data["url"])

    def clean_headers(self):
        text = self.cleaned_data["headers"].replace("\r\n", "\n").strip()
        for line in text.splitlines():
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+:[\t\x20-\x7e]+", line):
                raise ValidationError(_("Write each header as Name: value."))
        return text

    def clean(self):
        data = super().clean()
        if not data.get("headers") and "headers" not in self.errors:
            data["headers"] = self.kept("headers")
        return data

    def clean_body(self):
        body = self.cleaned_data["body"]
        if self.data.get(self.add_prefix("format")) == "own" and body:
            try:
                json.loads(string.Template(body).safe_substitute(resolved="false"))
            except ValueError as error:
                raise ValidationError(_("This is not valid JSON: %(error)s"), params={"error": error}) from None
        return body


class EmailForm(ConfigForm):
    to = forms.CharField(label=_("Addresses"), max_length=1000, help_text=_("Separated by commas. The mail server is set in Administration, Settings, E-mail."))
    prefix_text = forms.CharField(label=_("Subject starts with"), max_length=60, required=False, initial="Molnheim:")

    def __init__(self, *args, saved=None, **kwargs):
        saved = dict(saved or {})
        if "prefix" in saved:
            saved["prefix_text"] = saved["prefix"]
        super().__init__(*args, saved=saved, **kwargs)

    def clean_to(self):
        addresses = [part.strip() for part in self.cleaned_data["to"].split(",") if part.strip()]
        for address in addresses:
            validate_email(address)
        if not addresses:
            raise ValidationError(self.fields["to"].error_messages["required"])
        return ", ".join(addresses)

    def config(self):
        return {"to": self.cleaned_data["to"], "prefix": self.cleaned_data["prefix_text"]}


class SyslogForm(ConfigForm):
    host = forms.CharField(label=_("Server"), max_length=253)
    port = forms.IntegerField(label=_("Port"), min_value=1, max_value=65535, initial=514, help_text=_("514, or 6514 with TLS."))
    transport = forms.ChoiceField(label=_("Over"), choices=[("udp", "UDP"), ("tcp", "TCP"), ("tls", "TLS")], help_text=_("UDP does not tell whether a message arrived."))
    verify = _verify()
    format = forms.ChoiceField(label=_("Format"), choices=[("rfc5424", _("RFC 5424, with every field")), ("rfc3164", _("RFC 3164, for older servers"))])
    facility = forms.ChoiceField(label=_("Facility"), choices=[(name, name) for name in notify.FACILITIES], initial="local0")
    app = forms.CharField(label=_("Program name"), max_length=48, initial="molnheim")
    needs = {"verify": ("transport", ["tls"])}

    def clean_app(self):
        if not re.fullmatch(r"[\x21-\x7e]+", self.cleaned_data["app"]):
            raise ValidationError(_("Letters, digits and signs without spaces only."))
        return self.cleaned_data["app"]


class SnmpForm(ConfigForm):
    host = forms.CharField(label=_("Trap receiver"), max_length=253)
    port = forms.IntegerField(label=_("Port"), min_value=1, max_value=65535, initial=162)
    version = forms.ChoiceField(label=_("Version"), choices=[("2c", "v2c"), ("3", "v3")], help_text=_("v2c is not encrypted: use it on a network you trust."))
    community = SecretField(label=_("Community"))
    user = forms.CharField(label=_("User"), max_length=32, required=False)
    auth = forms.ChoiceField(label=_("Authentication"), choices=[("", pgettext_lazy("SNMP", "None")), *((name, name) for name in snmp.AUTH)], required=False, initial="SHA-256")
    auth_key = SecretField(label=_("Authentication password"), help_text=_("At least 8 characters."))
    private = forms.ChoiceField(label=_("Encryption"), choices=[("", pgettext_lazy("SNMP", "None")), ("AES", "AES-128")], required=False, initial="AES")
    private_key = SecretField(label=_("Encryption password"), help_text=_("At least 8 characters."))
    oid = forms.CharField(label=_("OID below which the traps are"), max_length=120, initial="1.3.6.1.4.1.8072.9999.9999.77",
                          help_text=_("Net-SNMP's number for private use. Put your organization's own here if it has one."))
    needs = {"community": ("version", ["2c"]), "user": ("version", ["3"]), "auth": ("version", ["3"]), "auth_key": ("auth", list(snmp.AUTH)),
             "private": ("auth", list(snmp.AUTH)), "private_key": ("private", ["AES"])}
    must = ("community", "user", "auth_key", "private_key")
    where = "host"

    def clean_oid(self):
        text = self.cleaned_data["oid"].strip().lstrip(".")
        if not snmp.OID_TEXT.fullmatch(text) or not text.startswith("1.3.") or any(int(part) > 0xFFFFFFFF for part in text.split(".")):
            raise ValidationError(_("Write an OID that starts with 1.3, as 1.3.6.1.4.1.8072.9999.9999.77."))
        return text

    def clean(self):
        data = super().clean()
        for name in ("auth_key", "private_key"):
            if self.asked(name) and data.get(name) and len(data[name]) < 8:
                self.add_error(name, _("At least 8 characters."))
        return data

    def config(self):
        # the time of a v3 sender's engine never goes back: it is that since the first save
        return {**super().config(), "since": self.saved.get("since") or int(time.time())}


class BrowserForm(ConfigForm):
    """It has nothing to set: each user turns it on in their own browser."""


FORMS = {"browser": BrowserForm, "rocketchat": RocketChatForm, "webhook": WebhookForm, "email": EmailForm, "syslog": SyslogForm, "snmp": SnmpForm}
