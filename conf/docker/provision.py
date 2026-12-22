# Modified for Molnheim.
"""Run as the panel user. Write only to dedicated persistent directories."""
import hashlib
import ipaddress
import json
import os
import re
import ssl
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


def names(env):
    hosts = {"localhost", "127.0.0.1"}
    for var in ("ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS", "MOLNHEIM_HOSTNAME"):
        for raw in (env.get("MOLNHEIM_" + var) or env.get(var, "")).split(","):
            raw = raw.strip()
            if not raw or raw == "*":
                continue
            if var == "CSRF_TRUSTED_ORIGINS":
                raw = urlsplit(raw).hostname or ""
            hosts.add(raw.strip("[]").lower().rstrip("."))
    result = []
    for host in sorted(hosts):
        try:
            result.append("IP:" + str(ipaddress.ip_address(host)))
        except ValueError:
            host = ("*" + host if host.startswith(".") else host).encode("idna").decode()
            if not re.fullmatch(r"(?:\*\.)?[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", host):
                raise ValueError(f"Invalid certificate hostname: {host!r}") from None
            result.append("DNS:" + host)
    return result


def fingerprint(cert):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()


def flag(value):
    if value.lower() not in ("true", "false", "0", "1"):
        raise ValueError("Expected true, false, 1 or 0 for TLS switches")
    return value.lower() in ("true", "1")


def tls(folder, env):
    cert, key, marker = (folder / f for f in ("molnheim.crt", "molnheim.key", ".generated"))
    if any(p.is_symlink() for p in (folder, cert, key, marker)):
        raise ValueError("TLS files must be ordinary files")
    if cert.exists() != key.exists():
        raise ValueError("Provide both molnheim.crt and molnheim.key")
    if key.exists():
        key.chmod(0o600)
    if not flag(env.get("MOLNHEIM_TLS") or env.get("WEBVIRTCLOUD_TLS") or "0"):
        return
    days = int(env.get("MOLNHEIM_TLS_DAYS") or "3650")
    if not 1 <= days <= 3650:
        raise ValueError("MOLNHEIM_TLS_DAYS must be between 1 and 3650")
    renew = flag(env.get("MOLNHEIM_TLS_AUTO_RENEW") or "1")
    if cert.exists() and not renew:
        return
    sans = names(env)
    if cert.exists():
        try:
            previous = json.loads(marker.read_text())
        except (FileNotFoundError, ValueError):
            return
        if not isinstance(previous, dict) or previous.get("sha256") != fingerprint(cert):
            return
        fresh = subprocess.run(["openssl", "x509", "-in", cert, "-noout", "-checkend", str(min(2592000, days * 43200))],
                               stdout=subprocess.DEVNULL).returncode == 0
        if previous.get("sans") == sans and fresh:
            return

    from tempfile import TemporaryDirectory
    with TemporaryDirectory(dir=folder) as temp:
        tmp = Path(temp)
        args = ["openssl", "req", "-new", "-x509", "-days", str(days), "-subj", "/CN=Molnheim",
                "-addext", "subjectAltName=" + ",".join(sans), "-out", tmp / "cert"]
        if key.exists():
            args += ["-key", key]
        else:
            args += ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", tmp / "key"]
        subprocess.run(args, check=True)
        (tmp / "marker").write_text(json.dumps({"sha256": fingerprint(tmp / "cert"), "sans": sans}) + "\n")
        if not key.exists():
            (tmp / "key").chmod(0o600)
            (tmp / "key").replace(key)
        (tmp / "cert").replace(cert)
        (tmp / "marker").replace(marker)


def ssh(folder):
    for item in folder.iterdir():
        if item.is_file() and not item.is_symlink():
            with item.open("rb") as stream:
                if b"PRIVATE KEY-----" in stream.readline(128):
                    break
    else:
        key = folder / "id_ed25519"
        if key.exists() or key.is_symlink() or key.with_suffix(".pub").exists():
            raise ValueError("Refusing to overwrite an existing SSH key file")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "molnheim", "-f", key], check=True)
        print("Molnheim SSH public key:", key.with_suffix(".pub").read_text().strip())
    config = folder / "config"
    if not config.exists():
        with config.open("x") as stream:
            stream.write("Host *\n    StrictHostKeyChecking accept-new\n")


if __name__ == "__main__":
    os.umask(0o077)
    tls(Path("data/tls"), os.environ)
    ssh(Path("/var/www/.ssh"))
