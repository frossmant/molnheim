"""The one-time code of a sign-in (the switch in Administration, Settings, Login).

A user with a confirmed TOTP device must enter a valid code; one without a device signs in with the
password alone. The device is chosen by the server: a posted device id is ignored (django-otp checks
neither its confirmed status nor its type). The login page asks for the password first (SignIn) and,
only from a user with a device, for the code on a page of its own (sign_in_code). A native client
sends both at once (SingleDeviceOTPForm).
"""

import re
import secrets
import time

from axes.handlers.proxy import AxesProxyHandler
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.signals import user_login_failed
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect, render, resolve_url
from django.db import transaction
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django_otp.forms import OTPAuthenticationForm, OTPAuthenticationFormMixin
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.forms import BoundedUsernameMixin, LoginForm
from accounts.models import RecoveryCode
from appsettings.settings import switched_on

from .lockout import lockout_response
from .setup import SetupLoginView

PENDING = "sign_in_code"  # the session's note of a password that was right
PENDING_SECONDS = 600


def confirmed_devices(user):
    return TOTPDevice.objects.filter(user=user, confirmed=True)


LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # none that is taken for another
RECOVERY = re.compile(r"[a-z0-9]{5}-?[a-z0-9]{5}")
CODES = 10


def _digest(user, code):
    return salted_hmac("accounts.recovery", f"{user.pk}:{code.replace('-', '')}", algorithm="sha256").hexdigest()


def new_codes(user):
    """Ten codes in place of those the user had; told once, as only their digests are kept."""
    codes = ["".join(secrets.choice(LETTERS) for _n in range(5)) + "-" + "".join(secrets.choice(LETTERS) for _n in range(5)) for _n in range(CODES)]
    with transaction.atomic():
        RecoveryCode.objects.filter(user=user).delete()
        RecoveryCode.objects.bulk_create(RecoveryCode(user=user, digest=_digest(user, code)) for code in codes)
    return codes


def recovers(user, code):
    """Whether it is one of the user's recovery codes, which is used up by it."""
    return bool(RecoveryCode.objects.filter(user=user, digest=_digest(user, code)).delete()[0])


def proves(user, code):
    """Whether the code is of the user's app now, or a recovery code, for a change of the two-factor sign-in itself."""
    code = code.replace(" ", "").lower()
    if RECOVERY.fullmatch(code):
        return recovers(user, code)
    with transaction.atomic():
        device = confirmed_devices(user).select_for_update().order_by("id").first()
        return device is not None and device.verify_is_allowed()[0] and device.verify_token(code)


class SingleDevice(OTPAuthenticationFormMixin):
    # the errors this form can give, here so that the panel's catalogs translate them
    otp_error_messages = dict(
        OTPAuthenticationFormMixin.otp_error_messages,
        token_required=_("Please enter your OTP token."),
        invalid_token=_("Invalid token. Please make sure you have entered it correctly."),
        n_failed_attempts=ngettext_lazy(
            "Verification temporarily disabled because of %(failure_count)d failed attempt, please try again soon.",
            "Verification temporarily disabled because of %(failure_count)d failed attempts, please try again soon.",
            "failure_count",
        ),
        verification_not_allowed=_("Verification of the token is currently disabled"),
    )

    def _confirmed_totp(self, user, for_verify=False):
        """The user's oldest confirmed TOTP device, or None. With for_verify
        the row is locked (select_for_update) so the token's replay and
        throttling counters cannot race; call it only inside clean_otp's
        transaction."""
        devices = confirmed_devices(user)
        if for_verify:
            devices = devices.select_for_update()
        return devices.order_by("id").first()

    def _chosen_device(self, user):
        # Ignore a posted otp_device: it is verified within clean_otp's
        # transaction, where the lock belongs.
        return self._confirmed_totp(user, for_verify=True)

    def clean_otp(self, user):
        if user is not None and self._confirmed_totp(user) is None:
            return  # no confirmed device: the password is the only factor
        code = (self.cleaned_data.get("otp_token") or "").strip().lower()
        try:
            if user is not None and RECOVERY.fullmatch(code):
                if not recovers(user, code):
                    raise ValidationError(self.otp_error_messages["invalid_token"], code="invalid_token")
                user.otp_device = self._confirmed_totp(user)
                return None
            return super().clean_otp(user)
        except ValidationError:
            # a wrong code is a failed login: counted by django-axes and logged
            user_login_failed.send(sender=__name__, credentials={"username": user.get_username()}, request=self.request)
            raise


class SingleDeviceOTPForm(BoundedUsernameMixin, SingleDevice, OTPAuthenticationForm):
    """Password and code at once, for a native client."""


class CodeForm(SingleDevice, forms.Form):
    """The code alone, of a user whose password was right."""
    otp_token = forms.CharField(max_length=16)

    def __init__(self, request, user, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.request, self.user = request, user

    def clean_otp_token(self):
        return self.cleaned_data["otp_token"].replace(" ", "")

    def clean(self):
        if self.cleaned_data.get("otp_token"):
            self.clean_otp(self.user)
        return self.cleaned_data


class SignIn(SetupLoginView):
    """The password. A user with a device is not signed in by it: the session notes that it was right,
    for a few minutes, and the next page asks for the code."""
    template_name = "login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        user = form.get_user()
        if not switched_on("TWO_FACTOR") or not confirmed_devices(user).exists():
            return super().form_valid(form)
        self.request.session.cycle_key()  # not a key someone gave this browser before
        self.request.session[PENDING] = {
            "user": user.pk, "backend": user.backend, "hash": user.get_session_auth_hash(),
            "next": self.get_redirect_url(), "until": int(time.time()) + PENDING_SECONDS}
        return redirect("accounts:sign_in_code")


def _pending(request):
    """The user whose password was right, or None once that is too old, or the password was changed since."""
    note = request.session.get(PENDING)
    if not note or note["until"] < time.time():
        return None, None
    user = get_user_model().objects.filter(pk=note["user"], is_active=True).first()
    if user is None or not constant_time_compare(note["hash"], user.get_session_auth_hash()):
        return None, None
    return user, note


@login_not_required
@sensitive_post_parameters("otp_token")
@csrf_protect
@never_cache
def sign_in_code(request):
    if not switched_on("TWO_FACTOR"):
        raise Http404
    if request.user.is_authenticated:
        return redirect(settings.LOGIN_REDIRECT_URL)
    user, note = _pending(request)
    if user is None:
        request.session.pop(PENDING, None)
        return redirect("accounts:login")
    credentials = {"username": user.get_username()}
    # a wrong code counts as a failed sign-in: the lock holds here as for the password
    if request.method == "POST" and not AxesProxyHandler.is_allowed(request, credentials):
        return lockout_response(request, None, credentials)
    form = CodeForm(request, user, request.POST if request.method == "POST" else None)
    if form.is_valid():
        del request.session[PENDING]
        login(request, user, backend=note["backend"])
        return redirect(note["next"] or resolve_url(settings.LOGIN_REDIRECT_URL))
    return render(request, "accounts/sign_in_code.html", {"form": form, "username": user.get_username()})
