"""Container-wide endpoint policy shared by web, console and worker processes."""
import os


def read_only(host):
    endpoints = os.environ.get("MOLNHEIM_READ_ONLY_HOSTS", "")
    return bool(endpoints and host and host.lower().rstrip(".") in {
        item.strip().lower().rstrip(".") for item in endpoints.split(",") if item.strip()
    })
