<!-- Modified for Molnheim. -->
# Single sign-on and passkeys

## Single sign-on

Users can sign in with an OpenID Connect provider such as Keycloak, Authentik, Microsoft Entra ID or Google, beside the panel's own passwords and [LDAP](ldap.md). Register the panel at the provider as a confidential web client with this redirect address:

```
https://<panel>/accounts/oidc/callback/
```

Then set these in `.env` and recreate the container:

| Variable | Meaning |
| --- | --- |
| `MOLNHEIM_OIDC_ENABLED=true` | Single sign-on on |
| `MOLNHEIM_OIDC_ISSUER` | The provider's issuer, an `https://` address: `https://login.example.com/realms/main` |
| `MOLNHEIM_OIDC_CLIENT_ID` | The client's name |
| `MOLNHEIM_OIDC_CLIENT_SECRET` or `_FILE` | Its secret; empty for a public client |
| `MOLNHEIM_OIDC_NAME` | The name on the button: "Sign in with …" |
| `MOLNHEIM_OIDC_GROUP_ACCESS` | The group a user needs; empty: every user of the provider gets in |
| `MOLNHEIM_OIDC_GROUP_ADMINS` | Its members are superusers |
| `MOLNHEIM_OIDC_GROUP_STAFF` | Its members are staff |
| `MOLNHEIM_OIDC_MIRROR_GROUPS=true` | Put the user in the panel's groups that have the names the provider sends |
| `MOLNHEIM_OIDC_CREATE_USERS=false` | Make no account at the first sign-in |
| `MOLNHEIM_OIDC_LINK_EXISTING=true` | Join a panel user of the same name at the first sign-in |
| `MOLNHEIM_OIDC_SCOPES` | Default `openid profile email` |
| `MOLNHEIM_OIDC_USERNAME_CLAIM` | Default `preferred_username` |
| `MOLNHEIM_OIDC_GROUPS_CLAIM` | Default `groups` |
| `MOLNHEIM_OIDC_REDIRECT_URI` | The redirect address, if the panel does not see its own public address |

A setup without Docker sets the same names in its environment, or `OIDC` in [`config/local_settings.py`](configuration.md#local-settings).

- **Whose account it is:** the panel knows a person by the provider's issuer and subject, not by a name. A panel user who has the name already is not taken over: the owner signs in with their password once and chooses **Connect** under Single sign-on on their profile. Set `MOLNHEIM_OIDC_LINK_EXISTING` only if nobody can choose their own user name at the provider.
- **What the provider decides:** for an account without a panel password, the names, e-mail address, administrator flags and mirrored groups are set at each sign-in. An account with a password stays the panel's to manage.
- **Leaving:** a user removed at the provider can no longer sign in this way. Sessions that are open last as long as **Settings** says; block the user in the panel to end them at once.
- **Second factor:** the provider asks for it. The panel's one-time code is not asked for, and a role that requires two-factor sign-in accepts an account that has only single sign-on.

Keep a local administrator with a password, for when the provider cannot be reached.

## Passkeys

A user adds passkeys on their profile and then signs in with **Sign in with a passkey**: the device's fingerprint, face or PIN, or a security key. The device checks the person, so no password and no one-time code is asked for.

Browsers offer passkeys only on a page with HTTPS and a host name, not on an IP address. A passkey belongs to the host name: after the panel's name changes, users add new ones. The password goes on working. An administrator sees and deletes a user's passkeys on the user's page.
