"""LDAP / Active Directory sign-in from the environment (WEBVIRTCLOUD_LDAP_*), for Docker and
other setups configured by environment variables. data/local_settings.py (doc/ldap.md) runs
after it and still sets or changes any of these.

    WEBVIRTCLOUD_LDAP=1                  on (python-ldap and django-auth-ldap must be installed)
    WEBVIRTCLOUD_LDAP_URI                ldaps://dc01.example.com:636 (several: space-separated)
    WEBVIRTCLOUD_LDAP_BIND_DN            the service account (CN=... or user@example.com)
    WEBVIRTCLOUD_LDAP_BIND_PASSWORD
    WEBVIRTCLOUD_LDAP_USER_BASE          where users are searched (subtree)
    WEBVIRTCLOUD_LDAP_USER_FILTER        default (sAMAccountName=%(user)s)
    WEBVIRTCLOUD_LDAP_GROUP_BASE         where groups are searched; default the user base
    WEBVIRTCLOUD_LDAP_GROUP_ACCESS       group DN a user needs to sign in; empty: any user found
    WEBVIRTCLOUD_LDAP_GROUP_STAFF        group DN whose members are staff
    WEBVIRTCLOUD_LDAP_GROUP_ADMINS       group DN whose members are superusers (and staff)
    WEBVIRTCLOUD_LDAP_MIRROR_GROUPS=1    the user's groups become the panel's groups
    WEBVIRTCLOUD_LDAP_START_TLS=1        StartTLS on an ldap:// URI
    WEBVIRTCLOUD_LDAP_TLS_VERIFY=0       do not check the server's certificate (default 1: check)
    WEBVIRTCLOUD_LDAP_CA_FILE            CA bundle for the check; default the system's

Groups are Active Directory groups, nested ones included (NestedActiveDirectoryGroupType).
"""

import os

from django.core.exceptions import ImproperlyConfigured

PREFIX = "WEBVIRTCLOUD_LDAP"
SYSTEM_CA = "/etc/ssl/certs/ca-certificates.crt"


def _get(environ, name, default=""):
    return (environ.get(f"{PREFIX}_{name}") or default).strip()


def _flag(environ, name, default):
    value = _get(environ, name, default) or "0"
    if value not in ("0", "1"):
        raise ImproperlyConfigured(f"{PREFIX}_{name} must be 1 or 0, not {value!r}")
    return value == "1"


def enabled(environ=os.environ):
    value = (environ.get(PREFIX) or "0").strip()
    if value not in ("0", "1"):
        raise ImproperlyConfigured(f"{PREFIX} must be 1 or 0, not {value!r}")
    return value == "1"


def ldap_settings(environ, ldap, search, group_type, group_query):
    """The django-auth-ldap settings the environment asks for ({} when WEBVIRTCLOUD_LDAP is
    not 1); ldap, search (LDAPSearch), group_type (NestedActiveDirectoryGroupType) and
    group_query (LDAPGroupQuery) are passed in, so that this module imports without them."""
    if not enabled(environ):
        return {}
    uri, user_base = _get(environ, "URI"), _get(environ, "USER_BASE")
    if not uri or not user_base:
        raise ImproperlyConfigured(f"{PREFIX}=1 needs {PREFIX}_URI and {PREFIX}_USER_BASE")
    staff, admins = _get(environ, "GROUP_STAFF"), _get(environ, "GROUP_ADMINS")
    flags = {}
    staff_groups = [group for group in (staff, admins) if group]  # admins are staff too
    if staff_groups:
        query = group_query(staff_groups[0])
        for group in staff_groups[1:]:
            query = query | group_query(group)
        flags["is_staff"] = query
    if admins:
        flags["is_superuser"] = admins
    mirror = _flag(environ, "MIRROR_GROUPS", "0")
    return {
        "AUTH_LDAP_SERVER_URI": uri,
        "AUTH_LDAP_BIND_DN": _get(environ, "BIND_DN"),
        "AUTH_LDAP_BIND_PASSWORD": environ.get(f"{PREFIX}_BIND_PASSWORD", ""),
        "AUTH_LDAP_START_TLS": _flag(environ, "START_TLS", "0"),
        "AUTH_LDAP_GLOBAL_OPTIONS": {
            ldap.OPT_REFERRALS: 0,  # Active Directory: no referral chasing
            ldap.OPT_X_TLS_CACERTFILE: _get(environ, "CA_FILE", SYSTEM_CA),
            ldap.OPT_X_TLS_REQUIRE_CERT: ldap.OPT_X_TLS_DEMAND if _flag(environ, "TLS_VERIFY", "1") else ldap.OPT_X_TLS_NEVER,
            ldap.OPT_X_TLS_NEWCTX: 0,
        },
        "AUTH_LDAP_USER_SEARCH": search(user_base, ldap.SCOPE_SUBTREE, _get(environ, "USER_FILTER", "(sAMAccountName=%(user)s)")),
        "AUTH_LDAP_GROUP_SEARCH": search(_get(environ, "GROUP_BASE", user_base), ldap.SCOPE_SUBTREE, "(objectClass=group)"),
        "AUTH_LDAP_GROUP_TYPE": group_type(),
        "AUTH_LDAP_REQUIRE_GROUP": _get(environ, "GROUP_ACCESS") or None,
        "AUTH_LDAP_USER_FLAGS_BY_GROUP": flags,
        "AUTH_LDAP_USER_ATTR_MAP": {"first_name": "givenName", "last_name": "sn", "email": "mail"},
        "AUTH_LDAP_ALWAYS_UPDATE_USER": True,
        "AUTH_LDAP_MIRROR_GROUPS": mirror,
        "AUTH_LDAP_FIND_GROUP_PERMS": mirror,
    }
