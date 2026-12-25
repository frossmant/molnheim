"""An address outside that the worker calls every few minutes: a service such as healthchecks.io, or a monitor of your own, tells you when the calls
stop. The panel cannot say itself that it is down."""
import logging
import time
import urllib.parse

from appsettings.settings import app_settings, get_settings

from .notify import post

logger = logging.getLogger(__name__)
EVERY = 240  # seconds
_last = {"at": 0.0, "failed": False}


def valid(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and url.isprintable() and " " not in url


def call(url):
    post(url, None, method="GET")


def run():
    if time.monotonic() - _last["at"] < EVERY and _last["at"]:
        return
    get_settings()
    url = getattr(app_settings, "HEARTBEAT_URL", "")
    if not url or not valid(url):
        return
    _last["at"] = time.monotonic()
    try:
        call(url)
    except (OSError, ValueError) as error:
        if not _last["failed"]:  # once: the other side tells of it too
            logger.warning("The outside monitor could not be called: %s", error)
        _last["failed"] = True
    else:
        _last["failed"] = False
