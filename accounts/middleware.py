from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve

from accounts.gate import API_TEXT, EXPIRED, OTP, PASSWORD, barred

# the pages open to a user who must change their password, or set up a one-time code, first
ALLOWED_VIEWS = {
    PASSWORD: {"accounts:change_password", "accounts:logout", "accounts:login"},
    OTP: {"accounts:otp_enroll", "accounts:logout", "accounts:login", "set_language"},
}


class ForcePasswordChangeMiddleware:
    """Sends users who must change their password (the generated admin one, or one an administrator
    set) or set up a one-time code to that page, and signs out one whose access ended."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated and (why := barred(request.user)):
            try:
                view_name = resolve(request.path_info).view_name
            except Resolver404:
                view_name = None
            if why == EXPIRED:
                logout(request)
            if why == EXPIRED or view_name not in ALLOWED_VIEWS[why]:
                if request.path_info.startswith("/api/"):  # as for a token (accounts.auth)
                    return JsonResponse({"detail": str(API_TEXT[why])}, status=403)
                return redirect({EXPIRED: "accounts:login", PASSWORD: "accounts:change_password", OTP: "accounts:otp_enroll"}[why])
        return self.get_response(request)
