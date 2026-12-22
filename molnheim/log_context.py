# Modified for Molnheim.
"""Each log line of a web request names the request, its user and its client
address (set by molnheim.middleware.RequestIdMiddleware)."""

import contextvars
import logging
import re

_CREDENTIAL = re.compile(
    r'''(?ix)(?<!\w)(["']?(?:[a-z0-9_]{0,80}(?:password|passwd|secret|secret_key|token|api_key|gstfsd_key)|device_code|user_code|authorization|cookie)["']?\s*[:=]\s*)'''
    r'''(?:(?:bearer|basic|token)\s+)?(?:"[^"\n]*"|'[^'\n]*'|[^\s,;&]+)'''
)
_USERINFO = re.compile(r"(://[^/\s:@]+:)[^/\s@]+@")
_COOKIE = re.compile(r"(?im)\b((?:set-)?cookie:\s*)[^\n]+")
_PRIVATE = re.compile(r"-----BEGIN [^\n]*PRIVATE KEY-----.*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)", re.S)


def redact(text):
    text = _COOKIE.sub(r"\1[redacted]", text)
    text = _PRIVATE.sub("[redacted]", text)
    text = _USERINFO.sub(r"\1[redacted]@", text)
    return _CREDENTIAL.sub(r"\1[redacted]", text)


class SafeFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


current_request = contextvars.ContextVar("current_request", default=None)
# the client address while a request is handled, reset when it is answered
# (current_request stays for Django's log line): the Logs rows of the jobs it submits
request_ip = contextvars.ContextVar("request_ip", default=None)


class RequestFilter(logging.Filter):
    """Adds request_id, user and ip to each record; "-" outside a web request."""

    def filter(self, record):
        request = current_request.get()
        record.request_id = getattr(request, "request_id", "-")
        record.ip = getattr(request, "client_ip", None) or "-"
        record.user = "-"
        try:
            user = getattr(request, "user", None)
            if user is not None and user.is_authenticated:
                record.user = user.get_username()
        except Exception:  # the user may be read from the database here; a failure must not lose the line
            pass
        return True


class NotFoundFilter(logging.Filter):
    """Leaves out django.request's line for a 404: scanners and old links
    would bury the lines that matter."""

    def filter(self, record):
        return getattr(record, "status_code", None) != 404
