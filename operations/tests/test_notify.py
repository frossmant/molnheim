"""The notification targets: what each kind sends, checked against receivers on this host, and their pages."""
import hashlib
import hmac
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from logs.models import Logs
from operations import notify, snmp
from operations.events import EVENTS, USUAL
from operations.models import NotifyTarget
from operations.notify_forms import FORMS

MESSAGE = {"subject": "VM crashed: web\"1", "text": "web1 on srv1: it crashed]", "event": "vm.fault", "name": "VM crashed or stopped by a fault", "level": "critical",
           "resolved": False, "time": "2026-12-24T03:04:05.678+01:00", "host": "srv1", "vm": "web\"1", "uuid": "u-1", "user": "", "url": "https://panel.example.com/jobs/1/",
           "facts": [("Virtual machine", "web1")]}


class Receiver:
    """An HTTP server that keeps what it is sent, and answers with answer."""

    def __init__(self, test, status=200, answer=b'{"success": true}', headers=()):
        self.got = got = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.command, self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(answer)

            do_PUT = do_POST

            def do_GET(self):  # where a redirect would lead
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)


class SenderTests(SimpleTestCase):
    def test_rocket_chat_gets_a_message_in_each_channel_from_its_bot(self):
        chat = Receiver(self)
        notify.send("rocketchat", {"way": "api", "server": chat.url + "/", "user_id": "u", "token": "t", "channels": "#ops, @tommy", "mention": "@here"}, MESSAGE)
        self.assertEqual([path for _method, path, _headers, _body in chat.got], ["/api/v1/chat.postMessage"] * 2)
        _method, _path, headers, body = chat.got[0]
        self.assertEqual((headers["X-Auth-Token"], headers["X-User-Id"]), ("t", "u"))
        body = json.loads(body)
        self.assertEqual(body["channel"], "#ops")
        self.assertTrue(body["text"].startswith("@here "))
        card, = body["attachments"]
        self.assertEqual((card["title_link"], card["fields"]), (MESSAGE["url"], [{"title": "Virtual machine", "value": "web1", "short": True}]))
        self.assertNotIn("alias", body)

    def test_rocket_chat_that_refuses_says_why(self):
        chat = Receiver(self, 400, b'{"success":false,"error":"[invalid-channel]"}')
        with self.assertRaisesRegex(OSError, "invalid-channel"):
            notify.send("rocketchat", {"way": "webhook", "url": chat.url + "/hooks/a/b"}, MESSAGE)
        self.assertNotIn("channel", json.loads(chat.got[0][3]))  # the webhook's own
        chat = Receiver(self, 200, b'{"success":false,"error":"no"}')
        with self.assertRaisesRegex(OSError, "no"):
            notify.send("rocketchat", {"way": "webhook", "url": chat.url}, MESSAGE)

    def test_a_webhook_gets_json_signed(self):
        hook = Receiver(self)
        notify.send("webhook", {"url": hook.url + "/x", "headers": "Authorization: Bearer a:b", "secret": "s", "method": "PUT"}, MESSAGE)
        method, path, headers, body = hook.got[0]
        self.assertEqual((method, path, headers["Authorization"]), ("PUT", "/x", "Bearer a:b"))
        self.assertEqual(headers["X-Molnheim-Signature"], "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest())
        body = json.loads(body)
        self.assertEqual((body["event"], body["level"], body["resolved"], body["text"].split("\n")[0]), ("vm.fault", "critical", False, MESSAGE["subject"]))

    def test_a_webhook_of_the_administrators_own_json(self):
        hook = Receiver(self)
        notify.send("webhook", {"url": hook.url, "format": "own", "body": '{"a": "$subject by $user", "b": $resolved, "c": "$$5"}'}, MESSAGE)
        self.assertEqual(json.loads(hook.got[0][3]), {"a": MESSAGE["subject"] + " by ", "b": False, "c": "$5"})
        notify.send("webhook", {"url": hook.url, "format": "slack"}, MESSAGE)
        self.assertEqual(json.loads(hook.got[1][3])["attachments"][0]["ts"], 1798077845)

    def test_a_redirect_is_no_delivery(self):
        hook = Receiver(self, 302, b"", [("Location", "/elsewhere")])
        with self.assertRaisesRegex(OSError, "302"):
            notify.send("webhook", {"url": hook.url}, MESSAGE)

    def test_syslog_over_udp_and_tcp(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
            server.bind(("127.0.0.1", 0))
            server.settimeout(5)
            config = {"host": "127.0.0.1", "port": server.getsockname()[1], "transport": "udp", "facility": "local3", "app": "molnheim"}
            notify.send("syslog", config, MESSAGE)
            line = server.recv(9000).decode()
            self.assertRegex(line, r"^<154>1 2026-12-24T03:04:05\.678\+01:00 \S+ molnheim - vm\.fault \[molnheim@32473 ")
            self.assertIn(r'vm="web\"1"', line)
            self.assertIn('resolved="false"]', line)
            self.assertTrue(line.endswith("\ufeffVM crashed: web\"1: web1 on srv1: it crashed]"))
            notify.send("syslog", {**config, "format": "rfc3164"}, {**MESSAGE, "resolved": True})
            self.assertRegex(server.recv(9000).decode(), r"^<157>Dec 24 03:04:05 \S+ molnheim: VM crashed")
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(5)
            got = []

            def read():
                connection, _address = server.accept()
                with connection:
                    while data := connection.recv(9000):
                        got.append(data)
            reader = threading.Thread(target=read)
            reader.start()
            notify.send("syslog", {**config, "port": server.getsockname()[1], "transport": "tcp"}, MESSAGE)
            reader.join(5)
        size, _space, line = b"".join(got).partition(b" ")
        self.assertEqual(int(size), len(line))

    def test_mail(self):
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            notify.send("email", {"to": "a@example.com, b@example.com", "prefix": "[kvm]"}, MESSAGE)
        self.assertEqual((mail.outbox[0].subject, mail.outbox[0].to), ("[kvm] " + MESSAGE["subject"], ["a@example.com", "b@example.com"]))
        self.assertIn(MESSAGE["url"], mail.outbox[0].body)


class SnmpTests(SimpleTestCase):
    """The bytes; that Net-SNMP's snmptrapd takes them with each protocol was tried by hand."""

    def test_the_encoding(self):
        self.assertEqual(snmp.oid("1.3.6.1.4.1.8072.9999.9999.77").hex(), "060c2b06010401bf08ce0fce0f4d")
        self.assertEqual([snmp.integer(n).hex() for n in (0, 127, 128, 65507)], ["020100", "02017f", "02020080", "020300ffe3"])
        self.assertEqual(snmp.integer(0xFFFFFFFF, snmp.TIMETICKS).hex(), "430500ffffffff")
        self.assertEqual(snmp.octets("a" * 200)[:3].hex(), "0481c8")

    def test_the_keys_are_those_of_rfc_3414(self):
        engine = bytes.fromhex("000000000000000000000002")
        self.assertEqual(snmp.localized_key("sha1", "maplesyrup", engine).hex(), "6695febc9288e36282235fc7151f128497b38f3f")

    @override_settings(SECRET_KEY="x")
    def test_a_v3_trap_hides_what_it_says_and_is_signed(self):
        config = {"host": "h", "port": 162, "oid": "1.3.6.1.4.1.8072.9999.9999.77", "version": "3", "user": "ops", "auth": "SHA-256", "auth_key": "authpass12",
                  "private": "AES", "private_key": "privpass12", "since": 0}
        trap = notify.trap(config, MESSAGE)
        self.assertIn(notify.engine(), trap)
        self.assertNotIn(b"srv1", trap)
        self.assertIn(b"srv1", notify.trap({**config, "private": ""}, MESSAGE))
        self.assertIn(b"public", notify.trap({**config, "version": "2c", "community": "public"}, MESSAGE))

    def test_the_mib_has_every_event(self):
        mib = snmp.mib("1.3.6.1.4.1.99999.5")
        self.assertEqual(mib.count("NOTIFICATION-TYPE\n"), len(EVENTS))
        self.assertIn("::= { iso 3 6 1 4 1 99999 5 }", mib)


class PageTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("nt_admin", "n@example.com", "pw"))

    def add(self, kind, **config):
        data = {"name": f"My {kind}", "enabled": "on", "repeat": "15", "events": ["vm.fault", "vm.created"], **{f"to-{key}": value for key, value in config.items()}}
        return self.client.post(reverse("notify:target_new") + f"?kind={kind}", data)

    def test_a_target_of_each_kind_is_made(self):
        for kind, config in (("rocketchat", {"way": "api", "server": "https://chat.example.com/", "user_id": "u", "token": "hush-token", "channels": "#ops"}),
                             ("webhook", {"url": "https://hooks.example.com/hush", "format": "json", "method": "POST", "headers": "X-Key: hush-key", "verify": "on"}),
                             ("email", {"to": "ops@example.com"}), ("syslog", {"host": "log.example.com", "port": "6514", "transport": "tls", "format": "rfc5424",
                                                                              "facility": "local0", "app": "molnheim"}),
                             ("snmp", {"host": "192.0.2.5", "port": "162", "version": "3", "user": "ops", "auth": "SHA-256", "auth_key": "hush-auth", "private": "AES",
                                       "private_key": "hush-priv", "oid": "1.3.6.1.4.1.8072.9999.9999.77"})):
            with self.subTest(kind=kind):
                self.assertEqual(self.client.get(reverse("notify:target_new") + f"?kind={kind}").context["form"]["events"].value(), USUAL)
                self.assertRedirects(self.add(kind, **config), reverse("notify:targets"))
                target = NotifyTarget.objects.get(kind=kind)
                self.assertEqual(target.events, ["vm.fault", "vm.created"])
                page = self.client.get(reverse("notify:target", args=[target.pk]))
                self.assertNotContains(page, "hush")
                # saved as shown: the secrets stay
                before = dict(target.config)
                kept = {key: value for key, value in config.items() if not str(value).startswith(("hush", "X-Key", "https://hooks"))}
                self.client.post(reverse("notify:target", args=[target.pk]), {"name": target.name, "repeat": "0", "events": ["vm.fault"], **{f"to-{k}": v for k, v in kept.items()}})
                target.refresh_from_db()
                self.assertEqual((target.config, target.repeat, target.enabled), (before, 0, False))
        self.assertNotContains(self.client.get(reverse("notify:targets")), "hush")
        self.assertFalse(Logs.objects.filter(message__contains="hush").exists())

    def test_a_saved_secret_is_not_sent_to_another_server(self):
        rocket = {"way": "api", "server": "https://chat.example.com", "user_id": "u", "token": "hush", "channels": "#ops"}
        hook = {"url": "https://hooks.example.com/a", "format": "json", "method": "POST", "headers": "Authorization: Bearer hush", "secret": "sign"}
        trap = {"host": "nms", "port": 162, "version": "2c", "community": "hush", "oid": "1.3.6.1.4.1.8072.9999.9999.77"}
        for kind, saved, same, other, secrets in (
                ("rocketchat", rocket, {"channels": "#new"}, {"server": "https://evil.example.com"}, {"token": "mine"}),
                ("rocketchat", rocket, {"channels": "#new"}, {"server": "http://chat.example.com"}, {"token": "mine"}),
                ("webhook", hook, {"url": "https://hooks.example.com/b"}, {"url": "https://evil.example.com/a"}, {"headers": "X-Key: mine", "secret": "mine"}),
                ("snmp", trap, {"port": 1162}, {"host": "evil"}, {"community": "mine"})):
            def form(changes):
                data = {**saved, **dict.fromkeys(secrets, ""), **changes}
                made = FORMS[kind]({f"to-{name}": value for name, value in data.items()}, saved=saved)
                return made.is_valid(), made

            with self.subTest(kind=kind, other=other):
                good, made = form(same)
                self.assertTrue(good, made.errors)
                self.assertEqual({name: made.config()[name] for name in secrets}, {name: saved[name] for name in secrets})
                good, made = form(other)
                self.assertFalse(good)
                self.assertEqual(set(made.errors), set(secrets))
                self.assertNotIn("hush", str(made.cleaned_data) + made.as_p())
                good, made = form({**other, **secrets})
                self.assertTrue(good, made.errors)
                self.assertEqual({name: made.config()[name] for name in secrets}, secrets)

    def test_what_cannot_be_sent_to_is_refused(self):
        rocket = {"way": "api", "server": "https://c.example.com", "user_id": "u", "token": "t", "channels": "#ops"}
        trap = {"host": "h", "port": "162", "version": "2c", "community": "c", "oid": "1.3.6.1.4.1.1"}
        for kind, config in (("rocketchat", {**rocket, "server": "ftp://x"}), ("rocketchat", {**rocket, "token": ""}), ("rocketchat", {**rocket, "channels": ""}),
                             ("rocketchat", {**rocket, "channels": "#a b"}), ("rocketchat", {"way": "webhook"}),
                             ("webhook", {"url": "https://u:p@h/", "format": "json", "method": "POST"}),
                             ("webhook", {"url": "https://h/", "format": "own", "method": "POST", "body": "{$subject}"}),
                             ("webhook", {"url": "https://h/", "format": "json", "method": "POST", "headers": "no colon"}), ("email", {"to": "a@example.com, nobody"}),
                             ("syslog", {"host": "a b", "port": "514", "transport": "udp", "format": "rfc5424", "facility": "local0", "app": "m"}),
                             ("snmp", {**trap, "community": ""}), ("snmp", {**trap, "oid": "1.3.x"}),
                             ("snmp", {**trap, "version": "3", "user": "u", "auth": "SHA", "auth_key": "short", "private": ""})):
            with self.subTest(kind=kind, config=config):
                self.assertEqual(self.add(kind, **config).status_code, 200)
        self.assertFalse(NotifyTarget.objects.exists())
        self.assertEqual(self.client.get(reverse("notify:target_new") + "?kind=pigeon").status_code, 404)

    def test_a_test_says_what_came_of_it(self):
        target = NotifyTarget.objects.create(name="hook", kind="webhook", config={"url": "https://h/"}, events=[])
        for error, said in ((None, "hook took the test."), (OSError("HTTP 404: gone"), "hook did not take the test: HTTP 404: gone")):
            with patch("operations.notify.post", side_effect=error):
                self.assertContains(self.client.post(reverse("notify:test", args=[target.pk]), follow=True), said)

    def test_off_deleted_and_the_mib(self):
        target = NotifyTarget.objects.create(name="hook", kind="webhook", config={"url": "https://h/"}, events=[])
        self.client.post(reverse("notify:change", args=[target.pk]), {"action": "off"})
        target.refresh_from_db()
        self.assertFalse(target.enabled)
        self.client.post(reverse("notify:change", args=[target.pk]), {"action": "delete"})
        self.assertFalse(NotifyTarget.objects.exists())
        self.assertContains(self.client.get(reverse("notify:mib")), "molnheimVmFault NOTIFICATION-TYPE")
        self.assertRedirects(self.client.get(reverse("appsettings"), {"section": "alerts"}), reverse("notify:targets"))

    def test_only_those_who_manage_the_settings(self):
        target = NotifyTarget.objects.create(name="hook", kind="webhook", config={"url": "https://h/"}, events=[])
        self.client.force_login(get_user_model().objects.create_user("nt_user"))
        for name, args in (("targets", []), ("target_new", []), ("target", [target.pk]), ("mib", [])):
            self.assertEqual(self.client.get(reverse(f"notify:{name}", args=args)).status_code, 403)
        for name in ("test", "change"):
            self.assertEqual(self.client.post(reverse(f"notify:{name}", args=[target.pk])).status_code, 403)


class NewEventsTests(TestCase):
    def test_what_came_since_the_events_were_chosen(self):
        self.client.force_login(get_user_model().objects.create_superuser("teller"))
        before = [slug for slug in EVENTS if slug != "cluster.unready"]
        for name in ("ops", "log"):
            NotifyTarget.objects.create(name=name, kind="webhook", config={"url": "https://example.com/", "format": "own"}, events=["vm.fault"], known=before)
        page = self.client.get(reverse("notify:targets"))
        self.assertContains(page, "Cluster no longer ready to lose a host", count=2)
        for name, action, events in (("ops", "take", ["vm.fault", "cluster.unready"]), ("log", "leave", ["vm.fault"])):
            target = NotifyTarget.objects.get(name=name)
            self.client.post(reverse("notify:change", args=[target.pk]), {"action": action})
            target.refresh_from_db()
            self.assertEqual((target.events, target.new_events), (events, []))
        self.assertNotContains(self.client.get(reverse("notify:targets")), "Tell it of these too")
        self.assertEqual(NotifyTarget(events=[]).new_events, [])
