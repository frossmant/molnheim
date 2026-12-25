"""The SMTP relay, against a small mail server: without encryption, with STARTTLS, and with TLS from the start."""
import base64
import socket
import ssl
import subprocess
import tempfile
import threading
from pathlib import Path

from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.db import connection
from django.test import TestCase, override_settings
from django.urls import reverse

from appsettings import mail
from appsettings.models import MailRelay
from logs.models import Logs

NOBODY = {"EMAIL_HOST": "smtp.gmail.com", "EMAIL_HOST_USER": ""}


class Server(threading.Thread):
    """Takes one mail after another; got: (whether the connection was encrypted at the mail, the login, the sender, the text)."""

    def __init__(self, folder, way, login=None):
        super().__init__(daemon=True)
        self.way, self.login, self.got = way, login, []
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(folder / "cert.pem", folder / "key.pem")
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                client, _address = self.socket.accept()
            except OSError:
                return
            try:
                self.talk(client)
            except (OSError, ValueError):
                pass
            finally:
                client.close()

    def talk(self, client):
        client.settimeout(5)
        secure = self.way == "tls"
        if secure:
            client = self.context.wrap_socket(client, server_side=True)
        lines, login, sender = client.makefile("rb"), None, ""

        def say(*texts):
            client.sendall("".join(text + "\r\n" for text in texts).encode())
        say("220 test")
        while line := lines.readline():
            word, _sep, rest = line.decode().strip().partition(" ")
            word = word.upper()
            if word == "EHLO":
                offers = (["STARTTLS"] if self.way == "starttls" and not secure else []) + (["AUTH PLAIN"] if self.login else [])
                say(*(f"250-{offer}" for offer in ["test", *offers]), "250 HELP")
            elif word == "STARTTLS":
                say("220 go")
                client = self.context.wrap_socket(client, server_side=True)
                lines, secure = client.makefile("rb"), True
            elif word == "AUTH":
                login = tuple(base64.b64decode(rest.split()[1]).decode().split("\0")[1:])
                say("235 ok" if login == self.login else "535 5.7.8 wrong")
            elif word == "MAIL":
                sender = rest
                say("530 login first" if self.login and login != self.login else "250 ok")
            elif word == "DATA":
                say("354 go")
                text = []
                while (part := lines.readline()) != b".\r\n":
                    text.append(part)
                self.got.append((secure, login, sender, b"".join(text).decode()))
                say("250 ok")
            elif word == "QUIT":
                return say("221 bye")
            else:
                say("250 ok")


@override_settings(EMAIL_TIMEOUT=3, **NOBODY)
class RelayTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.folder = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", cls.folder / "key.pem", "-out",
                        cls.folder / "cert.pem", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"], check=True, capture_output=True)

    def setUp(self):
        self.client.force_login(User.objects.create_superuser("boss", "boss@example.com"))

    def server(self, *args):
        server = Server(self.folder, *args)
        self.addCleanup(server.socket.close)
        return server

    def relay(self, server, **more):
        return mail.Relay(**{"host": "127.0.0.1", "port": server.port, "security": server.way, "verify": False, "user": "", "password": "", "sender": "panel@example.com", **more})

    def send(self, relay):
        EmailMessage("Hello", "Text", None, ["a@example.com"], connection=mail.Backend(relay=relay)).send()

    def test_each_way(self):
        for way in ("none", "starttls", "tls"):
            for login in (None, ("me", "s3 cret")):
                with self.subTest(way=way, login=login):
                    server = self.server(way, login)
                    self.send(self.relay(server, **({"user": login[0], "password": login[1]} if login else {})))
                    (secure, used, sender, text), = server.got
                    self.assertEqual((secure, used), (way != "none", login))
                    self.assertIn("<panel@example.com>", sender)
                    self.assertIn("From: panel@example.com", text)

    def told(self, relay):
        try:
            self.send(relay)
        except Exception as error:
            return mail.reason(error, relay)
        return ""

    def test_a_certificate_is_verified(self):
        for way in ("starttls", "tls"):
            server = self.server(way)
            self.assertIn("not trusted", self.told(self.relay(server, verify=True)))
            self.assertEqual(server.got, [])
        backend = mail.Backend(relay=self.relay(server, verify=True))
        backend.ssl_context.load_verify_locations(self.folder / "cert.pem")  # as a CA in config/ca is
        EmailMessage("Hello", "Text", None, ["a@example.com"], connection=backend).send()
        self.assertEqual(len(server.got), 1)

    def test_what_is_wrong_is_said_and_nothing_goes_unencrypted(self):
        plain, tls, starttls, asks = self.server("none"), self.server("tls"), self.server("starttls"), self.server("none", ("me", "x"))
        self.assertIn("offers no STARTTLS", self.told(self.relay(plain, security="starttls")))
        self.assertIn("does not speak TLS from the start", self.told(self.relay(starttls, security="tls")))
        self.assertIn("TLS from the start", self.told(self.relay(tls, security="none")))
        self.assertIn("refused the user name or password", self.told(self.relay(asks, user="me", password="wrong")))
        self.assertIn("takes no user name", self.told(self.relay(plain, user="me", password="x")))
        plain.socket.close()
        plain.join(3)
        self.assertEqual(plain.got + tls.got + starttls.got + asks.got, [])

    def form(self, server, **more):
        return {"host": "127.0.0.1", "port": server.port, "security": server.way, "user": "", "password": "", "sender": "panel@example.com", **more}

    def test_the_settings_go_before_the_configuration(self):
        url, page = reverse("mail_relay"), reverse("appsettings") + "?section=e-mail"
        self.assertContains(self.client.get(page), "the panel sends no mail")
        self.assertIsNone(mail.current())
        ours, theirs = self.server("none", ("me", "s3cret")), self.server("starttls")
        with override_settings(EMAIL_HOST="127.0.0.1", EMAIL_PORT=theirs.port, EMAIL_USE_TLS=True, EMAIL_VERIFY_CERTIFICATE=False, DEFAULT_FROM_EMAIL="env@example.com"):
            self.assertContains(self.client.get(page), "(.env)")
            EmailMessage("Hi", "x", None, ["a@example.com"], connection=mail.Backend()).send()
            self.assertIn("env@example.com", theirs.got[0][2])
            self.assertRedirects(self.client.post(url, self.form(ours, user="me", password="s3cret")), page)
            with connection.cursor() as cursor:
                cursor.execute("select password from appsettings_mailrelay")
                self.assertNotIn("s3cret", cursor.fetchone()[0])
            shown = self.client.get(page)
            self.assertContains(shown, "in place of 127.0.0.1")
            self.assertNotContains(shown, "s3cret")
            EmailMessage("Hi", "x", None, ["a@example.com"], connection=mail.Backend()).send()
            self.assertIn("panel@example.com", ours.got[0][2])
            self.client.post(url, self.form(ours, user="me", sender="new@example.com"))  # the password stays
            self.assertEqual((MailRelay.objects.get().password, MailRelay.objects.get().sender), ("s3cret", "new@example.com"))
            self.assertContains(self.client.post(url, self.form(ours, user="me", host="192.0.2.1")), "Write the password again")
            self.client.post(url, {"forget": "1"})
            self.assertEqual(mail.current().sender, "env@example.com")
        self.assertFalse(Logs.objects.filter(message__contains="s3cret").exists())

    def test_the_test_saves_nothing(self):
        server, url = self.server("starttls"), reverse("mail_relay_test")
        answer = self.client.post(url, {**self.form(server), "to": "boss@example.com"}).json()
        self.assertTrue(answer["ok"], answer)
        self.assertEqual((len(server.got), MailRelay.objects.count()), (1, 0))
        self.assertFalse(self.client.post(url, {**self.form(server, verify="on"), "to": "boss@example.com"}).json()["ok"])
        self.assertIn("address", self.client.post(url, {**self.form(server), "to": "x"}).json()["text"])
        self.assertIn("Port", self.client.post(url, {**self.form(server, port="0"), "to": "a@example.com"}).json()["text"])
        self.client.force_login(User.objects.create_user("plain"))
        for name in ("mail_relay", "mail_relay_test"):
            self.assertNotEqual(self.client.post(reverse(name), self.form(server)).status_code, 200)
        self.assertEqual((len(server.got), MailRelay.objects.count()), (1, 0))

    def test_without_a_relay_sending_says_so(self):
        with self.assertRaisesRegex(OSError, "No mail server"):
            EmailMessage("Hi", "x", None, ["a@example.com"], connection=mail.Backend()).send()
