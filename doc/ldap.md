<!-- Modified for Molnheim. -->
# LDAP

An LDAP user is authenticated by LDAP and authorized through the Molnheim permissions. This is a minimal config; see the [django-auth-ldap documentation](https://django-auth-ldap.readthedocs.io) for more.

## Install the packages

The Docker image includes them. On an installer or manual installation, add them to the virtualenv; pip builds `python-ldap` against these headers. Install the headers for your system, then the packages:

```bash
apt-get -y install libldap2-dev libsasl2-dev   # Ubuntu / Debian
dnf -y install openldap-devel cyrus-sasl-devel   # RHEL / Rocky / AlmaLinux
zypper --non-interactive install -y openldap2-devel cyrus-sasl-devel   # openSUSE
```

```bash
/srv/webvirtcloud/venv/bin/pip3 install -r /srv/webvirtcloud/conf/requirements-ldap.txt
```

## Configure

Put one of the two examples below into [`data/local_settings.py`](configuration.md#local-settings), which has `ldap`, `LDAPSearch` and `NestedActiveDirectoryGroupType` at hand, and change the names to yours. In each:

- `AUTH_LDAP_REQUIRE_GROUP` is the group a user needs to sign in (`False`: no group needed);
- `AUTH_LDAP_USER_FLAGS_BY_GROUP` makes members of these groups staff or superusers;
- `AUTH_LDAP_USER_ATTR_MAP` fills the user's name and e-mail from LDAP.

### Active Directory

```python
AUTHENTICATION_BACKENDS.append("django_auth_ldap.backend.LDAPBackend")

AUTH_LDAP_SERVER_URI = "ldap://example.com"
AUTH_LDAP_BIND_DN = "username@example.com"
AUTH_LDAP_BIND_PASSWORD = "password"

AUTH_LDAP_USER_SEARCH = LDAPSearch(
    "CN=Users,DC=example,DC=com", ldap.SCOPE_SUBTREE, "(sAMAccountName=%(user)s)"
)
AUTH_LDAP_GROUP_SEARCH = LDAPSearch(
    "CN=Users,DC=example,DC=com", ldap.SCOPE_SUBTREE, "(objectClass=group)"
)
AUTH_LDAP_GROUP_TYPE = NestedActiveDirectoryGroupType()

AUTH_LDAP_REQUIRE_GROUP = "CN=Molnheim Access,CN=Users,DC=example,DC=com"
AUTH_LDAP_USER_FLAGS_BY_GROUP = {
    "is_staff": "CN=Molnheim Staff,CN=Users,DC=example,DC=com",
    "is_superuser": "CN=Molnheim Admins,CN=Users,DC=example,DC=com",
}
AUTH_LDAP_USER_ATTR_MAP = {
    "first_name": "givenName",
    "last_name": "sn",
    "email": "mail",
}
```

### OpenLDAP

```python
from django_auth_ldap.config import GroupOfUniqueNamesType

AUTHENTICATION_BACKENDS.append("django_auth_ldap.backend.LDAPBackend")

AUTH_LDAP_SERVER_URI = "ldap://example.com"
AUTH_LDAP_BIND_DN = "cn=username,ou=users,dc=example,dc=com"
AUTH_LDAP_BIND_PASSWORD = "password"

AUTH_LDAP_USER_SEARCH = LDAPSearch(
    "ou=users,dc=example,dc=com", ldap.SCOPE_SUBTREE, "(uid=%(user)s)"
)
AUTH_LDAP_GROUP_SEARCH = LDAPSearch(
    "ou=groups,dc=example,dc=com", ldap.SCOPE_SUBTREE, "(objectClass=groupOfUniqueNames)"
)
AUTH_LDAP_GROUP_TYPE = GroupOfUniqueNamesType()

AUTH_LDAP_REQUIRE_GROUP = "cn=molnheim-access,ou=groups,dc=example,dc=com"
AUTH_LDAP_USER_FLAGS_BY_GROUP = {
    "is_staff": "cn=molnheim-staff,ou=groups,dc=example,dc=com",
    "is_superuser": "cn=molnheim-admins,ou=groups,dc=example,dc=com",
}
AUTH_LDAP_USER_ATTR_MAP = {
    "first_name": "givenName",
    "last_name": "sn",
    "email": "mail",
}
```

Restart the panel as [Local settings](configuration.md#local-settings) says.

## From the environment

Active Directory can also be set up with environment variables (Docker: `environment:` in `docker-compose.override.yml`), without `data/local_settings.py`, which still runs after them and can change any of the settings:

| Variable | Effect |
| --- | --- |
| `WEBVIRTCLOUD_LDAP=1` | LDAP sign-in on |
| `WEBVIRTCLOUD_LDAP_URI` | e.g. `ldaps://dc01.example.com:636` (several: space-separated) |
| `WEBVIRTCLOUD_LDAP_BIND_DN`, `WEBVIRTCLOUD_LDAP_BIND_PASSWORD` | the service account |
| `WEBVIRTCLOUD_LDAP_USER_BASE` | where users are searched (subtree) |
| `WEBVIRTCLOUD_LDAP_USER_FILTER` | default `(sAMAccountName=%(user)s)` |
| `WEBVIRTCLOUD_LDAP_GROUP_BASE` | where groups are searched; default the user base |
| `WEBVIRTCLOUD_LDAP_GROUP_ACCESS` | group a user needs to sign in; empty: any user found |
| `WEBVIRTCLOUD_LDAP_GROUP_STAFF` | group whose members are staff |
| `WEBVIRTCLOUD_LDAP_GROUP_ADMINS` | group whose members are superusers (and staff) |
| `WEBVIRTCLOUD_LDAP_MIRROR_GROUPS=1` | the user's LDAP groups become the panel's groups |
| `WEBVIRTCLOUD_LDAP_START_TLS=1` | StartTLS on an `ldap://` URI |
| `WEBVIRTCLOUD_LDAP_TLS_VERIFY=0` | do not check the server's certificate (default `1`: checked) |
| `WEBVIRTCLOUD_LDAP_CA_FILE` | CA bundle for the check; default the system's |

Groups are Active Directory groups, nested ones included. `WEBVIRTCLOUD_LDAP=1` without `URI` and `USER_BASE`, or without the LDAP packages, stops the panel at start with an error that says so.

## Moving a user off LDAP

To move a user from LDAP to Molnheim, change its password in the UI and remove it from the LDAP group.
