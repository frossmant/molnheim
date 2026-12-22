# Modified for Molnheim.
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
