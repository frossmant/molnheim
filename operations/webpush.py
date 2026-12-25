"""Notifications in browsers and on phones (Web Push): signing a browser up from the profile, and sending to it through its maker's push service.
What is sent is encrypted for that browser (RFC 8291); the service sees none of it. The panel signs with a key made from its secret key (RFC 8292)."""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.staticfiles import finders
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.templatetags.static import static
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from appsettings.settings import switched_on
from logs.audit import audit

CURVE = ec.SECP256R1()
ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
# the browsers' push services: the panel sends to no other address a browser, or somebody in its place, gives
SERVICES = re.compile(r"(fcm\.googleapis\.com|jmt17\.google\.com|([a-z0-9-]+\.)*push\.services\.mozilla\.com|([a-z0-9-]+\.)*push\.apple\.com|([a-z0-9-]+\.)*notify\.windows\.com)")
MOST = 20  # devices a user
TEXT = 1500  # characters: a message has 4 KiB at most


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _derive(material, salt, info, length):
    return HKDF(hashes.SHA256(), length, salt, info).derive(material)


def key():
    number = int.from_bytes(_derive(settings.SECRET_KEY.encode(), None, b"molnheim web push", 48), "big")
    return ec.derive_private_key(number % (ORDER - 1) + 1, CURVE)


def _point(private):
    return private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def public_key():
    return _encode(_point(key()))


def allowed(endpoint):
    try:
        parts = urllib.parse.urlsplit(endpoint)
        return parts.scheme == "https" and parts.port in (None, 443) and not parts.username and bool(SERVICES.fullmatch(parts.hostname or ""))
    except ValueError:
        return False


def sealed(data, p256dh, auth):
    """The body of a push message: data encrypted for the browser with these keys."""
    theirs, secret = _decode(p256dh), _decode(auth)
    ours, salt = ec.generate_private_key(CURVE), os.urandom(16)
    shared = ours.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(CURVE, theirs))
    material = _derive(shared, secret, b"WebPush: info\0" + theirs + _point(ours), 32)
    lock, nonce = _derive(material, salt, b"Content-Encoding: aes128gcm\0", 16), _derive(material, salt, b"Content-Encoding: nonce\0", 12)
    return salt + (4096).to_bytes(4, "big") + bytes([65]) + _point(ours) + AESGCM(lock).encrypt(nonce, data + b"\x02", None)


class Gone(Exception):
    """The browser no longer takes messages: it was told to stop, or is not there."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def push(device, body, urgent=False):
    """device: {endpoint, p256dh, auth, origin}. Raises Gone, or OSError with what the service says."""
    if not allowed(device["endpoint"]):
        raise Gone
    parts = urllib.parse.urlsplit(device["endpoint"])
    token = jwt.encode({"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": device["origin"]}, key(), algorithm="ES256")
    request = urllib.request.Request(device["endpoint"], sealed(json.dumps(body).encode(), device["p256dh"], device["auth"]), {
        "Authorization": f"vapid t={token}, k={public_key()}", "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
        "TTL": "86400", "Urgency": "high" if urgent else "normal"}, method="POST")
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=10):
            return
    except urllib.error.HTTPError as error:
        if error.code in (404, 410):
            raise Gone from None
        raise OSError(f"HTTP {error.code}: {' '.join(error.read(300).decode('utf-8', 'replace').split()) or error.reason}") from None
    except urllib.error.URLError as error:
        raise OSError(str(error.reason)) from None


def send(_config, message):
    """The sender of a target (operations.notify): to each device; it fails when none took it. Those that are gone are put in message["gone"]."""
    errors, took = [], 0
    for device in message.get("devices", ()):
        url = message["url"]
        path = urllib.parse.urlsplit(url).path if url else "/"
        body = {"title": message["subject"][:200], "body": message["text"][:TEXT], "path": path or "/", "tag": f"{message['event']}:{message['host']}:{message['vm']}"}
        try:
            push(device, body, message["level"] == "critical" and not message["resolved"])
            took += 1
        except Gone:
            message.setdefault("gone", []).append(device["id"])
        except (OSError, ValueError) as error:
            errors.append(str(error))
    if errors and not took:
        raise OSError(errors[0])


def devices(row):
    """Who is told of the alert: the administrators, and of a VM also those who own it, on each device they signed up."""
    from accounts.models import UserInstance
    from django.db.models import Q

    from .models import PushDevice

    if not switched_on("BROWSER_NOTIFICATIONS"):
        return []
    who = Q(user__is_superuser=True)
    if row.uuid:
        who |= Q(user__in=UserInstance.objects.filter(instance__uuid=row.uuid).values("user"))
    return [{"id": device.pk, "endpoint": device.endpoint, "p256dh": device.p256dh, "auth": device.auth, "origin": device.origin}
            for device in PushDevice.objects.filter(who, user__is_active=True)]


@require_POST
def sign_up(request):
    from .events import USUAL
    from .models import NotifyTarget, PushDevice

    if not switched_on("BROWSER_NOTIFICATIONS"):
        raise Http404
    try:
        given = json.loads(request.body[:8192])
        endpoint, p256dh, auth = given["endpoint"], given["keys"]["p256dh"], given["keys"]["auth"]
        ec.EllipticCurvePublicKey.from_encoded_point(CURVE, _decode(p256dh))
        fits = allowed(endpoint) and len(endpoint) <= 1000 and len(_decode(auth)) == 16
    except (KeyError, TypeError, ValueError):
        fits = False
    if not fits or not request.is_secure():
        return JsonResponse({"error": _("This browser's push service is not one the panel sends to.")}, status=400)
    if PushDevice.objects.filter(user=request.user).exclude(endpoint=endpoint).count() >= MOST:
        return JsonResponse({"error": _("At most %(limit)s devices. Remove one first.") % {"limit": MOST}}, status=400)
    with audit(request, None, f"User {request.user.username}", "turn on notifications in a browser"):
        PushDevice.objects.update_or_create(endpoint=endpoint, defaults={
            "user": request.user, "p256dh": p256dh, "auth": auth, "name": name_of(request.META.get("HTTP_USER_AGENT", "")), "origin": request.build_absolute_uri("/").rstrip("/")})
        # the first of an administrator gives it something to send
        if request.user.has_perm("accounts.manage_settings") and not NotifyTarget.objects.filter(kind="browser").exists():
            NotifyTarget.objects.create(name=_("Browsers and phones")[:64], kind="browser", events=USUAL, address=request.build_absolute_uri("/").rstrip("/"))
    return JsonResponse({"ok": True})


def name_of(agent):
    browser = next((name for word, name in (("Edg", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"), ("Chrome", "Chrome"), ("CriOS", "Chrome"), ("Safari", "Safari")) if word in agent), "")
    system = next((name for word, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux")) if word in agent), "")
    return " · ".join(filter(None, (browser, system))) or "?"


@require_POST
def change(request, pk):
    """Removes a device of the user's own, or sends it a test."""
    from .models import PushDevice

    device = PushDevice.objects.filter(user=request.user, pk=pk).first()
    if device and request.POST.get("action") == "test":
        try:
            push({"endpoint": device.endpoint, "p256dh": device.p256dh, "auth": device.auth, "origin": device.origin},
                 {"title": "Molnheim", "body": _("Notifications reach this device."), "path": "/", "tag": "test"}, True)
            messages.success(request, _("A test is on its way to the device."))
        except Gone:
            device.delete()
            messages.warning(request, _("The device no longer takes notifications, so it was removed. Turn them on again there."))
        except (OSError, ValueError) as error:
            messages.error(request, _("The push service did not take it: %(error)s") % {"error": error})
    elif device and request.POST.get("action") == "remove":
        with audit(request, None, f"User {request.user.username}", f"remove notifications of {device.name}"):
            device.delete()
    return redirect("accounts:profile")


@login_not_required
@require_GET
def worker(_request):
    """The service worker: at the top, for it only works on addresses beneath its own."""
    with open(finders.find("js/service_worker.js"), encoding="utf-8") as file:
        return HttpResponse(file.read(), content_type="text/javascript", headers={"Cache-Control": "no-cache"})


@login_not_required
@require_GET
def manifest(_request):
    return JsonResponse({"name": "Molnheim", "short_name": "Molnheim", "start_url": "/", "scope": "/", "display": "standalone", "background_color": "#0b2440", "theme_color": "#0b2440",
                         "icons": [{"src": static(f"icons/app-{size}.png"), "sizes": f"{size}x{size}", "type": "image/png", "purpose": purpose}
                                   for size in (192, 512) for purpose in ("any", "maskable")]}, content_type="application/manifest+json")
