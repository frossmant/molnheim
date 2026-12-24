# Modified for Molnheim.
import functools
import re
import uuid

from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import middleware as auth_middleware
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render, resolve_url
from django.urls import Resolver404, resolve
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views import csrf
from accounts.rights import sees_all
import libvirt
from libvirt import libvirtError
from logs.audit import recover_rollbacks, request_ip, write
from operations import claims, jobs
from operations.utils import busy_message, public_error_text, said, summary, words

from vrtManager.util import ConnectionFailed, InUse, OperationError
from molnheim import log_context
from molnheim.log_context import current_request

API_PREFIX = "/api/"
# nginx's $request_id; any other value is replaced, so a client cannot write into the log
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
# scripts only from this site: no inline script or event handler runs (inline styles still do);
# the XML editor (Ace) and the API docs (Redoc) start their workers from blob: URLs
CONTENT_SECURITY_POLICY = (
    "script-src 'self'; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self'; "
    "frame-ancestors 'none'"
)


def same_origin_referer(request, default):
    """The Referer without its fragment if it is on this site, else default."""
    referer = request.META.get("HTTP_REFERER")
    if referer and url_has_allowed_host_and_scheme(
        url=referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return referer.split("#")[0]
    return default


def opened_in_panel(request):
    """Whether a page is asked for as the panel beside another one (vm_panel.js), or is where a form sent from
    that panel leads."""
    if request.GET.get("panel") == "1":
        return True
    came_from = parse_qs(urlsplit(same_origin_referer(request, "")).query)
    return came_from.get("panel") == ["1"] and request.headers.get("Sec-Fetch-Dest", "iframe") == "iframe"


def allow_panel(response):
    """Lets this site, and no other, show the page in a frame."""
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = CONTENT_SECURITY_POLICY.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
    return response


def panel_page(view):
    """A page that also opens beside another one: request.in_panel leaves its menus out (base.html)."""
    @functools.wraps(view)
    def shown(request, *args, **kwargs):
        request.in_panel = request.method == "GET" and opened_in_panel(request)
        response = view(request, *args, **kwargs)
        return allow_panel(response) if request.in_panel and response.status_code == 200 else response
    return shown


def panel_form(view):
    """As panel_page, for a page whose form is sent from the panel and shown there again with its errors."""
    @functools.wraps(view)
    def shown(request, *args, **kwargs):
        request.in_panel = opened_in_panel(request)
        response = view(request, *args, **kwargs)
        return allow_panel(response) if request.in_panel and response.status_code == 200 else response
    return shown


def panel_steps(view):
    """As panel_form, for the pages of a form in steps: each keeps panel=1 in its address, so that the next, which
    a link or a script leads to, is known by it too (opened_in_panel)."""
    @functools.wraps(view)
    def shown(request, *args, **kwargs):
        if request.method == "GET" and "panel" not in request.GET and opened_in_panel(request):
            query = request.GET.copy()
            query["panel"] = "1"
            return redirect(f"{request.path}?{query.urlencode()}")
        return panel_form(view)(request, *args, **kwargs)
    return shown


def leave_panel(request, url):
    """Where a form that is done leads: from a panel, the page beneath it goes there."""
    if getattr(request, "in_panel", False):
        return render(request, "panel_done.html", {"goto": url})
    return redirect(url)


class LoginRequiredMiddleware(auth_middleware.LoginRequiredMiddleware):
    """Django's, for a session that ended while a page was open. A page's script asking (an XHR)
    gets 401, which session_end.js tells the user about, not the sign-in page. A form sent (a POST)
    is not asked for again by GET after the sign-in, where its view would answer 405: the sign-in
    goes back to the page the form was on, and says it was not done."""

    def handle_no_permission(self, request, view_func):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return HttpResponse(status=401)
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return super().handle_no_permission(request, view_func)
        messages.info(request, _("You were signed out, so it was not done: sign in and do it again."))
        page = urlsplit(same_origin_referer(request, "/"))
        # a form shown again at its own address (one with errors): that answers POST only
        back = "/" if page.path == request.path else page.path + (f"?{page.query}" if page.query else "")
        return redirect_to_login(back, resolve_url(self.get_login_url(view_func)), self.get_redirect_field_name(view_func))


def csrf_failure(request, reason=""):
    """A form sent with a token no longer good. After a session ended (a sign-in elsewhere
    gives a new token), as LoginRequiredMiddleware does for it; else, and for the sign-in
    form itself, Django's 403."""
    if not request.user.is_authenticated and request.path != resolve_url(settings.LOGIN_URL):
        return LoginRequiredMiddleware(lambda request: None).handle_no_permission(request, None)
    return csrf.csrf_failure(request, reason)


def error_text(request, exception):
    """
    The libvirt error to show. Administrators (superusers and the global
    view_instances permission, who see the hosts) get the full error; other
    users the public text.
    """
    user = getattr(request, "user", None)
    if user and sees_all(user):
        return words(said(exception))
    return public_error_text(exception)


# libvirt's "no such object" errors
NOT_FOUND_CODES = {
    libvirt.VIR_ERR_NO_DOMAIN, libvirt.VIR_ERR_NO_DOMAIN_SNAPSHOT, libvirt.VIR_ERR_NO_STORAGE_POOL,
    libvirt.VIR_ERR_NO_STORAGE_VOL, libvirt.VIR_ERR_NO_NETWORK, libvirt.VIR_ERR_NO_INTERFACE,
    libvirt.VIR_ERR_NO_NWFILTER, libvirt.VIR_ERR_NO_SECRET, libvirt.VIR_ERR_NO_NODE_DEVICE,
}


def api_status(request, exception):
    """An API client's status for a libvirt error: 404 for an object the host
    does not have, 409 for one in use, 503 for a host that cannot be reached
    (a client may try again), else 400. Only a read or a delete names the
    object not found: an action (POST) may miss another one it needs, as a
    VM's removed network, and the VM is there."""
    if isinstance(exception, InUse):
        return 409
    if isinstance(exception, ConnectionFailed):
        return 503
    if request.method in ("GET", "HEAD", "DELETE") and exception.get_error_code() in NOT_FOUND_CODES:
        return 404
    return 400


def _pages_of_a_panel(match):
    from molnheim.common_tags import panel_of

    return bool(match and panel_of(match))


class OwnPanelMiddleware:
    """The pages of Administration, of the backups' setup and restores, of a job, a host and
    the profile open beside the page one is on (vm_panel.js, base.html), with their menu. Each has panel=1 in its address, so that the next, which a link or a sent form leads
    to, is known by it too."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if not getattr(request, "own_panel", False):
            if response.status_code != 302 or not getattr(request, "sent_from_panel", False):
                return response
        if response.status_code == 302 and not self.leads_to_one(response["Location"]):
            response = render(request, "panel_done.html", {"goto": response["Location"]})  # as to the job a form started
        return allow_panel(response) if response.status_code == 200 else response

    @staticmethod
    def leads_to_one(address):
        try:
            return _pages_of_a_panel(resolve(urlsplit(address).path))
        except Resolver404:
            return False

    def process_view(self, request, view, args, kwargs):
        if not _pages_of_a_panel(request.resolver_match):
            # a form of the panel whose address has no page: what it leads to is known all the same
            request.sent_from_panel = (request.method == "POST" and request.headers.get("x-requested-with") != "XMLHttpRequest"
                                       and self.beside(request))
            return None
        if not self.beside(request):
            return None
        if request.method == "GET" and "panel" not in request.GET and request.headers.get("x-requested-with") != "XMLHttpRequest":
            query = request.GET.copy()
            query["panel"] = "1"
            return redirect(f"{request.path}?{query.urlencode()}")
        request.in_panel = request.own_panel = True
        return None

    @staticmethod
    def beside(request):
        if request.GET.get("panel") == "1":
            return True
        if not opened_in_panel(request):
            return False
        # not from the panel of a VM, which leads here in the page beneath or a tab of its own
        return OwnPanelMiddleware.leads_to_one(same_origin_referer(request, ""))


class RequestIdMiddleware:
    """Names the request for its log lines (see log_context) and sends the ID back in X-Request-ID."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = request.headers.get("X-Request-ID", "")
        request.request_id = request_id if REQUEST_ID.fullmatch(request_id) else uuid.uuid4().hex
        request.client_ip = request_ip(request)
        # not reset after the response: Django logs a 4xx or 5xx answer after the middleware returns
        current_request.set(request)
        token = log_context.request_ip.set(request.client_ip)
        try:
            response = self.get_response(request)
        finally:
            log_context.request_ip.reset(token)
            recover_rollbacks(request)
        response["X-Request-ID"] = request.request_id
        return response


class AccessDeniedMiddleware:
    """
    A Logs row for each 401 or 403 answered to a signed-in user or to a request
    with credentials (an API token). Anonymous requests are left out: a
    scanner would fill the table.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code in (401, 403):
            user = getattr(request, "user", None)
            signed_in = user is not None and user.is_authenticated
            if signed_in or "Authorization" in request.headers:
                write(user.get_username() if signed_in else "", "-", "",
                      f"Access denied ({response.status_code}): {request.method} {request.path}", False,
                      request_ip(request))
        return response


class ContentSecurityPolicyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        return response


class ExceptionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        # API clients get JSON with a failure status, not the HTML error page.
        if request.path_info.startswith(API_PREFIX):
            if isinstance(exception, libvirtError):
                return JsonResponse({"detail": error_text(request, exception)}, status=api_status(request, exception))
            if isinstance(exception, claims.Busy):
                return JsonResponse({"detail": busy_message(exception, request.user),
                                     "operation": summary(exception.blocker, request.user) if exception.blocker else None},
                                    status=409)
            if isinstance(exception, jobs.SubmissionConflict):
                return JsonResponse({"detail": str(exception)}, status=409)
            if isinstance(exception, TimeoutError):
                return JsonResponse({"detail": "Operation is busy. Please retry."}, status=409)
            return None
        if isinstance(exception, claims.Busy) and request.method not in ("GET", "HEAD"):
            # back to the form with the reason; a GET is never redirected to itself
            messages.error(request, busy_message(exception, request.user))
            return redirect(request.get_full_path())
        if isinstance(exception, libvirtError):
            text = error_text(request, exception)
            # the panel's own refusal (OperationError) is not libvirt's error
            messages.error(request, text if isinstance(exception, OperationError)
                           else _("libvirt Error - %(exception)s") % {"exception": text})
            if request.method not in ("GET", "HEAD"):
                # a refused form: back to the page it was on, with the reason
                return redirect(same_origin_referer(request, "/"))
            if exception.get_error_code() in NOT_FOUND_CODES:
                # removed on the host, as a VM undefined in virsh: not a fault of the panel
                return render(request, "404.html", {"request_path": request.path}, status=404)
            return render(request, "500.html", {"libvirt_error": True}, status=500)
