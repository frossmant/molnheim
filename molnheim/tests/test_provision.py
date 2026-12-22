# Modified for Molnheim.
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from conf.docker.provision import fingerprint, ssh, tls


class ProvisionTests(TestCase):
    def test_tls_renewal_and_operator_certificate(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            env = {"WEBVIRTCLOUD_TLS": "1", "ALLOWED_HOSTS": "nas,10.0.0.1",
                   "CSRF_TRUSTED_ORIGINS": "https://panel.test:8443"}
            tls(folder, env)
            cert = folder / "molnheim.crt"
            first = fingerprint(cert)
            self.assertIn("DNS:panel.test", (folder / ".generated").read_text())
            self.assertEqual((folder / "molnheim.key").stat().st_mode & 0o777, 0o600)
            tls(folder, env)
            self.assertEqual(first, fingerprint(cert))
            env["ALLOWED_HOSTS"] = "new.test"
            tls(folder, dict(env, MOLNHEIM_TLS_AUTO_RENEW="false"))
            self.assertEqual(first, fingerprint(cert))
            with self.assertRaises(ValueError):
                tls(folder, dict(env, MOLNHEIM_TLS_DAYS="0"))
            tls(folder, env)
            self.assertNotEqual(first, fingerprint(cert))
            (folder / ".generated").write_text('{"sha256":"different"}')
            old = cert.read_bytes()
            tls(folder, dict(env, ALLOWED_HOSTS="another.test"))
            self.assertEqual(old, cert.read_bytes())

    def test_preserve_existing_ssh(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "custom").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
            (folder / "config").write_text("Host example")
            ssh(folder)
            self.assertFalse((folder / "id_ed25519").exists())
            self.assertEqual((folder / "config").read_text(), "Host example")
