# Modified for Molnheim.
from django.conf import settings
from django.db import Error as DatabaseError

from .models import AppSettings


class Settings:
    pass


app_settings = Settings()


def get_settings():
    try:
        entries = list(AppSettings.objects.values_list("key", "value"))
    except DatabaseError:
        return  # keep the values already loaded; a failed read must not crash the request
    for key, value in entries:
        setattr(app_settings, key, value)


# the on/off settings that the server's own configuration can fix (a line in config/local_settings.py, or its
# environment variable): key -> that setting, and what holds before the database was read
SWITCHES = {"TWO_FACTOR": ("OTP_ENABLED", True), "SERIAL_CONSOLE": ("SERIAL_CONSOLE_ENABLED", False), "PASSKEYS": (None, True), "BROWSER_NOTIFICATIONS": (None, True)}


def fixed(key):
    """What the server's configuration sets the switch to, or None where Administration, Settings decides."""
    name = SWITCHES[key][0] if key in SWITCHES else None
    return getattr(settings, name, None) if name else None


def switched_on(key):
    chosen = fixed(key)
    return getattr(app_settings, key, str(SWITCHES[key][1])) == "True" if chosen is None else bool(chosen)
