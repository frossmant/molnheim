"""A small HTTPS server that answers as Uyuni's JSON API does (RouteFactory.java, SystemHandler.java)."""
import datetime
import json
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def erratum(name, kind="Security Advisory", date="2026-12-01", reboot=False):
    return {"id": sum(name.encode()), "advisory_name": name, "advisory_type": kind, "advisory_synopsis": f"update for {name}", "update_date": date,
            "date": date, "advisory_status": "stable", "reboot_suggested": reboot, "restart_suggested": False}


class FakeManager:
    def __init__(self):
        self.systems = {}  # id: {name, uuid, errata, packages, last_checkin}
        self.reboot, self.refused, self.asked, self.moved = [], set(), [], False
        self.cves = {}
        self.read_only, self.picked_up, self.actions = False, False, {}  # action: {system, errata or None for a restart, state, message}
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
                .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
        self.ca = cert.public_bytes(serialization.Encoding.PEM).decode()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, result=None, status=200, headers=(), error=None):
                body = json.dumps({"success": error is None, **({"message": error} if error else {"result": result})}).encode()
                self.send_response(status)
                for header in (*headers, ("Content-Type", "application/json"), ("Content-Length", str(len(body)))):
                    self.send_header(*header)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.asked.append((self.path, body))
                if fake.moved:
                    return self.answer(status=302, headers=[("Location", "https://127.0.0.1:1/")])
                if self.path.endswith("/auth/login") and body != {"login": "api", "password": "secret"}:
                    return self.answer(error="Either the password or username is incorrect.")
                method = self.path.removeprefix("/rhn/manager/api/")
                if not method.startswith("auth/"):
                    return fake.change(self, method, body)
                # as the server does: the old session's cookie ends, the new one's comes
                self.answer({}, headers=[("Set-Cookie", "pxt-session-cookie=; Max-Age=0; Path=/; Secure; HttpOnly"),
                                         ("Set-Cookie", "pxt-session-cookie=42xabc; Max-Age=3600; Path=/; Secure; HttpOnly")])

            def do_GET(self):
                parts = urlsplit(self.path)
                method, args = parts.path.removeprefix("/rhn/manager/api/"), {key: value[0] for key, value in parse_qs(parts.query).items()}
                fake.asked.append((method, args))
                if "pxt-session-cookie=42xabc" not in self.headers.get("Cookie", ""):
                    return self.answer(status=401, error="no session")
                if method == "system/listSystems":
                    return self.answer([{"id": pk, "name": one["name"], "last_checkin": one.get("last_checkin", "2026-12-24T01:00:00Z")}
                                        for pk, one in fake.systems.items()])
                if method == "system/listSuggestedReboot":
                    return self.answer([{"id": pk, "name": "x"} for pk in fake.reboot])
                if method in ("schedule/listCompletedSystems", "schedule/listFailedSystems"):
                    action = fake.actions[int(args["actionId"])]
                    wanted = {"schedule/listCompletedSystems": "done", "schedule/listFailedSystems": "failed"}[method]
                    return self.answer([{"server_id": action["system"], "server_name": "x", "message": action["message"]}] if action["state"] == wanted else [])
                if method == "errata/listCves":
                    return self.answer(fake.cves.get(args["advisoryName"], []))
                pk = int(args["sid"])
                if pk in fake.refused:
                    return self.answer(error="No such system")
                key = {"system/getUuid": "uuid", "system/getRelevantErrata": "errata", "system/listLatestUpgradablePackages": "packages"}[method]
                self.answer(fake.systems[pk].get(key, "" if key == "uuid" else []))

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with tempfile.NamedTemporaryFile("wb") as pem:
            pem.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()) + self.ca.encode())
            pem.flush()
            context.load_cert_chain(pem.name)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.url = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def change(self, handler, method, body):
        """The calls that change something, with the parameters their Java methods have and no others: another set is a 400."""
        wants = {"system/scheduleApplyErrata": {"sid", "errataIds", "earliestOccurrence"}, "system/scheduleReboot": {"sid", "earliestOccurrence"},
                 "schedule/cancelActions": {"actionIds"}}
        if set(body) != wants.get(method):
            return handler.answer(status=400)
        if self.read_only:
            return handler.answer(status=403)
        if method == "schedule/cancelActions":
            if self.picked_up:
                return handler.answer(error="Cannot cancel actions in PICKED UP state")
            for action in body["actionIds"]:
                self.actions[action]["state"] = "cancelled"
            return handler.answer(1)
        datetime.datetime.fromisoformat(body["earliestOccurrence"])
        action = 100 + len(self.actions)
        self.actions[action] = {"system": body["sid"], "errata": body.get("errataIds"), "state": "open", "message": ""}
        handler.answer([action] if "errataIds" in body else action)

    def finish(self, state="done", message=""):
        """Every open action ends, and what was installed is missing no more."""
        for action in self.actions.values():
            if action["state"] == "open":
                action.update(state=state, message=message)
                if state == "done" and action["errata"]:
                    one = self.systems[action["system"]]
                    one["errata"] = [row for row in one["errata"] if row["id"] not in action["errata"]]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
