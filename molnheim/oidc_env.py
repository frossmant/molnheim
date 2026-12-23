"""OpenID Connect sign-in from the environment (doc/sso.md), as ldap_env does for LDAP. config/local_settings.py
runs after it and may set or change OIDC.

    MOLNHEIM_OIDC_ENABLED=1
    MOLNHEIM_OIDC_ISSUER             https://login.example.com/realms/main
    MOLNHEIM_OIDC_CLIENT_ID
    MOLNHEIM_OIDC_CLIENT_SECRET      empty: a public client (PKCE is used either way)
    MOLNHEIM_OIDC_NAME               on the sign-in button; default Single sign-on
    MOLNHEIM_OIDC_SCOPES             default openid profile email
    MOLNHEIM_OIDC_REDIRECT_URI       default from the request: https://<panel>/accounts/oidc/callback/
    MOLNHEIM_OIDC_USERNAME_CLAIM     default preferred_username
    MOLNHEIM_OIDC_GROUPS_CLAIM       default groups
    MOLNHEIM_OIDC_GROUP_ACCESS       a group a user needs to sign in; empty: any user of the provider
    MOLNHEIM_OIDC_GROUP_STAFF, MOLNHEIM_OIDC_GROUP_ADMINS    members are staff, and superusers
    MOLNHEIM_OIDC_MIRROR_GROUPS=1    the user is put in the panel's groups of the names the provider sends
    MOLNHEIM_OIDC_CREATE_USERS=0     do not make an account at the first sign-in (default 1)
    MOLNHEIM_OIDC_LINK_EXISTING=1    a panel user of the same name is joined at the first sign-in (default 0)
"""
import os

from django.core.exceptions import ImproperlyConfigured

PREFIX = "MOLNHEIM_OIDC"


def _get(environ, name, default=""):
    return (environ.get(f"{PREFIX}_{name}") or default).strip()


def _flag(environ, name, default):
    value = _get(environ, name, default)
    if value not in ("0", "1"):
        raise ImproperlyConfigured(f"{PREFIX}_{name} must be 1 or 0, not {value!r}")
    return value == "1"


def oidc_settings(environ=os.environ):
    """The OIDC setting; {} when it is off."""
    if not _flag(environ, "ENABLED", "0"):
        return {}
    issuer, client = _get(environ, "ISSUER"), _get(environ, "CLIENT_ID")
    if not issuer or not client:
        raise ImproperlyConfigured(f"{PREFIX}_ENABLED=1 needs {PREFIX}_ISSUER and {PREFIX}_CLIENT_ID")
    insecure = _flag(environ, "INSECURE", "0")  # for tests: an http:// provider
    if not issuer.startswith("https://") and not insecure:
        raise ImproperlyConfigured(f"{PREFIX}_ISSUER must be an https:// address")
    scopes = _get(environ, "SCOPES", "openid profile email")
    if "openid" not in scopes.split():
        raise ImproperlyConfigured(f"{PREFIX}_SCOPES must have openid")
    return {
        "issuer": issuer, "client_id": client, "client_secret": _get(environ, "CLIENT_SECRET"), "name": _get(environ, "NAME"),
        "scopes": scopes, "redirect_uri": _get(environ, "REDIRECT_URI"), "insecure": insecure,
        "username_claim": _get(environ, "USERNAME_CLAIM", "preferred_username"), "groups_claim": _get(environ, "GROUPS_CLAIM", "groups"),
        "group_access": _get(environ, "GROUP_ACCESS"), "group_staff": _get(environ, "GROUP_STAFF"), "group_admins": _get(environ, "GROUP_ADMINS"),
        "mirror_groups": _flag(environ, "MIRROR_GROUPS", "0"), "create_users": _flag(environ, "CREATE_USERS", "1"),
        "link_existing": _flag(environ, "LINK_EXISTING", "0"),
    }
