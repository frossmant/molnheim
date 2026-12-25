"""The kinds of notification targets and how each is sent to. A sender gets the target's settings and the message, a
dict of text (alerts.message), and raises when the other side did not take it; none reads the database, as they run on
threads of their own."""
import hashlib
import hmac
import json
import re
import socket
import ssl
import string
import urllib.error
import urllib.request
from datetime import datetime

from django.conf import settings
from django.core.mail import EmailMessage
from django.utils.translation import gettext as _

from . import snmp, webpush
from .events import EVENTS

TIMEOUT = 10
COLORS = {"critical": "#d92d20", "warning": "#f79009", "info": "#2e90fa", "resolved": "#12b76a"}
SYMBOLS = {"critical": "🔴", "warning": "🟠", "info": "🔵", "resolved": "🟢"}
FACILITIES = ["kern", "user", "mail", "daemon", "auth", "syslog", "lpr", "news", "uucp", "cron", "authpriv", "ftp", "ntp", "audit", "alert", "clock",
              *(f"local{n}" for n in range(8))]
SEVERITIES = {"critical": 2, "warning": 4, "info": 6, "resolved": 5}


def _tone(message):
    return "resolved" if message["resolved"] else message["level"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib would follow with a GET without the body: a redirect is an error


def post(url, body, headers=None, verify=True, method="POST"):
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    request = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Molnheim", **(headers or {})}, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context)).open(request, timeout=TIMEOUT) as answer:
            return answer.read(65536)
    except urllib.error.HTTPError as error:  # what the other side says of it helps more than its number
        said = " ".join(error.read(2000).decode("utf-8", "replace").split())[:200]
        raise OSError(f"HTTP {error.code}: {said or error.reason}") from None
    except urllib.error.URLError as error:
        raise OSError(str(error.reason)) from None


def _facts(message):
    """[(label, value)] of what the message is of, for the targets that lay it out."""
    return [(label, message[key]) for key, label in (("vm", _("Virtual machine")), ("host", _("Host")), ("user", _("User"))) if message[key]]


def _attachments(message):
    """The card of Rocket.Chat, Slack and Mattermost."""
    card = {"color": COLORS[_tone(message)], "title": message["subject"], "text": message["text"], "ts": message["time"],
            "fields": [{"title": label, "value": value, "short": True} for label, value in message["facts"]]}
    if message["url"]:
        card["title_link"] = message["url"]
    return [card]


def rocketchat(config, message):
    """Rocket.Chat: as its bot user through chat.postMessage, to each channel, or through an incoming webhook, which has
    its channel and takes the same message."""
    body = {"text": f"{SYMBOLS[_tone(message)]} {message['subject']}", "attachments": _attachments(message)}
    if config.get("alias"):
        body["alias"] = config["alias"]
    if config.get("emoji"):
        body["emoji"] = config["emoji"]
    # those told of a problem at once: @all, @here, a user
    if config.get("mention") and _tone(message) == "critical":
        body["text"] = f"{config['mention']} {body['text']}"
    channels = _split(config.get("channels"))
    verify = config.get("verify", True)
    if config["way"] == "webhook":
        for channel in channels or [None]:
            _took(post(config["url"], json.dumps({**body, **({"channel": channel} if channel else {})}).encode(), verify=verify))
        return
    headers = {"X-Auth-Token": config["token"], "X-User-Id": config["user_id"]}
    for channel in channels:
        _took(post(config["server"].rstrip("/") + "/api/v1/chat.postMessage", json.dumps({**body, "channel": channel}).encode(), headers, verify))


def _took(answer):
    try:
        answer = json.loads(answer)
    except ValueError:
        return
    if isinstance(answer, dict) and answer.get("success") is False:
        raise OSError(str(answer.get("error") or "refused")[:200])


def _split(text):
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def webhook(config, message):
    fields = {key: value for key, value in message.items() if key not in ("facts", "devices")}
    kind = config.get("format", "json")
    if kind == "slack":
        attachment, = _attachments(message)
        body = {"text": f"{SYMBOLS[_tone(message)]} {message['subject']}", "attachments": [
            {**attachment, "ts": int(datetime.fromisoformat(message["time"]).timestamp()), "fallback": message["subject"]}]}
        body = json.dumps(body).encode()
    elif kind == "own":
        # within the quotes of the administrator's JSON: a value cannot end them
        body = string.Template(config["body"]).safe_substitute(
            {key: json.dumps(value, ensure_ascii=False)[1:-1] if isinstance(value, str) else json.dumps(value) for key, value in fields.items()}).encode()
    else:
        # subject, text and time as the alert webhook always sent them, and the rest
        body = json.dumps({**fields, "text": f"{message['subject']}\n{message['text']}"}).encode()
    headers = dict(line.split(":", 1) for line in config.get("headers", "").splitlines() if ":" in line)
    headers = {name.strip(): value.strip() for name, value in headers.items()}
    if config.get("secret"):
        headers["X-Molnheim-Signature"] = "sha256=" + hmac.new(config["secret"].encode(), body, hashlib.sha256).hexdigest()
    post(config["url"], body, headers, config.get("verify", True), config.get("method", "POST"))


def syslog_line(config, message, hostname, now=None):
    """The message as RFC 5424 has it, or as the older BSD syslog (RFC 3164)."""
    priority = FACILITIES.index(config.get("facility", "local0")) * 8 + SEVERITIES[_tone(message)]
    app = config.get("app") or "molnheim"
    text = " ".join(f"{message['subject']}: {message['text']}".split())
    at = now or datetime.fromisoformat(message["time"])
    if config.get("format") == "rfc3164":
        return f"<{priority}>{at:%b} {at.day:2d} {at:%H:%M:%S} {hostname.partition('.')[0]} {app}: {text}".encode()

    def value(text):
        return re.sub(r'(["\\\]])', r"\\\1", " ".join(text.split()))

    data = " ".join(f'{key}="{value(message[key])}"' for key in ("event", "level", "host", "vm", "uuid", "user", "url") if message[key])
    data += f' resolved="{str(message["resolved"]).lower()}"'
    return f"<{priority}>1 {at.isoformat(timespec='milliseconds')} {hostname} {app} - {message['event']} [molnheim@32473 {data}] ".encode() + b"\xef\xbb\xbf" + text.encode()


def syslog(config, message):
    line = syslog_line(config, message, socket.gethostname() or "-")
    host, port, way = config["host"], int(config["port"]), config.get("transport", "udp")
    if way == "udp":
        return _datagram(host, port, line[:8000])
    with socket.create_connection((host, port), timeout=TIMEOUT) as connection:
        if way == "tls":
            context = ssl.create_default_context()
            if not config.get("verify", True):
                context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            connection = context.wrap_socket(connection, server_hostname=host)
        # RFC 6587: the length before each message; the older format ends with a line feed
        connection.sendall(line + b"\n" if config.get("format") == "rfc3164" else b"%d %s" % (len(line), line))
        if way == "tls":
            connection.close()


def _datagram(host, port, data):
    family, kind, protocol, _name, address = socket.getaddrinfo(host, port, type=socket.SOCK_DGRAM)[0]
    with socket.socket(family, kind, protocol) as sender:
        sender.settimeout(TIMEOUT)
        sender.connect(address)
        sender.send(data)


def engine():
    return snmp.engine_id(settings.SECRET_KEY)


def trap(config, message):
    base = config["oid"]
    values = [(f"{base}.1.{n}.0", value) for n, value in enumerate((
        message["event"], message["level"], 1 if message["resolved"] else 2, message["subject"][:500], message["text"][:1000], message["host"],
        message["vm"], message["uuid"], message["user"], message["time"], message["url"]), 1)]
    name = f"{base}.0.{EVENTS[message['event']].number if message['event'] in EVENTS else 0}"
    if config["version"] == "2c":
        return snmp.v2c(name, values, config["community"])
    return snmp.v3(name, values, user=config["user"], engine=engine(), since=config["since"], auth=config.get("auth", ""), auth_key=config.get("auth_key", ""),
                   private=bool(config.get("private")), private_key=config.get("private_key", ""))


def snmp_trap(config, message):
    _datagram(config["host"], int(config["port"]), trap(config, message))


def email(config, message):
    lines = [message["text"], ""] + [f"{label}: {value}" for label, value in message["facts"]] + ([message["url"]] if message["url"] else [])
    prefix = config.get("prefix", "Molnheim:")
    EmailMessage(f"{prefix} {message['subject']}".strip(), "\n".join(lines).strip(), None, _split(config["to"])).send()


SENDERS = {"rocketchat": rocketchat, "webhook": webhook, "syslog": syslog, "snmp": snmp_trap, "email": email, "browser": webpush.send}


def send(kind, config, message):
    SENDERS[kind](config, message)
