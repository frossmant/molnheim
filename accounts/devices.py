"""Short-lived browser approval for native clients. Tokens never travel through a URL."""
import hashlib
import secrets
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied as WebDenied
from django.db import transaction
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from django_otp.plugins.otp_totp.models import TOTPDevice
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from appsettings.settings import switched_on
from logs.audit import audit
from molnheim.build_info import VERSION
from .gate import EXPIRED, OTP, PASSWORD, barred
from .lockout import client_ip
from .models import ApiToken, DeviceGrant

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


class DeviceName(serializers.Serializer):
    name = serializers.RegexField(r"^[\w .()+-]{1,64}$", max_length=64)
    days = serializers.ChoiceField(choices=[30, 90, 365], default=90)


class Exchange(serializers.Serializer):
    device_code = serializers.CharField(min_length=43, max_length=43, write_only=True)


class Pairing(serializers.Serializer):
    verification_uri = serializers.URLField()
    user_code = serializers.CharField()
    device_code = serializers.CharField()
    expires_in = serializers.IntegerField()
    interval = serializers.IntegerField()


class DeviceToken(serializers.Serializer):
    token = serializers.CharField()
    token_type = serializers.CharField()
    expiry = serializers.DateTimeField()


class DeviceThrottle(SimpleRateThrottle):
    rate = "15/min"
    scope = "device_start"

    def get_cache_key(self, request, view):
        return f"{self.scope}:{client_ip(request)}"


class PollThrottle(DeviceThrottle):
    rate = "120/min"
    scope = "device_poll"


@method_decorator(never_cache, name="dispatch")
class DeviceEndpoint(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not request.is_secure():
            raise PermissionDenied("HTTPS required.")


class StartPairing(DeviceEndpoint):
    throttle_classes = [DeviceThrottle]

    @extend_schema(request=DeviceName, responses={201: Pairing})
    def post(self, request):
        """Start pairing. Show only user_code and open verification_uri in the system browser."""
        form = DeviceName(data=request.data)
        form.is_valid(raise_exception=True)
        now = timezone.now()
        DeviceGrant.objects.filter(expires__lte=now).delete()
        device = secrets.token_urlsafe(32)
        code = "".join(secrets.choice(ALPHABET) for _n in range(10))
        DeviceGrant.objects.create(device=digest(device), code=digest(code), expires=now + timedelta(minutes=5),
                                   **form.validated_data)
        return Response({"verification_uri": request.build_absolute_uri(reverse("accounts:pair")),
                         "device_code": device, "user_code": code[:5] + "-" + code[5:],
                         "expires_in": 300, "interval": 5}, status=201)


@never_cache
@sensitive_post_parameters("code")
@require_http_methods(["GET", "POST"])
def approve(request):
    if not request.is_secure():
        raise WebDenied
    if switched_on("TWO_FACTOR") and TOTPDevice.objects.filter(user=request.user, confirmed=True).exists():
        if not request.user.is_verified():
            return render(request, "accounts/pair.html", {"error": _("Sign in again with your one-time password.")}, status=403)
    context = {}
    if request.method == "POST":
        code = request.POST.get("code", "").strip().upper().replace("-", "")
        grants = DeviceGrant.objects.filter(code=digest(code), user=None, expires__gt=timezone.now())
        grant = grants.first()
        if not grant:
            context["error"] = _("Invalid, expired or already used code.")
        elif request.POST.get("decision") == "approve":
            with transaction.atomic():
                if not grants.filter(pk=grant.pk).update(user=request.user, stamp=digest(request.user.get_session_auth_hash())):
                    return render(request, "accounts/pair.html", {"error": _("Code unavailable.")}, status=409)
                with audit(request, None, f"Native device {grant.name}", "approve"):
                    context["result"] = _("Approved. Return to your app.")
        elif request.POST.get("decision") == "deny":
            with audit(request, None, f"Native device {grant.name}", "deny"):
                grants.delete()
            context["result"] = _("Request declined.")
        else:
            context.update(grant=grant, code=code)
    return render(request, "accounts/pair.html", context)


class CompletePairing(DeviceEndpoint):
    throttle_classes = [PollThrottle]

    @extend_schema(request=Exchange, responses={200: DeviceToken, 202: dict, 400: dict, 409: dict})
    @transaction.atomic
    def post(self, request):
        """Poll every five seconds until approval. The token can be retrieved exactly once."""
        form = Exchange(data=request.data)
        form.is_valid(raise_exception=True)
        now = timezone.now()
        key = digest(form.validated_data["device_code"])
        grants = DeviceGrant.objects.filter(device=key, expires__gt=now)
        grant = grants.first()
        if not grant:
            return Response({"detail": "expired_or_denied"}, status=400)
        if not grant.user_id:
            return Response({"detail": "authorization_pending"}, status=202)
        if not grants.filter(user_id=grant.user_id).delete()[0]:
            return Response({"detail": "already_used"}, status=400)
        user = User.objects.select_for_update().filter(pk=grant.user_id, is_active=True).first()
        if not user or not secrets.compare_digest(grant.stamp, digest(user.get_session_auth_hash())) or barred(user):
            return Response({"detail": "approval_invalid"}, status=403)
        return issue_device(request, user, grant.name, grant.days)


def issue_device(request, user, name, days):
    """Caller holds the user row lock."""
    tokens = ApiToken.objects.filter(user=user)
    tokens.filter(expiry__lt=timezone.now()).delete()
    if tokens.count() >= ApiToken.LIMIT or tokens.filter(name=name).exists():
        return Response({"detail": "device_name_or_token_limit"}, status=409)
    request.user = user
    with audit(request, None, f"Native device {name}", "issue token"):
        token, raw = ApiToken.objects.create(user, https_only=True, name=name, expiry=timedelta(days=days))
    return Response({"token": raw, "token_type": "Token", "expiry": token.expiry})


class NativeCredentials(DeviceName):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=4096)
    otp_token = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=32)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class NativeLogin(DeviceEndpoint):
    throttle_classes = [DeviceThrottle]

    @extend_schema(request=NativeCredentials, responses={200: DeviceToken, 400: dict, 401: dict, 403: dict, 409: dict})
    def post(self, request):
        from .forms import LoginForm
        from .otp import SingleDeviceOTPForm

        payload = NativeCredentials(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        form_type = SingleDeviceOTPForm if switched_on("TWO_FACTOR") else LoginForm
        form = form_type(request=request._request, data=data)
        if not form.is_valid():
            return Response({"detail": "Invalid username, password or one-time code."}, status=401)
        authenticated = form.get_user()
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=authenticated.pk, is_active=True).first()
            if not user or not secrets.compare_digest(user.get_session_auth_hash(), authenticated.get_session_auth_hash()):
                return Response({"detail": "Sign in again."}, status=401)
            if why := barred(user):
                return Response({"detail": {
                    EXPIRED: "Your access to the panel has ended.", PASSWORD: "Change your password in Molnheim before pairing.",
                    OTP: "Set up two-factor sign-in in Molnheim before pairing."}[why]}, status=403)
            return issue_device(request, user, data["name"], data["days"])



@method_decorator(never_cache, name="dispatch")
class ClientIdentity(APIView):
    @extend_schema(responses=dict)
    def get(self, request):
        """Identify the signed-in user and the current device without returning token material."""
        user = request.user
        token = request.auth
        return Response({"id": user.pk, "username": user.username, "admin": user.is_superuser,
                         "permissions": sorted(user.get_all_permissions()), "version": VERSION,
                         "device": token.name if token else None, "expiry": token.expiry if token else None})

    @extend_schema(request=None, responses={204: None})
    def delete(self, request):
        """Revoke just the current device. Browser sessions cannot use this endpoint to sign out."""
        if not isinstance(request.auth, ApiToken):
            raise PermissionDenied("An API token is required.")
        with audit(request, None, f"API token {request.auth.name}", "revoke"):
            request.auth.delete()
        return Response(status=204)
