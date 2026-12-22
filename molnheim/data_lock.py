# Modified for Molnheim.
"""Shared by live services, exclusive during offline recovery."""
import fcntl
import os


def lock(data, *, exclusive=False):
    fd = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    return fd
