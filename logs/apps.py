from django.apps import AppConfig
from django.utils.translation import gettext_noop


def _login_row(request, user, message, success):
    from logs.audit import request_ip, write

    write(user, "-", "", message, success, request_ip(request) if request is not None else None)


def _tell(request, user, event, text):
    from logs.audit import request_ip
    from operations.alerts import alert
    from operations.events import EVENTS
    from operations.utils import say

    address = request_ip(request) if request is not None else None
    alert(say("%(event)s: %(resource)s", event=say(EVENTS[event].name), resource=user or "?"),
          say(text, user=user or "?", address=address or "?"), event=event, user=user, path="/logs/")


def logged_in(sender, request, user, **kwargs):
    _login_row(request, user.get_username(), "Login", True)
    _tell(request, user.get_username(), "panel.login", gettext_noop("%(user)s signed in from %(address)s."))


def login_failed(sender, credentials, request=None, **kwargs):
    _login_row(request, credentials.get("username", ""), "Login failed", False)
    _tell(request, str(credentials.get("username", ""))[:150], "panel.login_failed", gettext_noop("%(user)s could not sign in from %(address)s."))


def locked_out(sender, request, username, ip_address, **kwargs):
    _login_row(request, username or "", "Locked out", False)
    _tell(request, (username or "")[:150], "panel.login_failed", gettext_noop("%(user)s is locked out, from %(address)s, after too many failed sign-ins."))


def logged_out(sender, request, user, **kwargs):
    if user is not None:
        _login_row(request, user.get_username(), "Logout", True)


class LogsConfig(AppConfig):
    name = "logs"
    default_auto_field = "django.db.models.AutoField"

    def ready(self):
        from axes.signals import user_locked_out
        from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed

        user_logged_in.connect(logged_in, dispatch_uid="logs.login")
        user_login_failed.connect(login_failed, dispatch_uid="logs.login_failed")
        user_locked_out.connect(locked_out, dispatch_uid="logs.locked_out")
        user_logged_out.connect(logged_out, dispatch_uid="logs.logout")
