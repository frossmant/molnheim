"""Translate Molnheim's public settings before loading older integrations."""
from django.core.exceptions import ImproperlyConfigured

DIRECT = {
    "ADMIN_USERNAME", "ADMIN_PASSWORD", "SECRET_KEY", "ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS",
    "EMAIL_HOST", "EMAIL_PORT", "EMAIL_HOST_USER", "EMAIL_HOST_PASSWORD", "EMAIL_USE_TLS", "DEFAULT_FROM_EMAIL",
}
FLAGS = {
    "HTTPS", "DEBUG", "SERIAL_CONSOLE", "HOST_INTERFACES", "EMAIL_USE_TLS", "LDAP_ENABLED",
    "LDAP_MIRROR_GROUPS", "LDAP_START_TLS", "LDAP_TLS_VERIFY", "SETUP",
}
SPECIAL = {"TIMEZONE": "TZ", "LDAP_ENABLED": "WEBVIRTCLOUD_LDAP", "SETUP": "MOLNHEIM_SETUP"}
LEGACY = {"LOG_FILE", "COMPUTES", "COMPUTES_LOGIN", "TEST_DB"}


def apply_aliases(env):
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
        elif name in FLAGS or name in LEGACY or name.startswith(("DB_", "LDAP_")):
            env["WEBVIRTCLOUD_" + name] = value

    database = env.get("MOLNHEIM_DATABASE", "").lower()
    host = env.get("WEBVIRTCLOUD_DB_HOST")
    if database not in ("", "sqlite", "postgresql"):
        raise ImproperlyConfigured("MOLNHEIM_DATABASE must be sqlite or postgresql")
    if database == "postgresql" and not host:
        raise ImproperlyConfigured("PostgreSQL requires MOLNHEIM_DB_HOST")
    if database == "sqlite" and host:
        raise ImproperlyConfigured("Remove the PostgreSQL host before selecting SQLite")
