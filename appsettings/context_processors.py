# Modified for Molnheim.
import os
from pathlib import Path

from molnheim.build_info import VERSION
from .settings import app_settings as settings

DARK_THEMES = {"molnheim-dark", "catppuccin-frappe", "catppuccin-macchiato", "catppuccin-mocha",
               "cyborg", "darkly", "quartz", "slate", "solar", "superhero", "vapor"}


THEMES = sorted((p.name.removesuffix(".min.css") for p in
                 (Path(__file__).resolve().parent.parent / "static/css/themes").glob("*.min.css")),
                key=lambda name: (not name.startswith("molnheim-"), name))  # the panel's own first


LIGHT, DARK = "molnheim-light", "molnheim-dark"  # for a user whose theme follows the computer, until they choose


def app_settings(request):
    user = getattr(request, "user", None)
    own = getattr(user, "userattributes", None) if getattr(user, "is_authenticated", False) else None
    preference = getattr(own, "theme", "")
    follows = None
    if preference == "auto":
        follows = {"light": own.theme_light if own.theme_light in THEMES else LIGHT, "dark": own.theme_dark if own.theme_dark in THEMES else DARK}
        preference = follows["light"]
    theme = preference if preference in THEMES else getattr(settings, "BOOTSTRAP_THEME", LIGHT)
    return {"molnheim_version": VERSION, "app_settings": settings, "panel_theme": theme,
            "state_poll": os.getenv("MOLNHEIM_STATE_POLL_SECONDS", "5"),
            "fleet_poll": os.getenv("MOLNHEIM_FLEET_POLL_SECONDS", "30"),
            "dark_theme": theme in DARK_THEMES, "theme_pair": follows}
