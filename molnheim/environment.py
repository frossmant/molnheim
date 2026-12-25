"""Translate Molnheim's public settings before loading older integrations."""
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

DIRECT = {
    "ADMIN_USERNAME", "ADMIN_PASSWORD", "SECRET_KEY", "PASSWORD_KEY", "ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS",
    "EMAIL_HOST", "EMAIL_PORT", "EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD", "EMAIL_USE_TLS", "EMAIL_SECURITY", "EMAIL_VERIFY", "DEFAULT_FROM_EMAIL",
}
FLAGS = {
    "HTTPS", "DEBUG", "SERIAL_CONSOLE", "HOST_INTERFACES", "EMAIL_USE_TLS", "EMAIL_VERIFY", "LDAP_ENABLED",
    "LDAP_MIRROR_GROUPS", "LDAP_START_TLS", "LDAP_TLS_VERIFY", "SETUP",
    "OIDC_ENABLED", "OIDC_MIRROR_GROUPS", "OIDC_CREATE_USERS", "OIDC_LINK_EXISTING", "OIDC_INSECURE",
}
SPECIAL = {"TIMEZONE": "TZ"}


SECRET_NAMES = ("SECRET_KEY", "PASSWORD_KEY", "ADMIN_PASSWORD", "DB_PASSWORD", "EMAIL_HOST_PASSWORD", "LDAP_BIND_PASSWORD", "OIDC_CLIENT_SECRET")


def load_secrets(env):
    for name in SECRET_NAMES:
        key = "MOLNHEIM_" + name
        source = key + "_FILE"
        if not env.get(source):
            continue
        if env.get(key) or (name in DIRECT and env.get(name)):
            raise ImproperlyConfigured(f"Set only one of {key} and {source}")
        path = Path(env[source])
        try:
            if not path.is_absolute() or not path.is_file():
                raise ValueError
            with path.open(encoding="utf-8") as stream:
                value = stream.read(65537).rstrip("\r\n")
            if not value or len(value) > 65536 or "\x00" in value or "\n" in value or "\r" in value:
                raise ValueError
        except (OSError, ValueError):
            raise ImproperlyConfigured(f"{source} requires a readable, nonempty single-line secret file") from None
        env[key] = value
        del env[source]


def apply_aliases(env):
    load_secrets(env)
    for key, value in list(env.items()):
        if not key.startswith("MOLNHEIM_") or not value:
            continue
        name = key.removeprefix("MOLNHEIM_")
        if name in FLAGS:
            try:
                value = {"true": "1", "false": "0", "1": "1", "0": "0"}[value.lower()]
            except KeyError:
                raise ImproperlyConfigured(f"{key} must be true, false, 1 or 0") from None
        if name in SPECIAL:
            env[SPECIAL[name]] = value
        elif name in DIRECT:
            env[name] = value
        elif name in FLAGS:
            env[key] = value

    database = env.get("MOLNHEIM_DATABASE", "").lower()
    host = env.get("MOLNHEIM_DB_HOST")
    if database not in ("", "sqlite", "postgresql"):
        raise ImproperlyConfigured("MOLNHEIM_DATABASE must be sqlite or postgresql")
    if database == "postgresql" and not host:
        raise ImproperlyConfigured("PostgreSQL requires MOLNHEIM_DB_HOST")
    if database == "sqlite" and host:
        raise ImproperlyConfigured("Remove the PostgreSQL host before selecting SQLite")
