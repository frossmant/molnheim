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
    expect(page.locator("body.with-sidebar")).to_be_visible()
    expect(page.locator("#navbar .dropdown-toggle:visible")).to_have_count(0)
    expect(page.locator('#navbar a[href="/accounts/profile/"]')).to_be_visible()
    expect(page.locator('#navbar a[href="/tuning/"]')).to_be_visible()
    page.click('#navbar a[href="/api-docs/"]')
    expect(page.locator('a[href="/redoc/"]')).to_be_visible()
    expect(page.locator('a[href="/swagger/"]')).to_be_visible()
    page.click('#navbar a[href="/backups/"]')
    page.click('a[href="/backups/panel/"]')
    expect(page.get_by_role("button", name="Back up now")).to_be_visible()
    page.fill("#id_daily", "07:23")
    page.uncheck("#id_enabled")
    page.get_by_role("button", name="Save", exact=True).click()
    page.reload()
    expect(page.locator("#id_daily")).to_have_value("07:23")
    page.goto(sys.argv[1])
    page.click("#nav-layout")
    page.reload()
    expect(page.locator("#nav-layout")).to_have_attribute("aria-pressed", "false")
    for width in (1605, 1200):
        page.set_viewport_size({"width": width, "height": 800})
        # Let the resize event and navbar fit pass run before measuring.
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))")
        links = page.locator("#navbar .nav-link")
        expect(page.locator("#navbar .nav-label").first).to_have_text("Jobs")
        boxes = links.evaluate_all("""items => items.map(item => {
            const box = item.getBoundingClientRect();
            return [box.top + box.height / 2, box.right, box.height];
        })""")
        assert len({round(box[0]) for box in boxes}) == 1, boxes
        assert all(right <= width and height <= 45 for _, right, height in boxes), boxes
        assert page.locator("#navbar .nav-label").first.bounding_box()["width"] > 10
    expect(page.locator("#fleet-summary")).to_be_visible()
    expect(page.locator("h1")).to_contain_text("Dashboard")
    page.get_by_role("button", name="Widgets").click()
    page.get_by_label("Overview", exact=True).uncheck()
    expect(page.locator("#fleet-summary")).to_be_hidden()
    page.get_by_label("Overview", exact=True).check()
    assert page.request.get(sys.argv[1] + "/diagnostics.zip").ok
    page.goto(sys.argv[1] + "/instances/")
    page.get_by_role("link", name="Templates & Flavors", exact=True).click()
    expect(page.locator("#flavors")).to_be_visible()
    page.click('a[href="?tab=templates"]')
    expect(page.locator("#templates")).to_be_visible()
    expect(page.locator("#navbar [aria-current=page]")).to_have_text("Templates & Flavors")
    page.goto(sys.argv[1] + "/instances/")
    expect(page.locator("#fleet-summary")).to_be_visible()
    fragment = page.request.get(sys.argv[1] + "/instances/states/?fleet=1")
    assert fragment.ok and "fleet-grid" in fragment.text()
    page.goto(sys.argv[1] + "/accounts/profile/")
    page.click('a[href="?page=appearance"]')
    page.select_option("#personal-theme", "catppuccin-latte")
    expect(page.locator("#molnheim_css")).to_have_attribute("href", sys.argv[1] + "/static/css/themes/catppuccin-latte.min.css")
    page.get_by_text("Cancel preview").click()
    page.goto(sys.argv[1] + "/appsettings/")
    for flavor in ("latte", "frappe", "macchiato", "mocha"):
        theme = "catppuccin-" + flavor
        page.select_option("#theme", theme)
        page.locator("form:has(#theme) button[type=submit]").click()
        expect(page.locator("#molnheim_css")).to_have_attribute("href", "/static/css/themes/" + theme + ".min.css")
        expect(page.locator("#theme")).to_have_value(theme)
        assert page.locator("#navbar .nav-link").evaluate_all(
            "links => new Set(links.map(link => link.getBoundingClientRect().top)).size === 1")
    page.goto(sys.argv[1] + "/accounts/profile/")
    page.click('a[href="?page=appearance"]')
    page.select_option("#personal-theme", "catppuccin-latte")
    page.locator("form:has(#personal-theme) button[type=submit]").click()
    expect(page.locator("#personal-theme")).to_have_value("catppuccin-latte")
    expect(page.locator("#molnheim_css")).to_have_attribute("href", "/static/css/themes/catppuccin-latte.min.css")
    page.click('a[href="/admin/health/"]')
    expect(page.locator('a[href="?download=json"]')).to_be_visible()
    page.set_viewport_size({"width": 375, "height": 800})
    page.click(".navbar-toggler")
    expect(page.locator("#navbar")).to_be_visible()
    browser.close()
