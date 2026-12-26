"""Exercise the setup wizard, the first login and the main pages of a real container, in an isolated Compose project.
How the pages look and work is tested in molnheim/tests/test_browser.py; here it is that the image has all they need."""
import os
import re
import secrets
import sys

from playwright.sync_api import expect, sync_playwright

PAGES = ("/", "/computes/?inventory=1", "/instances/", "/instances/?tab=templates", "/instances/?tab=flavors", "/backups/", "/jobs/", "/tuning/", "/notifications/",
         "/appsettings/", "/appsettings/?section=login", "/admin/users/", "/admin/groups/", "/admin/logs/", "/admin/health/", "/accounts/profile/", "/api-docs/")
site, password = sys.argv[1], secrets.token_urlsafe(24)

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(channel=os.environ.get("PLAYWRIGHT_CHANNEL"))
    page = browser.new_page()
    broken = []
    page.on("pageerror", lambda error: broken.append(f"{page.url}: {error}"))
    page.on("response", lambda answer: broken.append(f"{answer.url}: {answer.status}") if answer.status >= 400 and answer.url.startswith(site) else None)

    page.goto(site)
    page.fill("#id_token", sys.stdin.read().strip())
    page.click("#setup-next")
    page.fill("#id_username", "smokeadmin")
    page.fill("#id_password1", password)
    page.fill("#id_password2", password)
    page.click("#setup-next")
    page.click("#setup-next")
    page.click("#setup-next")
    page.click('#setup-form [type="submit"]')
    expect(page.locator("#btn-signin")).to_be_visible()
    page.fill("#id_username", "smokeadmin")
    page.fill("#id_password", password)
    page.click("#btn-signin")
    expect(page.locator("#btn-signin")).to_have_count(0)
    expect(page.locator("body.with-sidebar")).to_be_visible()

    for path in PAGES:
        page.goto(site + path)
        expect(page.locator("#navbar a[href='/accounts/profile/']")).to_have_count(1)
        expect(page.locator("h1").first).to_be_attached()
    assert page.request.get(site + "/diagnostics.zip").ok

    # what is saved is kept: the schedule of the panel's own backup, a theme
    page.goto(site + "/backups/panel/")
    expect(page.get_by_role("button", name="Back up now")).to_be_visible()
    page.fill("#id_daily", "07:23")
    page.uncheck("#id_enabled")
    page.locator("form:has(#id_daily)").get_by_role("button", name="Save", exact=True).click()
    page.goto(site + "/backups/panel/")
    expect(page.locator("#id_daily")).to_have_value("07:23")
    expect(page.locator("#id_enabled")).not_to_be_checked()
    page.goto(site + "/appsettings/")
    page.select_option("#theme", "catppuccin-latte")
    page.locator("form:has(#theme) button[type=submit]").click()
    expect(page.locator("#molnheim_css")).to_have_attribute("href", re.compile(r"^/static/css/themes/catppuccin-latte\.min\.css(\?v=\w+)?$"))

    page.set_viewport_size({"width": 375, "height": 800})
    page.goto(site)
    page.click(".navbar-toggler")
    expect(page.locator("#navbar")).to_be_visible()
    browser.close()
    assert not broken, broken
