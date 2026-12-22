"""Exercise the setup wizard and first login against an isolated Compose project."""
import secrets
import sys

from playwright.sync_api import expect, sync_playwright

password = secrets.token_urlsafe(24)
with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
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
    expect(page.locator("nav")).not_to_have_count(0)
    browser.close()
