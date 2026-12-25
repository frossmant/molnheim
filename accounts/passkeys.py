"""Passkeys: a sign-in with the device's fingerprint, face or PIN, or a security key, in place of the password
and the one-time code. The browser proves it holds the key of an earlier registration; user verification is
required, so it counts as both factors (doc/sso.md)."""
import json
import logging
import secrets
from functools import wraps
from urllib.parse import urlsplit

import webauthn
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.db import IntegrityError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.conf import settings
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)

from admin.decorators import superuser_only
from appsettings.settings import switched_on
from logs.audit import audit

from .gate import EXPIRED, barred
from .models import Passkey

logger = logging.getLogger(__name__)

LIMIT = 10  # per user
SESSION = "passkey"


def _rp(request):
    return urlsplit(f"//{request.get_host()}").hostname


def _origin(request, credential):
    """The page's address as the browser signed it, if it is this panel's: the proxy may drop the port."""
    try:
        data = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        origin = urlsplit(data["origin"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("no client data") from None
    host = _rp(request)
    if origin.hostname != host or not (origin.scheme == "https" or origin.scheme == "http" and host == "localhost"):
        raise ValueError("another origin")
    return data["origin"]


def _read(request, purpose):
    """(what the browser sent, the challenge it answers); each challenge is good for one try."""
    kept = request.session.pop(SESSION, None)
    if not kept or kept[0] != purpose:
        raise ValueError("no challenge")
    body = json.loads(request.body[:20000])
    if not isinstance(body, dict) or not isinstance(body.get("credential"), dict):
        raise ValueError("no credential")
    return body, base64url_to_bytes(kept[1])


def _switched(view):
    """The view, while passkeys are on in the settings."""
    @wraps(view)
    def inner(request, *args, **kwargs):
        if not switched_on("PASSKEYS"):
            raise Http404
        return view(request, *args, **kwargs)
    return inner


@never_cache
@require_POST
@_switched
def register_options(request):
    if Passkey.objects.filter(user=request.user).count() >= LIMIT:
        return JsonResponse({"detail": _("At most %(limit)d passkeys are kept: delete one first.") % {"limit": LIMIT}}, status=400)
    options = webauthn.generate_registration_options(
        rp_id=_rp(request), rp_name="Molnheim", user_name=request.user.username, user_display_name=request.user.get_full_name() or request.user.username,
        user_id=f"molnheim:{request.user.pk}".encode(), challenge=secrets.token_bytes(32),
        authenticator_selection=AuthenticatorSelectionCriteria(resident_key=ResidentKeyRequirement.REQUIRED,
                                                               user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(key)) for key in
                             Passkey.objects.filter(user=request.user).values_list("credential", flat=True)])
    request.session[SESSION] = ["register", bytes_to_base64url(options.challenge)]
    return JsonResponse(json.loads(webauthn.options_to_json(options)))


@never_cache
@require_POST
@_switched
def register(request):
    try:
        body, challenge = _read(request, "register")
        done = webauthn.verify_registration_response(
            credential=body["credential"], expected_challenge=challenge, expected_rp_id=_rp(request),
            expected_origin=_origin(request, body["credential"]), require_user_verification=True)
        name = str(body.get("name") or "").strip()[:64] or _("Passkey")
        with audit(request, None, f"User {request.user.username}", f"add passkey {name}"):
            Passkey.objects.create(user=request.user, name=name, credential=bytes_to_base64url(done.credential_id),
                                   public_key=bytes_to_base64url(done.credential_public_key), sign_count=done.sign_count)
    except (WebAuthnException, ValueError, KeyError, TypeError, IntegrityError) as err:
        logger.warning("passkey not registered: %s: %.200s", type(err).__name__, err)
        return JsonResponse({"detail": _("The passkey could not be added. Try again.")}, status=400)
    messages.success(request, _("The passkey %(name)s is added.") % {"name": name})
    return JsonResponse({})


def _remove(request, key):
    with audit(request, None, f"User {key.user.username}", f"delete passkey {key.name}"):
        key.delete()
    messages.success(request, _("The passkey %(name)s is deleted.") % {"name": key.name})


@require_POST
def delete(request, pk):
    _remove(request, get_object_or_404(Passkey, pk=pk, user=request.user))
    return redirect("accounts:profile")


@require_POST
@superuser_only
def delete_of(request, user_id, pk):
    _remove(request, get_object_or_404(Passkey, pk=pk, user=user_id))
    return redirect("accounts:account", user_id)


@never_cache
@require_POST
@login_not_required
@_switched
def sign_in_options(request):
    options = webauthn.generate_authentication_options(rp_id=_rp(request), challenge=secrets.token_bytes(32),
                                                       user_verification=UserVerificationRequirement.REQUIRED)
    request.session[SESSION] = ["sign-in", bytes_to_base64url(options.challenge)]
    return JsonResponse(json.loads(webauthn.options_to_json(options)))


@never_cache
@require_POST
@login_not_required
@_switched
def sign_in(request):
    try:
        body, challenge = _read(request, "sign-in")
        key = Passkey.objects.select_related("user").get(credential=str(body["credential"].get("id", ""))[:1400])
        done = webauthn.verify_authentication_response(
            credential=body["credential"], expected_challenge=challenge, expected_rp_id=_rp(request),
            expected_origin=_origin(request, body["credential"]), credential_public_key=base64url_to_bytes(key.public_key),
            credential_current_sign_count=key.sign_count, require_user_verification=True)
    except (WebAuthnException, ValueError, KeyError, TypeError, Passkey.DoesNotExist) as err:
        logger.warning("passkey sign-in refused: %s: %.200s", type(err).__name__, err)
        return JsonResponse({"detail": _("The passkey was not accepted. Sign in with your password.")}, status=400)
    if not key.user.is_active or barred(key.user) == EXPIRED:
        return JsonResponse({"detail": _("Your access to the panel has ended.")}, status=403)
    Passkey.objects.filter(pk=key.pk).update(sign_count=done.new_sign_count, last_used=timezone.now())
    login(request, key.user, backend="django.contrib.auth.backends.ModelBackend")
    after = str(body.get("next") or "")
    if not url_has_allowed_host_and_scheme(after, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        after = settings.LOGIN_REDIRECT_URL
        if not after.startswith("/"):
            from django.urls import reverse
            after = reverse(after)
    return JsonResponse({"next": after})
