"""Root's password and SSH keys of a guest that is shut off, changed in its disk by its host (guest_disk)."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from shlex import quote

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from computes.remote import ssh
from vrtManager import util
from vrtManager.connection import CONN_SSH

TIMEOUT = 120  # guest_disk stops after 100 s by itself
MOST = 64 * 1024  # of an answer


def change_guest(compute, data):
    """Sets root's password or adds an SSH key in the disk of a shut-off VM. Its host runs guest_disk for this one change: nothing is installed. The request goes to its
    input, so no other user of the host sees it, and the input stays open meanwhile: when it ends, the change is stopped."""
    if os.getenv("MOLNHEIM_READ_ONLY_HOSTS") and compute.read_only:
        raise util.OperationError("Read-only compute")
    source = quote(Path(__file__).with_name("guest_disk.py").read_text(encoding="utf-8"))
    run = f"python3 -c 'import sys; exec(sys.argv[1])' {source} --once"
    script = f'export LC_ALL=C PATH="$PATH:/usr/sbin:/sbin"; if [ "$(id -u)" = 0 ]; then exec {run}; else exec sudo -n {run}; fi'
    try:
        # over SSH in place of the shell that reads its script from the input; else the host is the panel's own machine
        command = [*ssh(compute)[:-2], f"exec sh -c {quote(script)}"] if compute.type == CONN_SSH else ["sh", "-c", script]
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
            process.wait(timeout=TIMEOUT)
            answer = process.stdout.read(MOST)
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
