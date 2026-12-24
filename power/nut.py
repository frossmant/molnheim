"""Asks a NUT server (upsd of Network UPS Tools; a Synology or QNAP is one too) for a UPS's variables. Reading needs no sign-in."""
import socket

from django.utils.translation import gettext_noop

from vrtManager.util import OperationError

TIMEOUT = 5
LIMIT = 256 * 1024
ERRORS = {
    "ACCESS-DENIED": gettext_noop("The NUT server refuses the panel's address: allow it there"),
    "UNKNOWN-UPS": gettext_noop("The NUT server has no UPS of that name"),
    "DRIVER-NOT-CONNECTED": gettext_noop("The NUT server has lost its UPS"),
    "DATA-STALE": gettext_noop("The NUT server has lost its UPS"),
}


def variables(server, port, unit):
    """{name: value}; raises OperationError."""
    found = {}
    try:
        with socket.create_connection((server, port), timeout=TIMEOUT) as link:
            link.sendall(f"LIST VAR {unit}\n".encode())
            read = 0
            with link.makefile("r", encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    read += len(line)
                    if line.startswith("ERR"):
                        code = line.split()[1] if len(line.split()) > 1 else "?"
                        raise OperationError(ERRORS.get(code, gettext_noop("The NUT server answered %(code)s")), code=code)
                    if line.startswith("END LIST VAR") or read > LIMIT:
                        break
                    parts = line.rstrip("\n").split(" ", 3)
                    if len(parts) == 4 and parts[0] == "VAR":
                        found[parts[2]] = parts[3].strip().strip('"').replace('\\"', '"')
                else:
                    raise OperationError(gettext_noop("The NUT server ended the connection: it may not allow the panel's address"))
    except (OSError, UnicodeError) as error:
        raise OperationError(gettext_noop("The NUT server does not answer: %(error)s"), error=getattr(error, "strerror", None) or str(error)) from None
    if "ups.status" not in found:
        raise OperationError(gettext_noop("The NUT server does not tell the UPS's status"))
    return found
