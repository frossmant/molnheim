# Modified for Molnheim.
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from computes.from_env import ssh_config
from conf.docker.provision import fingerprint, ssh, tls


class ProvisionTests(TestCase):
    def test_tls_renewal_and_operator_certificate(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            env = {"MOLNHEIM_TLS": "1", "ALLOWED_HOSTS": "nas,10.0.0.1",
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

    def test_shared_and_per_host_keys(self):
        env = {"MOLNHEIM_COMPUTES": "one=192.0.2.1,two=192.0.2.2", "MOLNHEIM_COMPUTES_KEY": "id_ed25519"}
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ssh(folder)
            self.assertEqual(ssh_config(env, folder).count("/ssh/id_ed25519"), 2)
            (folder / "other").write_bytes((folder / "id_ed25519").read_bytes())
            rules = ssh_config(dict(env, MOLNHEIM_COMPUTES_KEYS="two=other"), folder)
            self.assertIn("host 192.0.2.2\n    IdentitiesOnly yes\n    IdentityFile /srv/molnheim/config/ssh/other", rules)
            self.assertEqual(rules.count("/ssh/id_ed25519"), 1)
            self.assertEqual((folder / "other").stat().st_mode & 0o777, 0o600)
            self.assertEqual(ssh_config({}, folder), "")

    def test_invalid_key_mappings_fail_before_connection(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "invalid").write_text("not a key")
            (folder / "link").symlink_to(folder / "invalid")
            for mapping in ("one=../private", "one=missing", "one=link", "one=invalid", "unknown=invalid",
                            "one=key,one=other", "one=key\nHost *"):
                with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                    ssh_config({"MOLNHEIM_COMPUTES": "one=192.0.2.1", "MOLNHEIM_COMPUTES_KEYS": mapping}, folder)

    def test_mount_isolation(self):
        from conf.docker.storage import validate
        layout = "\n".join(f"1 0 8:1 /host/{name} /srv/molnheim/{name} rw - ext4 /dev/x rw"
                           for name in ("config", "data", "backups", "runtime-logs"))
        validate(layout)
        with self.assertRaises(ValueError):
            validate(layout.replace("/host/data", "/host/config/data"))
        with self.assertRaises(ValueError):
            validate(layout.replace("/host/data", "/host/backups"))
