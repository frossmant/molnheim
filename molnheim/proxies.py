"""MOLNHEIM_TRUSTED_PROXIES as the bundled nginx reads it: the proxies in front of it whose X-Forwarded-For tells the
client's address. The container's start writes it: python -m molnheim.proxies."""
import os
import struct
import sys
from ipaddress import ip_address, ip_network
from pathlib import Path

GATEWAY = "gateway"  # the container's own: what Docker shows for a proxy on the Docker host


def gateway(routes="/proc/net/route"):
    """The default gateway's address, or None."""
    for line in Path(routes).read_text().splitlines()[1:]:
        fields = line.split()
        if len(fields) > 3 and fields[1] == "00000000" and int(fields[3], 16) & 2:
            return str(ip_address(struct.pack("<L", int(fields[2], 16))))
    return None


def networks(text, routes="/proc/net/route"):
    """The addresses and networks named; raises ValueError for anything else, and for every address at once."""
    found = []
    for name in text.replace(",", " ").split():
        if name.lower() == GATEWAY:
            name = gateway(routes)
            if name is None:
                raise ValueError("the container has no default gateway")
        network = ip_network(name, strict=False)
        if network.prefixlen == 0:
            raise ValueError(f"{name} would trust everyone: any client could give itself another address")
        found.append(str(network))
    return found


def directives(text, **where):
    trusted = networks(text, **where)
    return "".join(f"set_real_ip_from {network};\n" for network in trusted) + (
        "real_ip_header X-Forwarded-For;\nreal_ip_recursive on;\n" if trusted else "")


def unnamed(request):
    """The address of a proxy in front that is not named, so that every client behind it is taken for it; or None."""
    from accounts.lockout import client_ip

    seen, told = client_ip(request), [part.strip() for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")]
    return seen if len(told) > 1 and told[-1] == seen and told[-2] not in ("", seen) else None


if __name__ == "__main__":
    try:
        sys.stdout.write(directives(os.environ.get("MOLNHEIM_TRUSTED_PROXIES", "")))
    except ValueError as error:
        sys.exit(f"MOLNHEIM_TRUSTED_PROXIES: {error}")
