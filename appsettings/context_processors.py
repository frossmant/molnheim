# Modified for Molnheim.
import os
from pathlib import Path

from molnheim.build_info import VERSION
from .settings import app_settings as settings

DARK_THEMES = {"catppuccin-frappe", "catppuccin-macchiato", "catppuccin-mocha",
               "cyborg", "darkly", "quartz", "slate", "solar", "superhero", "vapor"}


THEMES = sorted(p.name.removesuffix(".min.css") for p in
                (Path(__file__).resolve().parent.parent / "static/css/themes").glob("*.min.css"))


def app_settings(request):
    user = getattr(request, "user", None)
    preference = getattr(getattr(user, "userattributes", None), "theme", "") if getattr(user, "is_authenticated", False) else ""
    theme = preference if preference in THEMES else getattr(settings, "BOOTSTRAP_THEME", "zephyr")
    return {"molnheim_version": VERSION, "app_settings": settings, "panel_theme": theme,
            "state_poll": os.getenv("MOLNHEIM_STATE_POLL_SECONDS", "5"),
            "fleet_poll": os.getenv("MOLNHEIM_FLEET_POLL_SECONDS", "30"),
            "dark_theme": theme in DARK_THEMES}
