"""Letting the panel in on a new host without a terminal on the panel's side: the command that adds the panel's key on the
host, and the host's own key, shown for the administrator to compare before the panel trusts it."""
import fcntl
import os
import re
import subprocess
from pathlib import Path
from shlex import quote

from django.core import signing
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from admin.decorators import superuser_only
from logs.audit import audit
from molnheim.middleware import error_text
from vrtManager.util import OperationError

from .ssh import identities
from .validators import validate_hostname

SALT, REPLACE = "molnheim.host-key", "molnheim.host-key.replace"
SHOWN = 900  # seconds a key shown can be trusted
KINDS = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "rsa-sha2-512", "ssh-rsa")  # the best first
FILES = {"ssh-ed25519": "ssh_host_ed25519_key.pub", "ssh-rsa": "ssh_host_rsa_key.pub"}


def folder():
    return Path.home() / ".ssh"


def public_key(address=""):
    """The public key the panel signs in to the address with, or None. The private one is never read."""
    try:
        name = identities(os.environ).get(address.lower(), "id_ed25519")
        path = folder() / f"{name}.pub"
        if path.is_symlink() or not path.is_file():
            return None
        key = path.read_text(encoding="ascii").strip()
    except (OSError, ValueError, ValidationError):
        return None
    return key if re.fullmatch(r"(ssh|ecdsa|sk)-[a-z0-9@.-]+ [A-Za-z0-9+/=]+( [\w@.+-]*)?", key) else None


def command(address=""):
    """What lets the panel in, run on the host as the SSH user; running it twice adds nothing."""
    key = public_key(address)
    if key is None:
        return None
    return (f"mkdir -p -m 700 ~/.ssh && {{ grep -qF {quote(key.split()[1])} ~/.ssh/authorized_keys 2>/dev/null || echo {quote(key)} >> ~/.ssh/authorized_keys; }}"
            " && chmod 600 ~/.ssh/authorized_keys")


def _tool(*words):
    try:
        return subprocess.run(words, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as err:
        raise OperationError(gettext_noop("The host's key could not be read")) from err


def target(address):
    """(the name ssh knows the host by, its port): the panel's SSH configuration may give it another."""
    validate_hostname(address)
    found = dict(line.split(" ", 1) for line in _tool("ssh", "-G", "--", address).stdout.splitlines() if " " in line)
    if found.get("proxyjump", "none") != "none" or found.get("proxycommand", "none") != "none":
        raise OperationError(gettext_noop("The panel reaches this host through another one: verify its key in config/ssh/known_hosts by hand"))
    return found.get("hostname", address), found.get("port", "22")


def _known(name):
    """The keys the panel trusts the host with: {(kind, key)}"""
    path = folder() / "known_hosts"
    if not path.is_file():
        return set()
    lines = _tool("ssh-keygen", "-F", name, "-f", str(path)).stdout.splitlines()
    return {tuple(line.split()[1:3]) for line in lines if line and not line.startswith(("#", "@")) and len(line.split()) >= 3}


def fingerprint(line):
    try:
        done = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", "-"], input=line + "\n", capture_output=True, text=True, timeout=5)
        return done.stdout.split()[1] if done.returncode == 0 else None
    except (OSError, IndexError, subprocess.TimeoutExpired):
        return None


def read(address):
    """The key the host shows: {name, kind, line, fingerprint, state}, state new, known or changed."""
    host, port = target(address)
    validate_hostname(host)
    found = {}
    for line in _tool("ssh-keyscan", "-T", "5", "-p", port, "--", host).stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and not line.startswith("#") and parts[1] in KINDS and re.fullmatch(r"[A-Za-z0-9+/=]+", parts[2]):
            found[parts[1]] = parts[2]
    if not found:
        raise OperationError(gettext_noop("No SSH server answers at this address"))
    name = host if port == "22" else f"[{host}]:{port}"
    known = _known(name)
    kind = next((kind for kind in KINDS if (kind, found.get(kind)) in known), None) or next(kind for kind in KINDS if kind in found)
    line = f"{name} {kind} {found[kind]}"
    mark = fingerprint(line)
    if mark is None:
        raise OperationError(gettext_noop("The host's key could not be read"))
    state = "known" if (kind, found[kind]) in known else "changed" if known else "new"
    return {"name": name, "kind": kind, "line": line, "fingerprint": mark, "state": state, "old": sorted(known) if state == "changed" else []}


def trust(line, old=None):
    """Writes a key that was shown and approved to known_hosts; not twice, and never beside another key of that host. old: the keys that were shown
    as those it takes the place of."""
    name, kind, key = line.split()
    path = folder() / "known_hosts"
    with _held():
        known = _known(name)
        if (kind, key) in known:
            return
        if known and (old is None or known != {tuple(key) for key in old}):
            raise OperationError(gettext_noop("The panel already trusts another key of this host"))
        if path.is_symlink():
            raise OperationError(gettext_noop("The host's key could not be saved"))
        if known:
            _tool("ssh-keygen", "-R", name, "-f", str(path))
            path.with_name("known_hosts.old").unlink(missing_ok=True)
            if _known(name):  # it could not: two keys of one host are never trusted
                raise OperationError(gettext_noop("The host's key could not be saved"))
        before = path.read_bytes() if path.exists() else b""
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "ab") as stream:
            stream.write((b"\n" if before and not before.endswith(b"\n") else b"") + line.encode() + b"\n")


class _held:
    """One writer of known_hosts at a time."""

    def __enter__(self):
        self.descriptor = os.open(folder(), os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(self.descriptor, fcntl.LOCK_EX)

    def __exit__(self, *_raised):
        os.close(self.descriptor)


@never_cache
@superuser_only
@require_POST
def host_key(request):
    """The key of the host written in the form; with trust=, a key shown before, that one is trusted from now on."""
    address = request.POST.get("hostname", "").strip()
    try:
        if not request.POST.get("trust"):
            found = read(address)
            text = {"new": _("Compare this with what the host itself says, then trust it."),
                    "known": _("The panel knows this key and trusts it."),
                    "changed": _("Another key than the one the panel trusts. That is so after the host was installed again, but also when another machine answers in its place. "
                                 "Compare it on the host itself before you replace the old one.")}[found["state"]]
            answer = {"ok": found["state"] != "changed", "state": found["state"], "text": text, "kind": found["kind"], "fingerprint": found["fingerprint"],
                      "compare": f"ssh-keygen -lf /etc/ssh/{FILES.get(found['kind'], 'ssh_host_ecdsa_key.pub')}", "command": command(address)}
            if found["state"] == "new":
                answer["trust"] = signing.dumps(found["line"], salt=SALT)
            elif found["state"] == "changed":
                answer["replace"] = signing.dumps([found["line"], found["old"]], salt=REPLACE)
                answer["old"] = [f"{kind} {fingerprint(' '.join((found['name'], kind, key)))}" for kind, key in found["old"]]
            return JsonResponse(answer)
        if request.POST.get("replace"):
            line, old = signing.loads(request.POST["trust"], salt=REPLACE, max_age=SHOWN)
        else:
            line, old = signing.loads(request.POST["trust"], salt=SALT, max_age=SHOWN), None
        was = "" if old is None else " in place of " + ", ".join(str(fingerprint(f"{line.split()[0]} {kind} {key}")) for kind, key in old)
        with audit(request, None, f"SSH key of {line.split()[0]}", f"trust {fingerprint(line)}{was}"):
            trust(line, old)
    except signing.BadSignature:
        return JsonResponse({"ok": False, "text": _("It took too long: read the key again.")})
    except ValidationError as err:
        return JsonResponse({"ok": False, "text": " ".join(err.messages)})
    except (OperationError, OSError) as err:
        return JsonResponse({"ok": False, "text": error_text(request, err) if isinstance(err, OperationError) else _("The host's key could not be saved")})
    return JsonResponse({"ok": True, "state": "known", "text": _("The panel trusts this host now. Test the connection next.")})
