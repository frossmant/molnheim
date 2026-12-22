# Modified for Molnheim.
"""Local metadata for the administrator. Never read a private key."""
from datetime import datetime, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes


def installation(base, home=None):
    data = base / "data"
    result = {}
    try:
        path = data / "tls" / "molnheim.crt"
        cert = x509.load_pem_x509_certificate(path.read_bytes())
        result["expires"] = cert.not_valid_after_utc
        result["fingerprint"] = cert.fingerprint(hashes.SHA256()).hex()
    except (OSError, ValueError):
        pass
    try:
        path = (home or Path.home()) / ".ssh" / "id_ed25519.pub"
        if path.is_file() and not path.is_symlink():
            algorithm, encoded, *_ = path.read_text().split()
            if algorithm == "ssh-ed25519":
                result["ssh"] = f"{algorithm} {encoded}"
    except (OSError, ValueError):
        pass
    try:
        result["ca"] = sorted(item.name for item in (data / "ca").glob("*.crt")
                              if item.is_file() and not item.is_symlink())
        stamps = [item.stat().st_mtime for item in (base / "backups").glob("webvirtcloud-backup-*")
                  if (item / "secret_key").is_file() and
                  ((item / "db.sqlite3").is_file() or (item / "db.pgdump").is_file())]
        if stamps:
            result["backup"] = datetime.fromtimestamp(max(stamps), timezone.utc)
    except OSError:
        pass
    return result
