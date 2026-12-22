# Modified for Molnheim.
from .settings import app_settings as settings

DARK_THEMES = {"cyborg", "darkly", "quartz", "slate", "solar", "superhero", "vapor"}


def app_settings(request):
    return {"app_settings": settings, "dark_theme": getattr(settings, "BOOTSTRAP_THEME", None) in DARK_THEMES}
