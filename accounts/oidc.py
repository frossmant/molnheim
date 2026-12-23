"""Single sign-on with OpenID Connect (doc/sso.md), beside the password and LDAP: the authorization code flow
with PKCE. A person is known by the provider's issuer and subject, never by a name or address the provider
lets them choose: an account that exists already is joined by its owner, signed in, or with
MOLNHEIM_OIDC_LINK_EXISTING."""
import base64
import hashlib
import logging
import re
import secrets
from functools import lru_cache
from time import time

import jwt
import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from logs.audit import audit, write

from .gate import EXPIRED, barred
from .models import ExternalIdentity

logger = logging.getLogger(__name__)

TIMEOUT = 10
VALID = 600  # seconds between the start and the answer
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]  # no shared-key ones
SESSION = "oidc"


class Refused(Exception):
    """The sign-in is not accepted; the text is for the page."""


@lru_cache(maxsize=2)
def _discover(issuer, _hour):
    answer = requests.get(issuer.rstrip("/") + "/.well-known/openid-configuration", timeout=TIMEOUT)
    answer.raise_for_status()
    found = answer.json()
    if found["issuer"].rstrip("/") != issuer.rstrip("/"):
        raise ValueError("the issuer differs from MOLNHEIM_OIDC_ISSUER")
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not found[key].startswith("https://") and not settings.OIDC["insecure"]:
            raise ValueError(f"{key} is not https")
    return found, jwt.PyJWKClient(found["jwks_uri"], timeout=TIMEOUT)


def provider():
    """(the provider's configuration, its keys), read again each hour."""
    return _discover(settings.OIDC["issuer"], int(time() // 3600))


def callback_url(request):
    return settings.OIDC["redirect_uri"] or request.build_absolute_uri(reverse("accounts:oidc_callback"))


def _to_provider(request, link=None):
    if not settings.OIDC:
        raise Http404
    try:
        found, _keys = provider()
    except Exception as err:
        logger.error("single sign-on: the provider's configuration could not be read: %s", err)
        messages.error(request, _("The sign-in service cannot be reached. Try again, or sign in with a password."))
        return redirect("accounts:profile" if link else "accounts:login")
    verifier, state, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    after = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(after, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        after = ""
    request.session[SESSION] = {"state": state, "nonce": nonce, "verifier": verifier, "next": after, "at": time(), "link": link}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = urlencode({"response_type": "code", "client_id": settings.OIDC["client_id"], "redirect_uri": callback_url(request),
                       "scope": settings.OIDC["scopes"], "state": state, "nonce": nonce,
                       "code_challenge": challenge, "code_challenge_method": "S256"})
    return redirect(found["authorization_endpoint"] + ("&" if "?" in found["authorization_endpoint"] else "?") + query)


@never_cache
@require_GET
@login_not_required
def start(request):
    return _to_provider(request)


@never_cache
@require_GET
def link(request):
    """The signed-in user joins their account to the person the provider then names. A GET: the page's policy
    (form-action) lets no form lead to another site; the state guards the answer."""
    return _to_provider(request, link=request.user.pk)


@require_POST
def unlink(request):
    if not request.user.has_usable_password():
        messages.error(request, _("Without single sign-on you could not sign in: the account has no password."))
        return redirect("accounts:profile")
    with audit(request, None, f"User {request.user.username}", "disconnect single sign-on"):
        ExternalIdentity.objects.filter(user=request.user).delete()
    messages.success(request, _("Single sign-on is disconnected from your account."))
    return redirect("accounts:profile")


def _claims(request, kept, code):
    """The claims of the ID token the code gives, checked; with those of the userinfo endpoint."""
    conf = settings.OIDC
    found, keys = provider()
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": callback_url(request), "code_verifier": kept["verifier"]}
    methods = found.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    auth = None
    if not conf["client_secret"]:
        data["client_id"] = conf["client_id"]
    elif "client_secret_basic" in methods:
        auth = (requests.utils.quote(conf["client_id"], safe=""), requests.utils.quote(conf["client_secret"], safe=""))
    else:
        data.update(client_id=conf["client_id"], client_secret=conf["client_secret"])
    answer = requests.post(found["token_endpoint"], data=data, auth=auth, timeout=TIMEOUT)
    answer.raise_for_status()
    tokens = answer.json()
    token = tokens["id_token"]
    claims = jwt.decode(token, keys.get_signing_key_from_jwt(token).key, algorithms=ALGORITHMS, audience=conf["client_id"],
                        issuer=found["issuer"], leeway=60, options={"require": ["exp", "iat", "sub", "aud", "iss"]})
    if not secrets.compare_digest(str(claims.get("nonce", "")), kept["nonce"]):
        raise ValueError("wrong nonce")
    if isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and claims.get("azp") != conf["client_id"]:
        raise ValueError("the token is for another client")
    if conf["groups_claim"] not in claims and tokens.get("access_token") and found.get("userinfo_endpoint"):
        more = requests.get(found["userinfo_endpoint"], headers={"Authorization": f"Bearer {tokens['access_token']}"}, timeout=TIMEOUT)
        more.raise_for_status()
        more = more.json()
        if more.get("sub") == claims["sub"]:
            claims = {**more, **claims}
    return claims


def _groups(claims):
    value = claims.get(settings.OIDC["groups_claim"]) or []
    return {str(name) for name in ([value] if isinstance(value, str) else value)}


def _username(claims):
    name = str(claims.get(settings.OIDC["username_claim"]) or claims.get("email") or "")
    name = re.sub(r"[^\w.@+-]", "", name)[:150]
    if not name:
        raise Refused(_("The sign-in service sent no user name."))
    return name


def _user(claims):
    """The account of the person, made or joined as the settings say."""
    conf, issuer, subject = settings.OIDC, claims["iss"], str(claims["sub"])[:255]
    groups = _groups(claims)
    if conf["group_access"] and not {conf["group_access"], conf["group_admins"]} & groups:
        raise Refused(_("Your account may not use this panel."))
    with transaction.atomic():
        known = ExternalIdentity.objects.select_related("user").filter(issuer=issuer, subject=subject).first()
        if known:
            user = known.user
        else:
            name = _username(claims)
            user = User.objects.filter(username__iexact=name).first()
            if user is not None:
                if not conf["link_existing"]:
                    raise Refused(_("The panel has a user named %(name)s already. Sign in with its password once and connect single "
                                    "sign-on on your profile.") % {"name": name})
                if ExternalIdentity.objects.filter(user=user, issuer=issuer).exists():
                    raise Refused(_("The user %(name)s belongs to another person at the sign-in service.") % {"name": name})
            elif not conf["create_users"]:
                raise Refused(_("The panel has no account for you. Ask an administrator for one."))
            else:
                user = User(username=name)
                user.set_unusable_password()
                try:
                    user.full_clean(exclude=["password"])
                    user.save()
                except (ValidationError, IntegrityError):
                    raise Refused(_("The panel could not make an account for you. Ask an administrator.")) from None
                write("-", "-", "-", f"User {user.username}: add: first single sign-on", True)
            ExternalIdentity.objects.create(user=user, issuer=issuer, subject=subject)
        if not user.has_usable_password():  # an account with a password is the panel's to manage
            _follow(user, claims, groups)
    return user


def _follow(user, claims, groups):
    """Names, flags and groups as the provider has them now."""
    conf, fields = settings.OIDC, {}
    for field, claim in (("first_name", "given_name"), ("last_name", "family_name")):
        if claims.get(claim):
            fields[field] = str(claims[claim])[:150]
    email = str(claims.get("email") or "")[:254]
    if email and claims.get("email_verified", True) and not User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
        fields["email"] = email
    if conf["group_admins"]:
        fields["is_superuser"] = conf["group_admins"] in groups
    if conf["group_admins"] or conf["group_staff"]:
        fields["is_staff"] = bool({conf["group_admins"], conf["group_staff"]} & groups - {""})
    changed = [field for field, value in fields.items() if getattr(user, field) != value]
    for field in changed:
        setattr(user, field, fields[field])
    if changed:
        user.save(update_fields=changed)
        write("-", "-", "-", f"User {user.username}: change {', '.join(changed)}: single sign-on", True)
    if conf["mirror_groups"]:  # of the panel's groups, those whose name the provider sent: it makes none
        wanted = set(Group.objects.filter(name__in=groups))
        if set(user.groups.all()) != wanted:
            user.groups.set(wanted)
            write("-", "-", "-", f"User {user.username}: change groups: single sign-on", True)


@never_cache
@require_GET
@login_not_required
def callback(request):
    if not settings.OIDC:
        raise Http404
    kept = request.session.pop(SESSION, None)
    back = "accounts:profile" if kept and kept["link"] else "accounts:login"
    try:
        if not kept or not secrets.compare_digest(request.GET.get("state", "").encode(), kept["state"].encode()) or time() - kept["at"] > VALID:
            raise Refused(_("The sign-in took too long or was started in another window. Try again."))
        if "code" not in request.GET:
            logger.warning("single sign-on refused: %.200r", request.GET.get("error", ""))
            raise Refused(_("The sign-in service did not sign you in."))
        try:
            claims = _claims(request, kept, request.GET["code"])
        except (requests.RequestException, jwt.PyJWTError, ValueError, KeyError, TypeError) as err:
            logger.error("single sign-on failed: %s: %.300s", type(err).__name__, err)
            raise Refused(_("The sign-in service's answer could not be checked. Try again, or tell an administrator.")) from None
        if kept["link"]:
            return _join(request, kept, claims)
        user = _user(claims)
        if not user.is_active or barred(user) == EXPIRED:
            raise Refused(_("Your access to the panel has ended."))
    except Refused as refusal:
        messages.error(request, str(refusal))
        return redirect(back)
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect(kept["next"] or settings.LOGIN_REDIRECT_URL)


def _join(request, kept, claims):
    if not request.user.is_authenticated or request.user.pk != kept["link"]:
        raise Refused(_("Sign in again and connect single sign-on from your profile."))
    issuer, subject = claims["iss"], str(claims["sub"])[:255]
    if ExternalIdentity.objects.filter(issuer=issuer, subject=subject).exclude(user=request.user).exists():
        raise Refused(_("Another user of the panel is connected to this sign-in."))
    with audit(request, None, f"User {request.user.username}", "connect single sign-on"), transaction.atomic():
        ExternalIdentity.objects.filter(user=request.user, issuer=issuer).delete()
        ExternalIdentity.objects.create(user=request.user, issuer=issuer, subject=subject)
    messages.success(request, _("Single sign-on is connected to your account."))
    return redirect("accounts:profile")
