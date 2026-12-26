"""What stands between a signed-in user and the panel: an account whose last day passed, a password
to change, a one-time code to set up. The pages (accounts.middleware), API tokens (accounts.auth) and
native clients (accounts.devices) all ask barred()."""
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_otp.plugins.otp_totp.models import TOTPDevice

from appsettings.settings import app_settings, switched_on

from .models import ExternalIdentity, Role, UserAttributes

EXPIRED, PASSWORD, OTP = "expired", "password", "otp"
API_TEXT = {
    EXPIRED: _("Your access to the panel has ended."),
    PASSWORD: _("Change your password before using the API."),
    OTP: _("Set up two-factor sign-in in the panel before using the API."),
}


def needs_otp(user):
    """Whether the settings or a role of the user ask for a one-time code they have not set up."""
    if (not user.has_usable_password() and ExternalIdentity.objects.filter(user=user).exists()
            and "django_auth_ldap.backend.LDAPBackend" not in settings.AUTHENTICATION_BACKENDS):
        return False  # signs in with single sign-on only: the second factor is the provider's
    if not switched_on("TWO_FACTOR"):
        return False
    who = getattr(app_settings, "TWO_FACTOR_REQUIRED", "nobody")
    asked = who == "everyone" or who == "administrators" and user.is_superuser
    return ((asked or Role.objects.filter(require_otp=True, groups__user=user).exists())
            and not TOTPDevice.objects.filter(user=user, confirmed=True).exists())


def barred(user):
    """EXPIRED, PASSWORD, OTP or None."""
    row = UserAttributes.objects.filter(user=user).filter(
        Q(must_change_password=True) | Q(expires_on__isnull=False)).first()
    if row and row.expires_on and row.expires_on < timezone.localdate() and not user.is_superuser:
        return EXPIRED
    if row and row.must_change_password:
        return PASSWORD
    return OTP if needs_otp(user) else None


def end_expired():
    """Blocks the users whose last day passed, as an administrator would: signed out, their API tokens
    and passkeys deleted. A periodic task of the worker; barred() stops them before it runs."""
    from logs.audit import write
    from .sessions import end_sessions, forget_ways_in

    for user in User.objects.filter(is_active=True, is_superuser=False, userattributes__expires_on__lt=timezone.localdate()):
        with transaction.atomic():
            if not User.objects.filter(pk=user.pk, is_active=True).update(is_active=False):
                continue
            forget_ways_in(user, user.has_usable_password())
            end_sessions(user)
        write("-", "-", "-", f"User {user.username}: block: access ended", True)
