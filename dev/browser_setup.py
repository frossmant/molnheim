"""Exercise the setup wizard and first login against an isolated Compose project."""
import os
import secrets
import sys

from playwright.sync_api import expect, sync_playwright

password = secrets.token_urlsafe(24)
with sync_playwright() as playwright:
    browser = playwright.chromium.launch(channel=os.environ.get("PLAYWRIGHT_CHANNEL"))
    page = browser.new_page()
    page.goto(sys.argv[1])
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
    expect(page.locator(".fleet-grid")).to_be_visible()
    page.click("#nav-layout")
    page.reload()
    expect(page.locator("#nav-layout")).to_have_attribute("aria-pressed", "false")
    page.click('a[href="/admin/health/"]')
    expect(page.locator('a[href="?download=json"]')).to_be_visible()
    page.set_viewport_size({"width": 375, "height": 800})
    page.click(".navbar-toggler")
    expect(page.locator("#navbar")).to_be_visible()
    browser.close()
