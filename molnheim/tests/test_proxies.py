"""The proxies in front of the bundled nginx (MOLNHEIM_TRUSTED_PROXIES)."""
import tempfile
from pathlib import Path

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from molnheim import proxies

ROUTES = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\neth0\t00000000\t01001FAC\t0003\t0\t0\t0\t00000000\neth0\t00001FAC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"


class ProxyTests(SimpleTestCase):
    def test_what_nginx_is_told(self):
        with tempfile.TemporaryDirectory() as folder:
            routes = Path(folder, "route")
            routes.write_text(ROUTES)
            self.assertEqual(proxies.networks("gateway, 10.1.0.0/16 fd00::1", routes=routes), ["172.31.0.1/32", "10.1.0.0/16", "fd00::1/128"])
            routes.write_text(ROUTES.splitlines()[0])
            with self.assertRaises(ValueError):
                proxies.networks("gateway", routes=routes)
        self.assertEqual(proxies.directives(" "), "")
        self.assertIn("set_real_ip_from 192.0.2.1/32;\nreal_ip_header X-Forwarded-For;", proxies.directives("192.0.2.1"))
        for bad in ("0.0.0.0/0", "::/0", "proxy.example.com", "10.0.0.1;evil"):
            with self.subTest(bad), self.assertRaises(ValueError):
                proxies.networks(bad)


class HintTests(TestCase):
    def test_the_health_page_tells_of_a_proxy_that_is_not_named(self):
        self.client.force_login(User.objects.create_superuser("boss"))

        def page(real, told):
            return self.client.get(reverse("admin:health"), REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP=real, HTTP_X_FORWARDED_FOR=told)
        self.assertContains(page("172.31.0.1", "198.51.100.7, 172.31.0.1"), "MOLNHEIM_TRUSTED_PROXIES=172.31.0.1")
        for real, told in (("198.51.100.7", "198.51.100.7, 198.51.100.7"), ("198.51.100.7", "198.51.100.7")):  # named, or none there
            self.assertNotContains(page(real, told), "MOLNHEIM_TRUSTED_PROXIES")
            self.assertContains(page(real, told), "<code>198.51.100.7</code>")
