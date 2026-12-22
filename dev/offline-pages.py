# Modified for Molnheim.
"""Check actual HTTPS responses from inside a disposable, disconnected panel."""
import http.cookiejar
import json
import os
import ssl
import urllib.parse
import urllib.request
from html.parser import HTMLParser


class Page(HTMLParser):
    token = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        for key in ("src", "href"):
            value = values.get(key) or ""
            target = urllib.parse.urlsplit(value)
            if target.netloc or target.scheme in ("http", "https"):
                raise RuntimeError(f"External URL in {tag}: {value}")
        if values.get("name") == "csrfmiddlewaretoken":
            self.token = values["value"]


base = "https://127.0.0.1"
context = ssl.create_default_context(cafile="config/tls/molnheim.crt")
client = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context),
                                    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
health = client.open(base + "/healthz", timeout=10)
assert json.load(health)["worker"]
assert health.headers.get("Strict-Transport-Security"), "Django did not receive HTTPS"
login = base + "/accounts/login/"
page = Page()
page.feed(client.open(login, timeout=10).read().decode())
form = urllib.parse.urlencode({"username": "admin", "password": os.environ["MOLNHEIM_ADMIN_PASSWORD"],
                               "csrfmiddlewaretoken": page.token})
client.open(urllib.request.Request(login, form.encode(), {"Referer": login}), timeout=20)
for path in ("/", "/admin/health/", "/jobs/", "/computes/"):
    response = client.open(base + path, timeout=20)
    assert response.url == base + path, response.url
    Page().feed(response.read().decode())
    print("OK", path)
