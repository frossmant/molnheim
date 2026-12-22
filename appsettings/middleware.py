from django.conf import settings
from django.utils import translation

from .settings import app_settings, get_settings


class AppSettingsMiddleware(object):
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        get_settings()
        user = getattr(request, "user", None)
        preference = getattr(getattr(user, "userattributes", None), "language", "") if getattr(user, "is_authenticated", False) else ""
        language = preference or getattr(app_settings, "PANEL_LANGUAGE", "")
        if language in dict(settings.LANGUAGES):
            translation.activate(language)
            request.LANGUAGE_CODE = language
        return self.get_response(request)
