# Modified for Molnheim.
from molnheim.build_info import VERSION
from .settings import app_settings as settings

DARK_THEMES = {"catppuccin-frappe", "catppuccin-macchiato", "catppuccin-mocha",
               "cyborg", "darkly", "quartz", "slate", "solar", "superhero", "vapor"}


def app_settings(request):
    return {"molnheim_version": VERSION, "app_settings": settings, "dark_theme": getattr(settings, "BOOTSTRAP_THEME", None) in DARK_THEMES}
