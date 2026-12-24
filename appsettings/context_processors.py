# Modified for Molnheim.
import os
from pathlib import Path

from django.core.exceptions import DisallowedHost
from molnheim.build_info import REPOSITORY, VERSION, WEBSITE
from .settings import app_settings as settings

DARK_THEMES = {"molnheim-dark", "catppuccin-frappe", "catppuccin-macchiato", "catppuccin-mocha",
               "cyborg", "darkly", "quartz", "slate", "solar", "superhero", "vapor"}


THEMES = sorted((p.name.removesuffix(".min.css") for p in
                 (Path(__file__).resolve().parent.parent / "static/css/themes").glob("*.min.css")),
                key=lambda name: (not name.startswith("molnheim-"), name))  # the panel's own first


LIGHT, DARK = "molnheim-light", "molnheim-dark"  # for a user whose theme follows the computer, until they choose


def at_website(request):
    """Whether the panel is at the website's own address: then there is none to link."""
    try:
        return request.get_host().split(":")[0] == WEBSITE.partition("//")[2]
    except DisallowedHost:  # the page that says so
        return False


def app_settings(request):
    user = getattr(request, "user", None)
    own = getattr(user, "userattributes", None) if getattr(user, "is_authenticated", False) else None
    preference = getattr(own, "theme", "")
    follows = None
    if preference == "auto":
        follows = {"light": own.theme_light if own.theme_light in THEMES else LIGHT, "dark": own.theme_dark if own.theme_dark in THEMES else DARK}
        preference = follows["light"]
    theme = preference if preference in THEMES else getattr(settings, "BOOTSTRAP_THEME", LIGHT)
    return {"molnheim_version": VERSION, "repository": REPOSITORY,
            "website": "" if at_website(request) else WEBSITE,
            "app_settings": settings, "panel_theme": theme,
            "state_poll": os.getenv("MOLNHEIM_STATE_POLL_SECONDS", "5"),
            "fleet_poll": os.getenv("MOLNHEIM_FLEET_POLL_SECONDS", "30"),
            "dark_theme": theme in DARK_THEMES, "theme_pair": follows}
