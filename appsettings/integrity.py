"""Detect accidental corruption in a trusted backup, including its credentials."""
import hashlib
import json
from pathlib import Path

from django.core.management.base import CommandError

MANIFEST = "checksums.json"


def checksums(*roots):
    result = {}
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            name = path.relative_to(root).as_posix()
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise CommandError("Unexpected link or special file in backup")
            if path.is_dir() or name == MANIFEST:
                continue
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            result[name] = digest.hexdigest()
    return result


def verify(root, *others):
    try:
        index = root / MANIFEST
        if index.is_symlink():
            raise CommandError("Unsafe backup manifest")
        expected = json.loads(index.read_text())
        if not expected or expected != checksums(root, *others):
            raise CommandError("Backup checksum mismatch")
    except (ValueError, OSError) as exc:
        raise CommandError("Missing or unreadable backup manifest") from exc
