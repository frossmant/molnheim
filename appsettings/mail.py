"""The SMTP relay the panel sends its mail through: that of its configuration (MOLNHEIM_EMAIL_*, config/local_settings.py), or the one an administrator
saved in the settings, which goes before it. Not encrypted, encrypted after STARTTLS, or encrypted from the start."""
import smtplib
import socket
import ssl
from dataclasses import dataclass

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.mail import EmailMessage
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import validate_email
from django.db import Error as DatabaseError
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from admin.decorators import needs
from logs.audit import audit

from .models import MailRelay

NONE, STARTTLS, TLS = "none", "starttls", "tls"
PORTS = {NONE: 25, STARTTLS: 587, TLS: 465}


@dataclass(frozen=True)
class Relay:
    host: str
    port: int
    security: str
    verify: bool
    user: str
    password: str
    sender: str


def configured():
    """The relay of the server's configuration, or None when there is none."""
    if not settings.EMAIL_HOST or settings.EMAIL_HOST == "smtp.gmail.com" and not settings.EMAIL_HOST_USER:  # the default: nobody set it up
        return None
    return Relay(settings.EMAIL_HOST, settings.EMAIL_PORT, TLS if settings.EMAIL_USE_SSL else STARTTLS if settings.EMAIL_USE_TLS else NONE,
                 getattr(settings, "EMAIL_VERIFY_CERTIFICATE", True), settings.EMAIL_HOST_USER, settings.EMAIL_HOST_PASSWORD, settings.DEFAULT_FROM_EMAIL)


def saved():
    try:
        return MailRelay.objects.filter(pk=1).first()
    except DatabaseError:
        return None


def current():
    """The relay mail goes through, or None."""
    row = saved()
    if row is None:
        return configured()
    return Relay(row.host, row.port, row.security, row.verify, row.user, row.password, row.sender or (row.user if "@" in row.user else settings.DEFAULT_FROM_EMAIL))


def ready():
    return current() is not None


class Backend(EmailBackend):
    """Django's, through the relay as it is set now."""

    def __init__(self, relay=None, fail_silently=False, **_kwargs):
        self.relay = relay or current()
        found = self.relay or Relay("", 25, NONE, True, "", "", "")
        super().__init__(host=found.host, port=found.port, username=found.user, password=found.password, use_tls=found.security == STARTTLS,
                         use_ssl=found.security == TLS, fail_silently=fail_silently, timeout=settings.EMAIL_TIMEOUT)

    @cached_property
    def ssl_context(self):
        context = ssl.create_default_context()
        if self.relay and not self.relay.verify:
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        return context

    def open(self):
        if self.relay is None and not self.connection:
            raise OSError(_("No mail server is set up: see Administration, Settings, E-mail"))
        return super().open()

    def send_messages(self, email_messages):
        for message in email_messages or ():
            if self.relay and message.from_email == settings.DEFAULT_FROM_EMAIL:
                message.from_email = self.relay.sender
        return super().send_messages(email_messages)


def reason(error, relay):
    """What went wrong in words an administrator can use."""
    text = str(error)
    if isinstance(error, smtplib.SMTPAuthenticationError):
        said = error.smtp_error.decode("utf-8", "replace") if isinstance(error.smtp_error, bytes) else str(error.smtp_error)
        return _("The mail server refused the user name or password: %(error)s") % {"error": " ".join(said.split())[:200]}
    if isinstance(error, smtplib.SMTPNotSupportedError):
        if "STARTTLS" in text:
            return _("The mail server offers no STARTTLS on this port: choose no encryption, or TLS from the start on its own port")
        return _("The mail server takes no user name here: leave it empty, or choose encryption first")
    if isinstance(error, ssl.SSLCertVerificationError):
        return _("The certificate of the mail server is not trusted: %(error)s") % {"error": error.verify_message}
    if isinstance(error, ssl.SSLError):
        return _("The mail server does not speak TLS from the start on this port: choose STARTTLS or no encryption, or another port")
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        text = "; ".join(" ".join(value[1].decode("utf-8", "replace").split()) if isinstance(value[1], bytes) else str(value[1]) for value in error.recipients.values())
        return _("The mail server does not take mail for this address: %(error)s") % {"error": text[:200]}
    if isinstance(error, smtplib.SMTPSenderRefused):
        return _("The mail server does not take mail from %(sender)s") % {"sender": relay.sender}
    if isinstance(error, smtplib.SMTPServerDisconnected):
        return _("The mail server closed the connection: it may want TLS from the start on this port")
    if isinstance(error, (TimeoutError, socket.timeout)):
        return _("The mail server does not answer")
    if isinstance(error, socket.gaierror):
        return _("There is no host of this name")
    if isinstance(error, ConnectionRefusedError):
        return _("Nothing listens on this port of the mail server")
    return text[:300] or type(error).__name__


# -- the settings ------------------------------------------------------------

class RelayForm(forms.ModelForm):
    class Meta:
        model = MailRelay
        fields = ["host", "port", "security", "verify", "user", "password", "sender"]
        labels = {"host": gettext_lazy("Mail server"), "port": gettext_lazy("Port"), "security": gettext_lazy("Encryption"), "verify": gettext_lazy("Verify the certificate"),
                  "user": gettext_lazy("User name"), "password": gettext_lazy("Password"), "sender": gettext_lazy("Sender")}
        help_texts = {"port": gettext_lazy("Usually 25 without encryption, 587 with STARTTLS and 465 with TLS."),
                      "user": gettext_lazy("Empty for a relay that knows the panel by its address."),
                      "verify": gettext_lazy("Turn it off only for a server with a certificate of its own making."),
                      "sender": gettext_lazy("The address mail comes from. Many relays take only their own domains.")}
        widgets = {"password": forms.PasswordInput(attrs={"autocomplete": "new-password"}), "sender": forms.TextInput(attrs={"placeholder": "molnheim@example.com"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.kept = self.instance.password
        if self.kept:
            self.fields["password"].widget.attrs["placeholder"] = _("Stored, leave empty to keep")
        self.fields["password"].strip = False
        self.fields["port"].min_value = 1

    def clean_host(self):
        from computes.validators import validate_hostname

        validate_hostname(self.cleaned_data["host"])
        return self.cleaned_data["host"]

    def clean_port(self):
        if not 1 <= self.cleaned_data["port"] <= 65535:
            raise forms.ValidationError(_("A port is a number from 1 to 65535"))
        return self.cleaned_data["port"]

    def clean_sender(self):
        from email.utils import parseaddr

        text = self.cleaned_data["sender"]
        if text:
            validate_email(parseaddr(text)[1])
        return text

    def clean(self):
        data = super().clean()
        if not data.get("user"):
            data["password"] = ""
        elif not data.get("password"):
            data["password"] = self.kept
            if self.kept and "host" in self.changed_data:  # the kept one is not sent to another server
                self.add_error("password", _("Write the password again for another mail server."))
        if not data.get("sender") and "@" not in (data.get("user") or "") and "sender" not in self.errors:
            self.add_error("sender", _("Write the address mail comes from."))
        return data

    def relay(self):
        data = self.cleaned_data
        return Relay(data["host"], data["port"], data["security"], data["verify"], data["user"], data["password"], data["sender"] or data["user"])


def form_for(data=None):
    """The form with what mail goes through now, also when that is the server's configuration."""
    row = saved()
    if row is None:
        found = configured()
        row = MailRelay(pk=1) if found is None else MailRelay(pk=1, host=found.host, port=found.port, security=found.security, verify=found.verify, user=found.user,
                                                               password=found.password, sender=found.sender)
    return RelayForm(data, instance=row)


def context(request, form=None):
    row, found = saved(), configured()
    return {"mail_form": form or form_for(), "mail_source": "saved" if row else "server" if found else "", "mail_server": found, "mail_to": request.user.email}


@sensitive_post_parameters("password")
@needs("manage_settings")
@require_POST
def save(request):
    """Saves the relay, or goes back to the server's configuration."""
    from .views import appsettings

    page = redirect(reverse("appsettings") + "?section=e-mail")
    if "forget" in request.POST:
        with audit(request, None, "Mail server", "use the server's configuration"):
            MailRelay.objects.filter(pk=1).delete()
        messages.success(request, _("Mail goes through the server's configuration again.") if configured() else _("The mail server was removed. The panel sends no mail."))
        return page
    form = form_for(request.POST)
    if not form.is_valid():
        return appsettings(request, mail_form=form)
    with audit(request, None, "Mail server", f"send through {form.cleaned_data['host']}:{form.cleaned_data['port']} ({form.cleaned_data['security']})"):
        form.instance.pk = 1
        form.save()
    messages.success(request, _("Mail server saved."))
    return page


@never_cache
@sensitive_post_parameters("password")
@needs("manage_settings")
@require_POST
def test(request):
    """Sends a mail with what the form says; nothing is saved."""
    form, address = form_for(request.POST), request.POST.get("to", "").strip()
    if not form.is_valid():
        return JsonResponse({"ok": False, "text": " ".join(f"{form.fields[name].label}: {' '.join(errors)}" for name, errors in form.errors.items() if name in form.fields)})
    try:
        validate_email(address)
    except forms.ValidationError:
        return JsonResponse({"ok": False, "text": _("Write the address the test goes to.")})
    relay = form.relay()
    message = EmailMessage(_("Molnheim: a test"), _("The panel can send mail through %(host)s.") % {"host": relay.host}, relay.sender, [address], connection=Backend(relay=relay))
    try:
        with audit(request, None, "Mail server", f"test {relay.host}:{relay.port} ({relay.security}) to {address}"):
            message.send()
    except (OSError, smtplib.SMTPException) as error:
        return JsonResponse({"ok": False, "text": reason(error, relay)})
    return JsonResponse({"ok": True, "text": _("The mail server took the test for %(address)s. Look whether it arrives. Nothing is saved yet.") % {"address": address}})
