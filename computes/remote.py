"""Fixed scripts run on a host over the panel's pinned SSH connection."""
from shlex import quote

from computes.validators import validate_hostname, validate_login


def ssh(host):
    """The command that runs the script it is given on its input; raises ValidationError. It never asks for anything, and
    refuses a host whose key it does not know."""
    validate_hostname(host.hostname)
    validate_login(host.login)
    login = ["-l", host.login] if host.login else []
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=3", "-o", "ServerAliveInterval=15", "-o", "ForwardAgent=no",
            "-o", "ClearAllForwardings=yes", *login, "--", host.hostname, "sh", "-s"]


def words(*parts):
    """The parts as words of a shell script, each taken as it is."""
    return " ".join(quote(part) for part in parts)
