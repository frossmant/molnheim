"""The JSON API of SUSE Multi-Linux Manager and Uyuni (/rhn/manager/api), as far as the panel uses it."""
import http.client
import http.cookiejar
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

from django.utils.translation import gettext as _

API = "/rhn/manager/api/"
TIMEOUT = 30
MOST = 32 << 20  # bytes of an answer


class PatchError(Exception):
    """What went wrong, to show."""


class Refused(PatchError):
    """The server answered and said no to this question; the others may do. status: of HTTP, 200 when it told why."""

    def __init__(self, message, status=200):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the user and password go to the address given, and nowhere else


class Client:
    """A session: with Client(server) as client. Only patches.install posts anything but the sign-in and sign-out."""

    def __init__(self, server, timeout=TIMEOUT):
        self.server, self.timeout = server, timeout
        try:
            context = ssl.create_default_context(cadata=server.ca or None)
        except (ssl.SSLError, ValueError):
            raise PatchError(_("The CA certificate cannot be read.")) from None
        self.opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context),
                                                  urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def __enter__(self):
        try:
            self._ask("auth/login", body={"login": self.server.username, "password": self.server.password})
        except Refused as error:
            raise PatchError(_("The server refused the user name or password: %(error)s") % {"error": error}) from None
        return self

    def __exit__(self, *exc):
        try:
            self._ask("auth/logout", body={})
        except PatchError:
            pass

    def get(self, method, **params):
        return self._ask(method + ("?" + urllib.parse.urlencode(params) if params else ""))

    def post(self, method, **params):
        return self._ask(method, body=params)

    def _ask(self, path, body=None):
        request = urllib.request.Request(self.server.url + API + path, None if body is None else json.dumps(body).encode(),
                                         {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Molnheim"})
        try:
            with self.opener.open(request, timeout=self.timeout) as answer:
                raw = answer.read(MOST + 1)
        except urllib.error.HTTPError as error:
            if error.code in (400, 401, 403, 404):
                raise Refused(f"HTTP {error.code} · {path.partition('?')[0]}", error.code) from None
            raise PatchError(f"HTTP {error.code} · {path.partition('?')[0]}") from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, ssl.SSLCertVerificationError):
                raise PatchError(_("The server's certificate is not trusted: %(error)s. Paste the CA certificate that signed it.") % {
                    "error": error.reason.verify_message}) from None
            raise PatchError(str(error.reason)) from None
        except (OSError, http.client.HTTPException) as error:
            raise PatchError(str(error) or type(error).__name__) from None
        if len(raw) > MOST:
            raise PatchError(_("The server's answer is too large."))
        try:
            found = json.loads(raw)
            success = found["success"]
        except (ValueError, KeyError, TypeError):
            raise PatchError(_("This is not the API of SUSE Multi-Linux Manager or Uyuni.")) from None
        if not success:
            raise Refused(str(found.get("message") or path.partition("?")[0])[:500])
        return found.get("result")
