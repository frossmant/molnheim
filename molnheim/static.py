"""Static files whose addresses change with what is in them, so that a browser keeps them until then."""
import hashlib
from functools import cache

from django.contrib.staticfiles.storage import StaticFilesStorage
from django.core.exceptions import SuspiciousFileOperation


class VersionedStaticFiles(StaticFilesStorage):
    """/static/js/x.js?v=<digest of the collected file>: nginx lets a browser keep what has a version (conf/docker/site.conf).
    A file that is not collected, as in development, has none and is asked for again each time."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._version = cache(self._digest)  # a new version of the panel comes with new processes

    def _digest(self, name):
        try:
            with open(self.path(name), "rb") as file:
                return hashlib.file_digest(file, "sha256").hexdigest()[:12]
        except (OSError, SuspiciousFileOperation):  # a directory too
            return ""

    def url(self, name):
        url = super().url(name)
        version = self._version(name) if self.location and name and "?" not in name else ""
        return f"{url}?v={version}" if version else url
