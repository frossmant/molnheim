# Modified for Molnheim.
"""
Django settings for molnheim project.

"""

import json
import os
import sys
try:
    import ldap
    # config/local_settings.py sets up LDAP with these (doc/ldap.md)
    from django_auth_ldap.config import LDAPSearch, NestedActiveDirectoryGroupType  # noqa: F401
    HAS_LDAP = True
except ImportError:
    HAS_LDAP = False
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy as _
from pathlib import Path


def env_flag(name, default="0"):
    """An on/off environment variable: 1 or 0 (unset: the default; empty: 0, as
    before). Another value stops the start, so that "true" does not quietly mean off."""
    value = os.getenv(name, default) or "0"
    if value not in ("0", "1"):
        raise ImproperlyConfigured(f"{name} must be 1 or 0, not {value!r}")
    return value == "1"


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

from molnheim.environment import apply_aliases  # noqa: E402

apply_aliases(os.environ)
FIRST_RUN_SETUP = env_flag("MOLNHEIM_SETUP")
try:
    site_defaults = json.loads((BASE_DIR / "config" / "setup.json").read_text())
except FileNotFoundError:
    site_defaults = {}

SECRET_KEY = os.getenv("SECRET_KEY", "")
if not SECRET_KEY:
    secret_file = BASE_DIR / "config" / "secret_key"
    if secret_file.exists():
        try:
            SECRET_KEY = secret_file.read_text().strip()
        except OSError:
            pass

# what the stored passwords are encrypted with (molnheim.sealed); empty: the secret key
PASSWORD_KEY = os.getenv("PASSWORD_KEY", "")

# MOLNHEIM_DEBUG=1 shows error details on the pages: for trying things out only
DEBUG = env_flag("MOLNHEIM_DEBUG")

MAC_OUI = '52:54:10'

# Host names the panel answers to. The installer writes the server's; add more
# (comma-separated, "*" for any) through the environment.
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]"]
if site_host := os.getenv("MOLNHEIM_HOSTNAME") or site_defaults.get("hostname"):
    ALLOWED_HOSTS.append(site_host)
if extra_hosts := os.getenv("ALLOWED_HOSTS"):
    ALLOWED_HOSTS.extend([host.strip() for host in extra_hosts.split(",") if host.strip()])
# Django compares the request's host with each entry as a name: a network
# (192.0.2.0/24) matches no request and would leave its addresses refused
if networks := [host for host in ALLOWED_HOSTS if "/" in host]:
    raise ImproperlyConfigured(f"ALLOWED_HOSTS takes host names and addresses, not networks: {', '.join(networks)}")

CSRF_TRUSTED_ORIGINS = ["http://localhost", "http://127.0.0.1", "http://localhost:8000", "http://127.0.0.1:8000"]
if extra_origins := os.getenv("CSRF_TRUSTED_ORIGINS"):
    CSRF_TRUSTED_ORIGINS.extend([origin.strip() for origin in extra_origins.split(",") if origin.strip()])

# Honor X-Forwarded-Proto for request.is_secure(). gunicorn listens on
# 127.0.0.1 only, so the bundled nginx is the one client that sets it.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Production profile for a panel served over HTTPS: secure cookies, HTTP to
# HTTPS redirect and HSTS. Off by default (plain HTTP).
if env_flag("MOLNHEIM_HTTPS"):
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    # VMs fetch cloud-init metadata over plain HTTP
    SECURE_REDIRECT_EXEMPT = [r"^datasource/", r"^healthz$"]
    SECURE_HSTS_SECONDS = 31536000

# Application definition
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_bootstrap5",
    "django_otp",
    "django_otp.plugins.otp_totp",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "accounts",
    "admin",
    "appsettings",
    "computes",
    "console",
    "datasource",
    "networks",
    "instances",
    "interfaces",
    "nwfilters",
    "nodedevs",
    "storages",
    "virtsecrets",
    "logs",
    "operations",
    "vmbackups",
    "patches",
    "power",
    "rest_framework",
    "knox",
    "axes",
]

MIDDLEWARE = [
    "molnheim.middleware.RequestIdMiddleware",
    "molnheim.middleware.AccessDeniedMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django_otp.middleware.OTPMiddleware",
    # before those that ask for a setting
    "appsettings.middleware.AppSettingsMiddleware",
    "molnheim.middleware.LoginRequiredMiddleware",
    "accounts.middleware.ForcePasswordChangeMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "molnheim.middleware.ContentSecurityPolicyMiddleware",
    "molnheim.middleware.OwnPanelMiddleware",
    "molnheim.middleware.ExceptionMiddleware",
    # last, as django-axes requires
    "axes.middleware.AxesMiddleware",
]

ROOT_URLCONF = "molnheim.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            Path.joinpath(BASE_DIR, "templates"),
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "appsettings.context_processors.app_settings",
            ],
            "libraries": {
                "common_tags": "molnheim.common_tags",
                "bootstrap_icons": "molnheim.bootstrap_icons",
            },
        },
    },
]

WSGI_APPLICATION = "molnheim.wsgi.application"


# Database
# https://docs.djangoproject.com/en/3.0/ref/settings/#databases

# sqlite by default; PostgreSQL when MOLNHEIM_DB_HOST is set (a host name,
# an IP, or a unix socket directory).
if db_host := os.getenv("MOLNHEIM_DB_HOST"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": db_host,
            "PORT": os.getenv("MOLNHEIM_DB_PORT", "5432"),
            "NAME": os.getenv("MOLNHEIM_DB_NAME", "molnheim"),
            "USER": os.getenv("MOLNHEIM_DB_USER", "molnheim"),
            "PASSWORD": os.getenv("MOLNHEIM_DB_PASSWORD", ""),
            # seconds to connect: libpq waits for the operating system's TCP timeout (minutes)
            "OPTIONS": {"connect_timeout": 5},
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": Path.joinpath(BASE_DIR, "db.sqlite3"),
            # IMMEDIATE takes the write lock when a transaction starts, so a
            # check-then-write cannot interleave with another process; timeout
            # is how long a writer waits for that lock (seconds). WAL lets the
            # worker and gunicorn read while one of them writes.
            "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20, "init_command": "PRAGMA journal_mode=WAL"},
            # A file, not shared-cache memory: test threads and worker processes
            # open the same database, and shared-cache locks ignore the timeout.
            "TEST": {"NAME": os.getenv("MOLNHEIM_TEST_DB") or Path.joinpath(BASE_DIR, "test_db.sqlite3")},
        }
    }

AUTHENTICATION_BACKENDS = [
    # first: refuses logins that are locked out
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGIN_URL = "/accounts/login/"
# a form sent after the session ended goes to sign in, not to a 403
CSRF_FAILURE_VIEW = "molnheim.middleware.csrf_failure"

# Tests create users by the thousand: a fast hash for them (manage.py test only)
if sys.argv[1:2] == ["test"]:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# manage.py test --parallel on SQLite (WAL)
TEST_RUNNER = "molnheim.test_runner.TestRunner"

# Failed logins (django-axes): a user is locked for the address the logins
# come from. The limit and the lock time are on the Settings page
# (LOGIN_FAILURE_LIMIT, LOGIN_LOCKOUT_MINUTES); unlock with
# "manage.py axes_reset_username <username>".
AXES_FAILURE_LIMIT = "accounts.lockout.failure_limit"
AXES_COOLOFF_TIME = "accounts.lockout.cooloff_time"
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
AXES_RESET_ON_SUCCESS = True
# successful logins are on the Logs page; django-axes' own record of them would only grow
AXES_DISABLE_ACCESS_LOG = True
AXES_CLIENT_IP_CALLABLE = "accounts.lockout.client_ip"
AXES_LOCKOUT_CALLABLE = "accounts.lockout.lockout_response"
# Reverse proxies other than a local one whose X-Real-IP header gives the
# client address, e.g. ["10.0.0.5", "172.18.0.0/16"]
LOGIN_TRUSTED_PROXIES = []

LOGOUT_REDIRECT_URL = "/accounts/login/"

LOGIN_REDIRECT_URL="/"

LANGUAGE_CODE = "en-us"
# the languages the panel is translated into, each with a full catalog in locale/
LANGUAGES = [
    ("en", "English"),
    ("tr", "Türkçe"),
    ("zh-hans", "简体中文"),
    ("uk", "Українська"),
    ("sv", "Svenska"),
    ("fr", "Français"),
    ("de", "Deutsch"),
]

# the installer writes the server's zone; Docker takes TZ (Django sets the process's TZ from this)
TIME_ZONE = os.getenv("TZ") or site_defaults.get("timezone") or "UTC"
if TIME_ZONE.startswith(":"):  # ":/etc/localtime", a libc form naming a file, is no zone name for Django
    TIME_ZONE = "UTC"

USE_I18N = True


USE_TZ = True

# a sent form marks only its fields in error (django-bootstrap5 marks the others green)
# a field's label is above it, not again in it
BOOTSTRAP5 = {"field_renderers": {"default": "molnheim.bootstrap.FieldRenderer"}, "set_placeholder": False}

STATIC_URL = "/static/"

# Source assets live in static/; collectstatic gathers them with the apps'
# assets into staticfiles/ (gitignored), which nginx serves.
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "molnheim.static.VersionedStaticFiles"},
}


# Default primary key field type
# https://docs.djangoproject.com/en/3.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


LOCALE_PATHS = [
    BASE_DIR / "locale",
]

# Resolve the application log path (a relative one from the panel's directory)
# and make sure its directory exists, so a clean checkout, CI, or a Docker
# build (none of which create runtime-logs/) does not fail when logging is configured.
MOLNHEIM_LOG_FILE = str(BASE_DIR / (os.getenv("MOLNHEIM_LOG_FILE") or "runtime-logs/molnheim.log"))
os.makedirs(os.path.dirname(MOLNHEIM_LOG_FILE), exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'standard': {
            '()': 'molnheim.log_context.SafeFormatter',
            'format': '[%(asctime)s] %(levelname)s %(name)s [%(process)d %(threadName)s] '
                      '%(request_id)s %(user)s %(ip)s: %(message)s'
        },
    },
    'filters': {
        'request': {'()': 'molnheim.log_context.RequestFilter'},
        'not_found': {'()': 'molnheim.log_context.NotFoundFilter'},
    },
    'handlers': {
        'mail_admins': {
            'level': 'ERROR',
            'class': 'django.utils.log.AdminEmailHandler'
            },
        'default': {
            'level': 'INFO',
            # every web worker writes the file: one rotates it at a time, under a lock
            'class': 'concurrent_log_handler.ConcurrentRotatingFileHandler',
            'filename': MOLNHEIM_LOG_FILE,
            'maxBytes': int(os.getenv('MOLNHEIM_LOG_SIZE_MB', '10')) * 1024 * 1024,
            'backupCount': int(os.getenv('MOLNHEIM_LOG_FILES', '5')),
            'formatter': 'standard',
            'filters': ['request'],
        },
    },
    'loggers': {
        '': {
            'handlers': ['default'],
            'level': 'INFO',
            'propagate': True
        },
        # django-axes writes several lines a login; logins and failed logins
        # are on the Logs page, a lock is a warning
        'axes': {'level': 'WARNING'},
        'django.request': {
            "handlers": ["mail_admins"],
            "level": "ERROR",
            "propagate": True,
            "filters": ["not_found"],
        }
    },
}


#
# Molnheim settings
#

# The VNC console proxy (novncd). Browsers reach it through nginx's /novncd/
# on the panel's own address, so it listens on the loopback only.
WS_PORT = 6080
WS_HOST = "127.0.0.1"

# Serial console (xterm.js over socketiod) for VMs without graphics. socketiod
# accepts only the console page's signed token (as noVNC does), and nothing while it is
# off. None: the switch in Administration, Settings, Console decides; True or False here goes before it.
SERIAL_CONSOLE_ENABLED = env_flag("MOLNHEIM_SERIAL_CONSOLE") if os.getenv("MOLNHEIM_SERIAL_CONSOLE") else None

SOCKETIO_PORT = 6081
# Listen on localhost only; the console page reaches socketiod through the
# nginx /socket.io/ location.
SOCKETIO_HOST = "127.0.0.1"

# List of console listen addresses: the panel opens a console through SSH, so localhost is enough for it.
# Beyond it, a console viewer on another machine (the .vv file) can connect
QEMU_CONSOLE_LISTENER_ADDRESSES = (
    ("127.0.0.1", _("Localhost")),
    ("0.0.0.0", _("All interfaces")),
)

# the keymaps of QEMU's -k option
QEMU_KEYMAPS = [
    "ar",
    "da",
    "de",
    "de-ch",
    "en-gb",
    "en-us",
    "es",
    "et",
    "fi",
    "fo",
    "fr",
    "fr-be",
    "fr-ca",
    "fr-ch",
    "hr",
    "hu",
    "is",
    "it",
    "ja",
    "lt",
    "lv",
    "mk",
    "nl",
    "nl-be",
    "no",
    "pl",
    "pt",
    "pt-br",
    "ru",
    "sl",
    "sv",
    "th",
    "tr",
]

# Keepalive interval and count for libvirt connections
LIBVIRT_KEEPALIVE_INTERVAL = 5
LIBVIRT_KEEPALIVE_COUNT = 5

NEW_USER_DEFAULT_INSTANCES = []
# Days the owners of a VM that vanished from its compute are kept, in case it comes back
INSTANCE_OWNERSHIP_RETENTION_DAYS = 30


# OTP Config
# None: the switch in Administration, Settings, Login decides; True or False here goes before it
OTP_ENABLED = None


# REST Framework & OpenAPI (drf-spectacular)
REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # An API token, or a session: a password alone (HTTP Basic) must not reach
    # the API, as it would skip the OTP second factor the login form enforces;
    # tokens are made in a session. The token class comes first, so a refused
    # request gets 401 with its challenge, not 403.
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "accounts.auth.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    # A view that forgets its own permission_classes is not public.
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
}

# API tokens (django-rest-knox): kept as SHA-512 digests, sent as
# "Authorization: Token mol_..."; made and deleted on the profile page
KNOX_TOKEN_MODEL = "accounts.ApiToken"
REST_KNOX = {"TOKEN_PREFIX": "mol_"}
# knox stays installed for its token code, but its migrations would create a
# knox_authtoken table that accounts.ApiToken replaces
MIGRATION_MODULES = {"knox": None}

SPECTACULAR_SETTINGS = {
    "TITLE": "Molnheim REST-API",
    "DESCRIPTION": "Molnheim REST API",
    "VERSION": "v1",
    "SERVE_INCLUDE_SCHEMA": False,
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAuthenticated"],
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
}

# EMAIL Config (SMTP; override through the environment)
# the relay saved in Administration, Settings, E-mail goes before what is here (appsettings.mail)
EMAIL_BACKEND = "appsettings.mail.Backend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
# none, starttls (encrypted after the greeting) or tls (encrypted from the start); EMAIL_USE_TLS=1 or 0 is the older way to say the first two
EMAIL_SECURITY = os.getenv("EMAIL_SECURITY", "").lower() or ("starttls" if env_flag("EMAIL_USE_TLS", "1") else "none")
if EMAIL_SECURITY not in ("none", "starttls", "tls"):
    raise ImproperlyConfigured(f"EMAIL_SECURITY must be none, starttls or tls, not {EMAIL_SECURITY!r}")
EMAIL_USE_TLS, EMAIL_USE_SSL = EMAIL_SECURITY == "starttls", EMAIL_SECURITY == "tls"
EMAIL_PORT = int(os.getenv("EMAIL_PORT") or {"none": 25, "tls": 465}.get(os.getenv("EMAIL_SECURITY", "").lower(), 587))
EMAIL_VERIFY_CERTIFICATE = env_flag("EMAIL_VERIFY", "1")
## sender's email-id
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
## password associated with above email-id
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
# the mails' From: relays take mail only from their account (Django's own default is webmaster@localhost)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL") or EMAIL_HOST_USER or "webmaster@localhost"
# seconds an SMTP server may take to answer; without it a server that stops answering holds the request for good
EMAIL_TIMEOUT = 10

# LDAP, set up in config/local_settings.py (doc/ldap.md): seconds to connect and for
# each answer, as python-ldap waits for a server without end
if HAS_LDAP:
    AUTH_LDAP_CONNECTION_OPTIONS = {ldap.OPT_NETWORK_TIMEOUT: 5, ldap.OPT_TIMEOUT: 10}

# LDAP / Active Directory from the environment (MOLNHEIM_LDAP_ENABLED=1 and MOLNHEIM_LDAP_*,
# molnheim/ldap_env.py), for Docker; config/local_settings.py below can still change it
from molnheim import ldap_env  # noqa: E402

if ldap_env.enabled():
    if not HAS_LDAP:
        raise ImproperlyConfigured("MOLNHEIM_LDAP_ENABLED=1 needs python-ldap and django-auth-ldap (conf/requirements-ldap.txt)")
    from django_auth_ldap.config import LDAPGroupQuery  # noqa: E402

    globals().update(ldap_env.ldap_settings(os.environ, ldap, LDAPSearch, NestedActiveDirectoryGroupType, LDAPGroupQuery))
    if "django_auth_ldap.backend.LDAPBackend" not in AUTHENTICATION_BACKENDS:
        AUTHENTICATION_BACKENDS.append("django_auth_ldap.backend.LDAPBackend")

# Single sign-on with OpenID Connect from the environment (MOLNHEIM_OIDC_ENABLED=1 and MOLNHEIM_OIDC_*,
# molnheim/oidc_env.py, doc/sso.md); {} when off
from molnheim import oidc_env  # noqa: E402

OIDC = oidc_env.oidc_settings(os.environ)

# This installation's own settings: config/local_settings.py, which updates do not
# change (Docker keeps it in the config volume). It runs here, after the defaults
# above and with their names, so it sets or changes any of them, for example
#   ALLOWED_HOSTS += ["panel.example.com"]
# or the LDAP options (doc/ldap.md). A value worked out above from another
# (DEFAULT_FROM_EMAIL, the log file) is not worked out again.
LOCAL_SETTINGS = BASE_DIR / "config" / "local_settings.py"
try:
    local_settings = LOCAL_SETTINGS.read_bytes()  # bytes: Python reads its encoding, a BOM too
except FileNotFoundError:  # one that cannot be read stops the panel, not silently
    local_settings = None
if local_settings is not None:
    exec(compile(local_settings, str(LOCAL_SETTINGS), "exec"))
