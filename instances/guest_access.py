# Modified for Molnheim.
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
from pathlib import Path
from shlex import quote

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from computes.remote import ssh
from vrtManager import util
from vrtManager.connection import CONN_SSH, CONNECT_TIMEOUT


GSTFSD_PORT = 16510
GSTFSD_TIMEOUT = 120  # gstfsd answers within its 100 s limit for a request (GSTFSD_DEADLINE)
GSTFSD_MAX_FRAME = 64 * 1024  # a challenge or a reply of gstfsd is far shorter


def change_guest(compute, data):
    """Sets root's password or adds an SSH key in the disk of a shut-off VM: over SSH where the panel reaches the host so,
    else through the host's gstfsd."""
    return over_ssh(compute, data) if compute.type == CONN_SSH else gstfsd_request(compute, data)


def over_ssh(compute, data):
    """Runs conf/daemon/gstfsd on the host for this one change: nothing is installed there and no port is open. The request goes to its
    input, so no other user of the host sees it, and the input stays open meanwhile: when it ends, the change is stopped."""
    if os.getenv("MOLNHEIM_READ_ONLY_HOSTS") and compute.read_only:
        raise util.OperationError("Read-only compute")
    source = quote(Path(settings.BASE_DIR, "conf", "daemon", "gstfsd").read_text(encoding="utf-8"))
    run = f"python3 -c 'import sys; exec(sys.argv[1])' {source} --ssh"
    script = f'export LC_ALL=C PATH="$PATH:/usr/sbin:/sbin"; if [ "$(id -u)" = 0 ]; then exec {run}; else exec sudo -n {run}; fi'
    try:
        command = [*ssh(compute)[:-2], f"exec sh -c {quote(script)}"]  # in place of the shell that reads its script from the input
    except ValidationError as err:
        raise util.OperationError(_("The host's address or login is not valid")) from err
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        except OSError as err:
            raise util.OperationError(_("The host could not be asked over SSH: %(err)s") % {"err": err}) from err
        try:
            process.stdin.write(json.dumps(data).encode() + b"\n")
            process.stdin.flush()
            process.wait(timeout=GSTFSD_TIMEOUT)
            answer = process.stdout.read(GSTFSD_MAX_FRAME)
        except subprocess.TimeoutExpired as err:
            raise util.OperationError(_("The host did not finish in time")) from err
        except OSError:  # it left before it read the request: its error says why
            process.wait(timeout=5)
            answer = b""
        finally:
            process.kill()
            process.wait()
            process.stdout.close()
            try:
                process.stdin.close()
            except OSError:
                pass  # what was not taken
        errors.seek(0)
        said = errors.read(4096).decode("utf-8", "replace").strip().splitlines()
    for line in answer.decode("utf-8", "replace").splitlines():
        if line.startswith("@reply "):
            reply = json.loads(line[7:])
            if reply["return"] != "success":
                raise util.OperationError(reply["message"])
            return reply
    if any("sudo" in line for line in said):
        raise util.OperationError(_("The panel's SSH user on the host must be root, or allowed to run python3 by sudo without a password"))
    raise util.OperationError(_("The host could not be asked over SSH: %(err)s") % {"err": said[-1] if said else process.returncode})


def gstfsd_mac(key, kind, challenge, nonce, payload):
    """The HMAC-SHA256 gstfsd signs and checks with (see conf/daemon/gstfsd)."""
    message = "\n".join(("gstfsd-v1", kind, challenge, nonce, payload)).encode()
    return hmac.new(bytes.fromhex(key), message, hashlib.sha256).hexdigest()


def gstfsd_request(compute, data):
    """Send one request to the compute's gstfsd, signed with its key, and
    return the reply gstfsd signed for it; an error reply or a failed or
    unsigned exchange raises OperationError with the reason."""
    if os.getenv("MOLNHEIM_READ_ONLY_HOSTS") and compute.read_only:
        raise util.OperationError("Read-only compute")
    if not compute.gstfsd_key:
        raise util.OperationError(_("Set the gstfsd key of %(compute)s first (Hosts, edit the host)") % {
            "compute": compute.name})
    try:
        # the host name may resolve to IPv4 or IPv6
        # a host that is down is told in seconds, as libvirt's; the change itself may take GSTFSD_TIMEOUT
        s = socket.create_connection((compute.hostname, GSTFSD_PORT), timeout=CONNECT_TIMEOUT)
    except OSError as err:
        raise util.OperationError(_("gstfsd error: %(err)s") % {"err": err}) from err
    try:
        s.settimeout(GSTFSD_TIMEOUT)
        stream = s.makefile("rb")
        first = json.loads(stream.readline(GSTFSD_MAX_FRAME))
        if "error" in first:  # busy: gstfsd took no request
            raise ValueError(first["error"])
        challenge = first["challenge"]
        nonce, request = secrets.token_hex(32), json.dumps(data)
        s.sendall(json.dumps({"nonce": nonce, "request": request,
                              "mac": gstfsd_mac(compute.gstfsd_key, "request", challenge, nonce, request)}).encode())
        # gstfsd sends one reply and closes the connection
        answer = stream.read(GSTFSD_MAX_FRAME + 1)
        if len(answer) > GSTFSD_MAX_FRAME:
            raise ValueError("the reply is too long")
        frame = json.loads(answer)
        reply = json.loads(frame["reply"])
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise util.OperationError(_("gstfsd error: %(err)s") % {"err": err}) from err
    finally:
        s.close()
    given = frame.get("mac")
    if not (isinstance(given, str) and re.fullmatch(r"[0-9a-f]{64}", given) and hmac.compare_digest(
            given, gstfsd_mac(compute.gstfsd_key, "reply", challenge, nonce, frame["reply"]))):
        # gstfsd refused the request (a wrong key): its error says so; any
        # other reply that is not signed is no answer of gstfsd
        refused = isinstance(reply, dict) and reply.get("return") == "error"
        raise util.OperationError(_("gstfsd error: %(err)s") % {
            "err": reply.get("message") if refused else _("the reply is not signed with the key")})
    if reply["return"] != "success":
        raise util.OperationError(reply["message"])
    return reply
