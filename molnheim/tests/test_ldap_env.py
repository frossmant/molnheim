# Modified for Molnheim.
"""LDAP / Active Directory sign-in from the environment (molnheim/ldap_env.py)."""

import os
import subprocess
import sys
import unittest

from django.core.exceptions import ImproperlyConfigured

from molnheim import ldap_env

try:
    import ldap
    from django_auth_ldap.config import LDAPGroupQuery, LDAPSearch, NestedActiveDirectoryGroupType
except ImportError:  # conf/requirements-ldap.txt not installed
    ldap = None

BASE = {
    "WEBVIRTCLOUD_LDAP": "1",
    "WEBVIRTCLOUD_LDAP_URI": "ldaps://dc01.example.com:636",
    "WEBVIRTCLOUD_LDAP_BIND_DN": "CN=svc,OU=Service,DC=example,DC=com",
    "WEBVIRTCLOUD_LDAP_BIND_PASSWORD": "secret",
    "WEBVIRTCLOUD_LDAP_USER_BASE": "OU=Users,DC=example,DC=com",
    "WEBVIRTCLOUD_LDAP_GROUP_ACCESS": "CN=wvc-users,OU=Groups,DC=example,DC=com",
    "WEBVIRTCLOUD_LDAP_GROUP_STAFF": "CN=wvc-staff,OU=Groups,DC=example,DC=com",
    "WEBVIRTCLOUD_LDAP_GROUP_ADMINS": "CN=wvc-admins,OU=Groups,DC=example,DC=com",
}


def settings_for(environ):
    return ldap_env.ldap_settings(environ, ldap, LDAPSearch, NestedActiveDirectoryGroupType, LDAPGroupQuery)


@unittest.skipIf(ldap is None, "python-ldap and django-auth-ldap are not installed")
class LdapFromEnvironmentTestCase(unittest.TestCase):
    def test_off_unless_asked(self):
        self.assertEqual(settings_for({}), {})
        self.assertEqual(settings_for({**BASE, "WEBVIRTCLOUD_LDAP": "0"}), {})

    def test_active_directory_over_ldaps_with_group_roles(self):
        s = settings_for(BASE)
        self.assertEqual(s["AUTH_LDAP_SERVER_URI"], "ldaps://dc01.example.com:636")
        self.assertEqual((s["AUTH_LDAP_BIND_DN"], s["AUTH_LDAP_BIND_PASSWORD"]), (BASE["WEBVIRTCLOUD_LDAP_BIND_DN"], "secret"))
        self.assertEqual(s["AUTH_LDAP_USER_SEARCH"].base_dn, BASE["WEBVIRTCLOUD_LDAP_USER_BASE"])
        self.assertEqual(s["AUTH_LDAP_USER_SEARCH"].filterstr, "(sAMAccountName=%(user)s)")
        self.assertEqual(s["AUTH_LDAP_GROUP_SEARCH"].base_dn, BASE["WEBVIRTCLOUD_LDAP_USER_BASE"])  # default: the user base
        self.assertIsInstance(s["AUTH_LDAP_GROUP_TYPE"], NestedActiveDirectoryGroupType)
        self.assertEqual(s["AUTH_LDAP_REQUIRE_GROUP"], BASE["WEBVIRTCLOUD_LDAP_GROUP_ACCESS"])
        self.assertEqual(s["AUTH_LDAP_USER_FLAGS_BY_GROUP"]["is_superuser"], BASE["WEBVIRTCLOUD_LDAP_GROUP_ADMINS"])
        # admins are staff too
        self.assertIsInstance(s["AUTH_LDAP_USER_FLAGS_BY_GROUP"]["is_staff"], LDAPGroupQuery)
        options = s["AUTH_LDAP_GLOBAL_OPTIONS"]
        self.assertEqual(options[ldap.OPT_X_TLS_REQUIRE_CERT], ldap.OPT_X_TLS_DEMAND)
        self.assertEqual(options[ldap.OPT_REFERRALS], 0)
        self.assertFalse(s["AUTH_LDAP_MIRROR_GROUPS"])

    def test_options(self):
        s = settings_for({**BASE, "WEBVIRTCLOUD_LDAP_TLS_VERIFY": "0", "WEBVIRTCLOUD_LDAP_MIRROR_GROUPS": "1",
                          "WEBVIRTCLOUD_LDAP_GROUP_ACCESS": "", "WEBVIRTCLOUD_LDAP_GROUP_STAFF": "",
                          "WEBVIRTCLOUD_LDAP_GROUP_BASE": "OU=Groups,DC=example,DC=com"})
        self.assertEqual(s["AUTH_LDAP_GLOBAL_OPTIONS"][ldap.OPT_X_TLS_REQUIRE_CERT], ldap.OPT_X_TLS_NEVER)
        self.assertTrue(s["AUTH_LDAP_MIRROR_GROUPS"] and s["AUTH_LDAP_FIND_GROUP_PERMS"])
        self.assertIsNone(s["AUTH_LDAP_REQUIRE_GROUP"])
        self.assertEqual(s["AUTH_LDAP_GROUP_SEARCH"].base_dn, "OU=Groups,DC=example,DC=com")

    def test_a_wrong_value_stops_the_start(self):
        for environ in ({**BASE, "WEBVIRTCLOUD_LDAP": "yes"}, {**BASE, "WEBVIRTCLOUD_LDAP_URI": ""},
                        {**BASE, "WEBVIRTCLOUD_LDAP_TLS_VERIFY": "true"}):
            with self.subTest(environ=environ), self.assertRaises(ImproperlyConfigured):
                settings_for(environ)

    def test_the_settings_take_it_and_add_the_backend(self):
        code = ("import django; django.setup(); from django.conf import settings as s; "
                "print(s.AUTH_LDAP_SERVER_URI, 'django_auth_ldap.backend.LDAPBackend' in s.AUTHENTICATION_BACKENDS)")
        env = {**os.environ, **BASE, "DJANGO_SETTINGS_MODULE": "molnheim.settings", "SECRET_KEY": "test"}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.split()[-2:], ["ldaps://dc01.example.com:636", "True"])
