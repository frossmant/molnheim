"""The regular login URL doubles as the first-run wizard for Docker."""
import os
import secrets
import json
from tempfile import NamedTemporaryFile
from zoneinfo import available_timezones

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.forms import BaseUserCreationForm
from django.contrib.auth.models import User
from django.contrib.auth.views import LoginView
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters

from computes.from_env import CONN_SSH
from computes.models import Compute
from computes.ssh import trusted_host
from computes.validators import validate_hostname, validate_login
from appsettings.settings import switched_on

from .models import Passkey, UserAttributes


class SetupForm(BaseUserCreationForm):
    token = forms.CharField(label=_("Setup token"), widget=forms.PasswordInput(attrs={"autocomplete": "off"}))
    hostname = forms.CharField(label=_("Panel hostname or IPv4 address"), required=False,
                               max_length=253, validators=[validate_hostname])
    timezone = forms.ChoiceField(label=_("Time zone"))
    compute = forms.CharField(label=_("KVM hostname or IPv4 address"), required=False,
                              max_length=64, validators=[validate_hostname])
    login = forms.CharField(label=_("SSH user"), max_length=32, required=False, initial="root", validators=[validate_login])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["timezone"].choices = [(zone, zone) for zone in sorted(available_timezones())]
        self.fields["timezone"].disabled = bool(os.getenv("MOLNHEIM_TIMEZONE"))
        self.fields["hostname"].disabled = bool(os.getenv("MOLNHEIM_HOSTNAME"))
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select" if isinstance(field, forms.ChoiceField) else "form-control"

    def clean(self):
        data = super().clean()
        if (os.getenv("MOLNHEIM_REQUIRE_HOST_KEY") == "1" and data.get("compute") and "login" in data
                and not trusted_host(data["compute"], data["login"] or "root")):
            self.add_error("compute", _("Verify the SSH host key and login or leave this field empty."))
        return data

    def clean_compute(self):
        value = self.cleaned_data["compute"]
        if value and (Compute.objects.filter(name=value).exists() or Compute.objects.filter(hostname=value).exists()):
            raise forms.ValidationError(_("This host is already registered. Leave this field empty."))
        return value


def finish_setup(form, pending, path):
    # Recheck the original credential under a write lock. Only the first
    # successful submit can activate this specific placeholder account.
    with transaction.atomic():
        admin = User.objects.select_for_update().filter(
            pk=pending.pk, password=pending.password, is_active=False, is_superuser=True,
            userattributes__must_change_password=True,
        ).first()
        if not admin:
            return False
        data = form.cleaned_data
        admin.username = data["username"]
        admin.set_password(data["password1"])
        admin.is_active = True
        admin.save(update_fields=["username", "password", "is_active"])
        UserAttributes.objects.filter(user=admin).update(must_change_password=False)
        if data["compute"]:
            Compute.objects.create(name=data["compute"], hostname=data["compute"], login=data["login"] or "root",
                                   password="", type=CONN_SSH)
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temp:
            json.dump({"hostname": data["hostname"], "timezone": data["timezone"]}, temp)
        os.replace(temp.name, path.with_name("setup.json"))
        transaction.on_commit(lambda: path.unlink(missing_ok=True))
    return True


@method_decorator([login_not_required, sensitive_post_parameters(), never_cache, csrf_protect], name="dispatch")
class SetupLoginView(LoginView):
    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs, single_sign_on=bool(settings.OIDC),
                                        single_sign_on_name=settings.OIDC.get("name") or _("single sign-on"),
                                        has_passkeys=switched_on("PASSKEYS") and Passkey.objects.exists())

    def dispatch(self, request, *args, **kwargs):
        path = settings.BASE_DIR / "config" / "setup_token"
        if not path.is_file():
            return super().dispatch(request, *args, **kwargs)
        pending = User.objects.filter(is_active=False, is_superuser=True, userattributes__must_change_password=True).first()
        if not pending or User.objects.exclude(pk=pending.pk).exists():
            return super().dispatch(request, *args, **kwargs)
        initial = {"username": pending.username, "timezone": settings.TIME_ZONE,
                   "hostname": os.getenv("MOLNHEIM_HOSTNAME", "")}
        form = SetupForm(initial=initial, instance=pending)
        if request.method == "POST":
            supplied = request.POST.get("token", "").strip()
            try:
                token = path.read_text().strip()
            except FileNotFoundError:
                return redirect("accounts:login")
            if not token or not secrets.compare_digest(supplied.encode(), token.encode()) or not pending.check_password(token):
                form = SetupForm({}, initial=initial, instance=pending)
                form.errors.clear()
                form.add_error("token", _("Check the setup token and try again."))
            else:
                form = SetupForm(request.POST, initial=initial, instance=pending)
                if form.is_valid():
                    try:
                        if finish_setup(form, pending, path):
                            messages.success(request, _("Setup complete. Sign in with your new administrator account."))
                        return redirect("accounts:login")
                    except IntegrityError:
                        form.add_error(None, _("The account or host already exists. Review your settings."))
        return render(request, "accounts/setup.html", {"form": form})
