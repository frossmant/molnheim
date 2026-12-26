"""Service checks, against a small web server: what is tried, when it is told, and that a VM that is off is no fault."""
import http.server
import ssl
import subprocess
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import PropertyMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserInstance
from computes.models import Compute
from instances import attention, services
from instances.models import Instance, ServiceCheck, ServiceDay
from operations.models import Alert, NotifyTarget
from operations.utils import words


class Page(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):
        self.send_response(self.status)
        self.send_header("Location", "/elsewhere")
        self.end_headers()
        self.wfile.write("Welcome to the shöp".encode())

    def log_message(self, *args):
        pass


class ServiceTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", cls.folder / "key.pem", "-out",
                        cls.folder / "cert.pem", "-subj", "/CN=127.0.0.1", "-days", "5"], check=True, capture_output=True)

    def server(self, tls=False):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (Page,), {}))
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.folder / "cert.pem", self.folder / "key.pem")
            server.socket = context.wrap_socket(server.socket, server_side=True)
        server.handle_error = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def close():
            server.shutdown()
            server.server_close()
        server.close = close
        return server

    def setUp(self):
        self.boss = User.objects.create_superuser("boss")
        self.client.force_login(self.boss)
        host = Compute.objects.create(name="h1", hostname="192.0.2.7", login="root", type=2)
        self.vm = Instance.objects.create(compute=host, name="shop", uuid="u1")
        NotifyTarget.objects.create(name="m", kind="email", config={}, events=["service.down", "service.certificate"])
        self.enterContext(patch.object(Instance, "proxy", new_callable=PropertyMock)).return_value.get_status.return_value = 1
        self.url = reverse("instances:services", args=[self.vm.pk])
        services._running = None

    def check(self, **values):
        return ServiceCheck.objects.create(instance=self.vm, name="web", **values)

    def look(self, check):
        services.look(ServiceCheck.objects.select_related("instance__compute").get(pk=check.pk))
        check.refresh_from_db()
        return check.state

    def test_a_page_that_fails_is_told_after_the_failures_asked_for_and_again_when_it_is_back(self):
        server = self.server()
        self.addCleanup(server.close)
        check = self.check(url=f"http://127.0.0.1:{server.server_port}/", contains="shöp")
        self.assertEqual(self.look(check), "ok")
        self.assertIsNotNone(check.took)
        server.RequestHandlerClass.status = 503
        self.assertEqual(self.look(check), "ok")  # once is not told
        self.assertFalse(Alert.objects.exists())
        self.assertEqual(self.look(check), "down")
        self.look(check)
        self.assertEqual((words(Alert.objects.get().subject), words(Alert.objects.get().text)), ("web on shop does not answer", "The server answers 503 Service Unavailable"))
        self.assertEqual([row.name for row in attention.found()["services"]], ["web"])
        self.assertContains(self.client.get(reverse("attention")), "The server answers 503")
        server.RequestHandlerClass.status = 302  # a page that leads to its sign-in answers
        self.assertEqual(self.look(check), "ok")
        self.assertTrue(Alert.objects.latest("pk").resolved)
        day = ServiceDay.objects.get()
        self.assertEqual((day.tried, day.answered), (5, 2))
        self.assertContains(self.client.get(reverse("services")), 'data-day="some"')
        (row,) = self.client.get("/api/v1/services/").json()["services"]
        self.assertEqual((row["state"], row["answered_percent"], [(one["tried"], one["answered"]) for one in row["days"]]), ("ok", 40.0, [(5, 2)]))
        from django.contrib.auth import get_user_model
        from molnheim.metrics import collect
        self.assertIn('molnheim_service_up{service="web",vm="shop",uuid="', collect(get_user_model().objects.filter(is_superuser=True).first()))
        ServiceCheck.objects.update(contains="something else", tries=1)
        self.assertEqual(self.look(check), "down")
        self.assertIn("something else", words(check.said))

    def test_a_vm_that_is_off_is_no_fault(self):
        server = self.server()
        port = server.server_port
        server.close()
        check = self.check(kind="tcp", host="127.0.0.1", port=port, tries=1)
        self.vm.proxy.get_status.return_value = 5
        self.assertEqual(self.look(check), "off")
        self.assertFalse(ServiceDay.objects.exists() or Alert.objects.exists())
        self.vm.proxy.get_status.return_value = 1
        self.assertEqual(self.look(check), "down")
        self.assertEqual(words(check.said), "Nothing listens on this port")

    def test_a_certificate(self):
        server = self.server(tls=True)
        self.addCleanup(server.close)
        check = self.check(kind="tls", host="127.0.0.1", port=server.server_port, verify=False)
        self.assertEqual(self.look(check), "soon")
        self.assertEqual((check.ends - timezone.now()).days, 4)
        self.look(check)
        self.assertEqual([row.event for row in Alert.objects.all()], ["service.certificate"])
        ServiceCheck.objects.update(warn_days=2)
        self.assertEqual(self.look(check), "ok")
        ServiceCheck.objects.update(verify=True, tries=1)
        self.assertEqual(self.look(check), "down")
        self.assertIn("not trusted", words(check.said))
        page = self.check(url=f"https://127.0.0.1:{server.server_port}/", verify=False, warn_days=2)
        self.assertEqual(self.look(page), "ok")
        self.assertIsNotNone(page.ends)

    def test_the_worker_tries_what_is_due(self):
        now = timezone.now()
        due = self.check(kind="tcp", host="127.0.0.1", port=1)
        self.check(kind="tcp", host="127.0.0.1", port=1, tried_at=now - timedelta(minutes=2))
        self.check(kind="tcp", host="127.0.0.1", port=1, enabled=False)
        late = self.check(kind="tcp", host="127.0.0.1", port=1, tried_at=now - timedelta(minutes=5))
        self.assertEqual(services.due(now), [due, late])

    def test_the_pages(self):
        server = self.server()
        self.addCleanup(server.close)
        data = {"name": "Shop", "kind": "http", "url": f"http://127.0.0.1:{server.server_port}/", "warn_days": 14, "every": 5, "tries": 2, "enabled": "on", "verify": "on"}
        self.assertContains(self.client.get(self.url), "Add a check")
        self.client.post(self.url, data)
        check = ServiceCheck.objects.get()
        self.assertEqual(check.state, "ok")
        self.client.post(self.url + f"?check={check.pk}", {**data, "kind": "tcp", "host": "127.0.0.1", "port": server.server_port, "every": 1})
        check.refresh_from_db()
        self.assertEqual((check.kind, check.url, check.port, check.every, check.state), ("tcp", "", server.server_port, 1, "ok"))
        for bad in ({"url": "ftp://x"}, {"url": "http://user:pw@x/"}, {"url": "http://[bad"}, {"kind": "tcp", "host": "x y", "port": 5}, {"kind": "tcp", "host": "x", "port": ""}, {"every": 0}):
            self.client.post(self.url, {**data, **bad})
        self.assertEqual(ServiceCheck.objects.count(), 1)
        self.assertContains(self.client.get(reverse("services")), "127.0.0.1:")
        user = User.objects.create_user("owner")
        UserInstance.objects.create(user=user, instance=self.vm)
        self.client.force_login(user)
        self.assertContains(self.client.get(self.url), "Shop")
        self.assertNotContains(self.client.get(self.url), "Add a check")
        change = reverse("instances:service_change", args=[self.vm.pk, check.pk])
        self.client.post(self.url, data)
        self.client.post(change, {"delete": "1"})
        self.assertEqual(ServiceCheck.objects.count(), 1)
        self.client.force_login(self.boss)
        self.client.post(change, {"delete": "1"})
        self.assertFalse(ServiceCheck.objects.exists())
