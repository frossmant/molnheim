"""Validate Linux mount roots before changing ownership."""
import re
from pathlib import Path


def validate(mountinfo):
    targets = {"/srv/molnheim/" + name for name in ("config", "data", "backups", "runtime-logs")}
    roots = {}
    for line in mountinfo.splitlines():
        device, source, target = line.split()[2:5]
        if target not in targets:
            if any(target.startswith(path + "/") for path in targets):
                raise ValueError(f"Nested mount inside {target} is unsupported")
            continue
        path = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), source))
        for other, (disk, root) in roots.items():
            if device == disk and (root.is_relative_to(path) or path.is_relative_to(root)):
                raise ValueError(f"Overlapping storage for {target} and {other}")
        roots[target] = (device, path)
    if roots.keys() != targets:
        raise ValueError("Mount separate config, data, runtime-logs and backups directories")


if __name__ == "__main__":
    validate(Path("/proc/self/mountinfo").read_text())
