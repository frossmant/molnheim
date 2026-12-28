"""The main pages in a real browser, in a light and a dark theme and on a phone: they open without a script
error, fit the window, name every control, repeat no id and can be read. Run with MOLNHEIM_BROWSER_TESTS=1 and
playwright installed (dev/requirements.txt has neither Chrome nor playwright: CI installs them).
MOLNHEIM_BROWSER_SLOW=4 makes the browser four times slower, as on a busy machine: it finds tests that do not wait."""
import os
from unittest import SkipTest, skipUnless
from unittest.mock import patch

import libvirt
from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, override_settings, tag
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.models import UserAttributes
from appsettings.models import AppSettings
from computes.models import Cluster, Compute
from instances.models import HostSample, Instance, PoolSample, SavedConfig, SnapshotPolicy, VMSample
from operations import claims
from operations.models import Claim, NotifyTarget, Operation
from patches.models import PatchServer, PatchState
from power.models import StartOrder, Ups
from vmbackups.models import Backup, BackupPolicy, BackupTarget, BackupTargetPool
from vrtManager.connection import CONN_SOCKET, wvmConnect

VM = """<domain type='test'><name>app01</name><memory>1048576</memory><vcpu>2</vcpu>
<os><type arch='x86_64' machine='q35'>hvm</type></os><devices>
<disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='/default-pool/app01.qcow2'/><target dev='vda' bus='virtio'/></disk>
<interface type='network'><mac address='52:54:00:00:00:01'/><source network='default'/><model type='virtio'/></interface>
<graphics type='vnc'/></devices></domain>"""
CAPABILITIES = """<domainCapabilities><path>/usr/bin/qemu-system-x86_64</path><domain>kvm</domain><machine>q35</machine>
<arch>x86_64</arch><vcpu max='255'/><os supported='yes'><loader supported='yes'><enum name='type'><value>rom</value></enum></loader></os>
<cpu><mode name='host-passthrough' supported='yes'/></cpu><devices><disk supported='yes'>
<enum name='diskDevice'><value>disk</value><value>cdrom</value></enum><enum name='bus'><value>virtio</value><value>sata</value></enum></disk>
<graphics supported='yes'><enum name='type'><value>vnc</value></enum></graphics>
<video supported='yes'><enum name='modelType'><value>virtio</value></enum></video></devices><features/></domainCapabilities>"""

# the page in the side panel, once its scripts have run: what is done before that is lost on a slow machine
PANEL = "#vm-panel .modal-body:not([aria-busy]) iframe:not(.coming)"

CHECK = """() => {
  const seen = {}, shown = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  document.querySelectorAll('[id]').forEach(e => seen[e.id] = (seen[e.id] || 0) + 1);
  const unnamed = [...document.querySelectorAll('input:not([type=hidden]), select, textarea, button, a[href]')].filter(shown).filter(e =>
    !(e.labels?.length || e.getAttribute('aria-label') || e.getAttribute('aria-labelledby') || e.title || e.textContent.trim()
      || e.querySelector('img[alt]:not([alt=""])') || e.value && e.type === 'submit')).map(e => e.outerHTML.slice(0, 150));
  const brush = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  brush.canvas.width = brush.canvas.height = 1;
  const rgba = colour => { brush.clearRect(0, 0, 1, 1); brush.fillStyle = colour; brush.fillRect(0, 0, 1, 1); return brush.getImageData(0, 0, 1, 1).data; };
  const light = c => [0, 1, 2].map(i => { const v = c[i] / 255; return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; })
    .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
  const faint = {};
  for (const e of document.querySelectorAll('body *')) {
    if (!shown(e) || e.closest('[disabled], .disabled, #navbar') || ![...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) continue;
    let back = null;
    for (let p = e; p; p = p.parentElement) {
      const style = getComputedStyle(p), c = rgba(style.backgroundColor);
      if (style.backgroundImage !== 'none' || c[3] > 0 && c[3] < 253) break;  // not one colour: left to the eye
      if (c[3]) { back = c; break; }
    }
    const front = rgba(getComputedStyle(e).color);
    if (!back || front[3] < 253) continue;
    const a = light(front), b = light(back), ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
    if (ratio < 3) faint[e.textContent.trim().slice(0, 30)] = ratio.toFixed(1);
  }
  return {'wider than the window by': Math.max(0, document.documentElement.scrollWidth - innerWidth),
    'ids used twice': Object.keys(seen).filter(id => seen[id] > 1), 'controls without a name': unnamed, 'faint text': faint};
}"""


@tag("processes")  # its server and browser are no matter of a pool's worker
@skipUnless(os.getenv("MOLNHEIM_BROWSER_TESTS") == "1", "MOLNHEIM_BROWSER_TESTS=1 runs them")
@override_settings(ALLOWED_HOSTS=["*"])
class BrowserTests(StaticLiveServerTestCase):
    serialized_rollback = True  # the settings the migrations made
    LOOKS = {"light": ("molnheim-light", 1300, 900), "dark": ("molnheim-dark", 1300, 900), "phone": ("molnheim-light", 390, 844),
             "another theme": ("darkly", 1300, 900)}

    def setUp(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as err:
            raise SkipTest("playwright is not installed") from err
        # libvirt's test driver in place of a host: one running VM, one pool and one network
        real = libvirt.open
        self.driver = real("test:///default")  # kept open: what is defined stays for the others
        self.addCleanup(self.driver.close)
        vm = self.driver.defineXML(VM)
        vm.create()
        self.addCleanup(vm.undefine)
        self.addCleanup(vm.destroy)
        for patcher in (patch("vrtManager.connection.libvirt.open", side_effect=lambda uri: real("test:///default")),
                        patch.object(wvmConnect, "get_dom_cap_xml", return_value=CAPABILITIES),  # the test driver has neither
                        patch.object(wvmConnect, "get_nwfilters", return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.host = Compute.objects.create(name="kvm01", hostname="localhost", type=CONN_SOCKET, login="",
                                           customer="Example", datacenter="Site", cluster="Main")
        Cluster.objects.get_or_create(customer="Example", datacenter="Site", name="Main")
        self.vm = Instance.objects.create(compute=self.host, name="app01", vm_group="Apps",
                                          uuid=self.driver.lookupByName("app01").UUIDString())
        now = timezone.now()
        HostSample.objects.create(compute=self.host, online=True, cpu=20, memory=40, storage=90)
        VMSample.objects.bulk_create(VMSample(instance=self.vm, at=now - timezone.timedelta(minutes=5 * i), cpu=20 + i, memory=50, disk_io=1,
                                              network=2) for i in range(10))
        PoolSample.objects.bulk_create(PoolSample(compute=self.host, name="default-pool", day=(now - timezone.timedelta(days=9 - i)).date(),
                                                  capacity=100 << 30, used=(80 + i) << 30) for i in range(10))
        self.user = User.objects.create_superuser("browser", "browser@example.com", "pw")
        target = BackupTarget.objects.create(name="nas")
        self.policy = BackupPolicy.objects.create(name="Nightly", target=target, time="02:00", keep=3, compute=self.host, owner=self.user)
        self.snapshots = SnapshotPolicy.objects.create(name="Daily", time="03:00", owner=self.user)
        client = Client()
        client.force_login(self.user)
        self.session = client.cookies["sessionid"].value
        self.addCleanup(os.environ.pop, "DJANGO_ALLOW_ASYNC_UNSAFE", None)
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "1"  # playwright's loop runs in this thread; the ORM is used beside it
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        self.browser = self.playwright.chromium.launch(channel=os.getenv("PLAYWRIGHT_CHANNEL", "chrome"),
                                                       args=["--no-sandbox"] if os.geteuid() == 0 else [])
        self.addCleanup(self.browser.close)

    def pages(self):
        vm = reverse("instances:instance", args=[self.vm.pk])
        scope = "?site=Site&customer=Example&cluster=Main"
        return [reverse("index"), reverse("index") + "?host=all", reverse("instances:index"), vm, vm + "#graphics", vm + "#disks", vm + "#processor", vm + "#network",
                reverse("instances:compare") + f"?vm={self.vm.pk}", reverse("instances:index") + "?new=1",
                reverse("computes"), reverse("computes") + scope, reverse("overview", args=[self.host.pk]), reverse("storages", args=[self.host.pk]),
                reverse("networks", args=[self.host.pk]), reverse("instances:create_instance_select_type", args=[self.host.pk]) + "?machine=1", reverse("balance") + scope, reverse("availability") + scope, reverse("protection") + scope, reverse("recovery_plan") + scope, reverse("resources") + scope, reverse("start_order") + scope, reverse("readiness") + scope, reverse("protection"), reverse("resource_settings", args=[Cluster.objects.get(name="Main").pk]),
                *(reverse(name, args=[Cluster.objects.get(name="Main").pk]) for name in ("resource_share", "resource_what_if")), reverse("resource_vms", args=[Cluster.objects.get(name="Main").pk, "kept"]), reverse("plan_mail", args=[Cluster.objects.get(name="Main").pk]), reverse("cover_add", args=[Cluster.objects.get(name="Main").pk, "backup"]) + f"?vm={self.vm.pk}", reverse("instances:protection", args=[self.vm.pk]),
                reverse("cluster_new"), reverse("host_failure", args=[self.host.pk]), *(reverse(name, args=[Cluster.objects.get(name="Main").pk]) for name in (
                    "cluster_redundancy", "redundancy_others", "restart_rule", "keep_apart", "auto_balance")), reverse("services"),
                reverse("attention"), reverse("tuning"), *(reverse("forecast", args=[kind]) for kind in ("processors", "memory", "storage", "network", "vms", "vm-processors", "vm-memory", "vm-storage", "vm-network")), reverse("forecast", args=["vm-storage"]) + f"?vm={self.vm.pk}", reverse("operations:week"), reverse("instances:wastebasket"),
                reverse("network_map") + scope, reverse("health_rules"), reverse("health_rule_new"), reverse("notify:sent"), reverse("operations:jobs"),
                reverse("vmbackups:index"), reverse("vmbackups:index") + "?tab=runs", reverse("vmbackups:index") + "?tab=all", reverse("vmbackups:policies"), reverse("vmbackups:policy", args=[self.policy.pk]),
                reverse("index") + "?customer=Example", reverse("index") + "?customer=Example&site=Site&cluster=Main",
                reverse("instances:cloud_templates"), reverse("instances:cloud_template_new") + "?start=web",
                reverse("instances:scheduled", args=[self.vm.pk]), reverse("instances:snapshot_schedules"), reverse("instances:snapshot_schedule", args=[self.snapshots.pk]),
                reverse("add_host"), reverse("compute_update", args=[self.host.pk]), reverse("notify:targets"), reverse("notify:target_new") + "?kind=rocketchat", reverse("notify:target_new") + "?kind=snmp",
                reverse("power:index"), reverse("power:add"), reverse("patches:index"), reverse("accounts:profile"), reverse("appsettings")]

    def open(self, look, signed_in=True):
        theme, width, height = self.LOOKS[look]
        UserAttributes.objects.update_or_create(user=self.user, defaults={"theme": theme})
        context = self.browser.new_context(viewport={"width": width, "height": height})
        self.addCleanup(context.close)
        if signed_in:
            context.add_cookies([{"name": "sessionid", "value": self.session, "url": self.live_server_url}])
        page = context.new_page()
        page.problems = []
        if slow := float(os.getenv("MOLNHEIM_BROWSER_SLOW", 0)):
            tools = context.new_cdp_session(page)
            tools.send("Emulation.setCPUThrottlingRate", {"rate": slow})
            tools.send("Network.enable")
            tools.send("Network.emulateNetworkConditions", {"offline": False, "latency": 50 * slow, "downloadThroughput": -1, "uploadThroughput": -1})
        page.on("pageerror", lambda err: page.problems.append(str(err)))
        # a refused script or style too; an answer the page itself handles (404, 409, 500) is not one
        page.on("console", lambda m: page.problems.append(m.text)
                if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
        return page

    def until(self, page, true):
        """Waits as page.wait_for_function does, which needs an eval that the page's policy refuses."""
        for _look in range(100):
            if page.evaluate(true):
                return
            page.wait_for_timeout(100)
        self.fail("never true: " + true)

    def test_the_pages(self):
        for look in self.LOOKS:
            page = self.open(look)
            for path in self.pages():
                with self.subTest(look=look, path=path):
                    page.problems.clear()
                    page.goto("about:blank")  # a fragment alone would load nothing
                    answer = page.goto(self.live_server_url + path)
                    self.assertEqual(answer.status, 200)
                    page.wait_for_timeout(700)
                    found = page.evaluate(CHECK)
                    self.assertEqual({key: value for key, value in found.items() if value}, {})
                    self.assertEqual(page.problems, [])

    def test_the_lists_are_cards_on_a_phone(self):
        ups = Ups.objects.create(name="rack-in-the-basement", server="nas.example.com", power_off=True)
        ups.hosts.add(self.host)
        StartOrder.objects.create(instance=self.vm)
        NotifyTarget.objects.create(name="ops", kind="syslog", config={"host": "a-long-name.of-a-log-server.example.com", "port": 6514, "transport": "tls"}, events=[])
        Backup.objects.create(target=self.policy.target, vm_uuid=self.vm.uuid, vm_name="app01", instance=self.vm, compute_name="kvm01", state=Backup.READY,
                              policy=self.policy, verified_at=timezone.now())
        BackupTargetPool.objects.create(target=self.policy.target, compute=self.host, pool="default-pool", pool_uuid="u")
        page = self.open("phone")
        backups = reverse("vmbackups:index")
        for path in (reverse("notify:targets"), reverse("power:index"), backups, backups + "?tab=runs", backups + "?tab=all", reverse("vmbackups:policies"),
                     reverse("vmbackups:targets"), reverse("admin:logs")):
            with self.subTest(path):
                page.goto(self.live_server_url + path)
                page.wait_for_timeout(400)
                self.assertEqual(page.evaluate("""() => [...document.querySelectorAll('.table-stack')].map(table => [getComputedStyle(table.rows[1]).display,
                    table.parentElement.scrollWidth - table.parentElement.clientWidth]).filter(([display, over]) => display !== 'flex' || over > 0)"""), [])
                self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        page.goto(self.live_server_url + backups + "?tab=all")
        self.assertNotIn(">", page.locator("#backups tbody").inner_text())
        page.goto(self.live_server_url + backups)
        bar = page.locator("#chosen-vms")
        self.assertFalse(bar.is_visible())
        page.check("#backup-all")  # a box of its own above the cards
        self.assertEqual(bar.locator("[data-count]").inner_text(), "1")
        self.assertTrue(bar.is_visible() and page.is_enabled("#backup-chosen"))
        page.fill("#coverage-search", "nothing of that name")  # what a filter hides is not chosen
        self.assertFalse(page.locator("[data-choose]").first.is_visible() or bar.is_visible())
        page.fill("#coverage-search", "")
        page.check("[data-choose]")
        page.click("#choose-none")
        self.assertFalse(bar.is_visible() or page.is_checked("[data-choose]"))
        self.assertEqual(page.problems, [])

    def test_the_sign_in_page(self):
        page = self.open("light", signed_in=False)
        page.goto(self.live_server_url + reverse("accounts:login"))
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        page.fill("#id_username", "browser")
        page.fill("#id_password", "pw")
        page.click("#btn-signin")
        page.wait_for_selector("#widget-menu", state="attached")
        self.assertEqual(page.problems, [])

    def test_a_view_of_the_vm_list_is_saved_and_applied(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index"))
        page.fill("#filter", "nothing")
        page.click("#saved-views > button")
        page.fill("#save-view input[name=name]", "Mine")
        page.click("#save-view button")
        page.wait_for_selector("[data-view]", state="attached")
        page.fill("#filter", "")
        page.click("#saved-views > button")
        page.click("[data-view]")
        self.assertEqual(page.input_value("#filter"), "nothing")
        self.assertTrue(page.is_visible("#no-match"))

    def test_the_review_says_why_a_vm_is_skipped(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index"))
        page.check("input[name=vm]")
        page.click("#bulk-power button[value=start]")
        page.wait_for_selector(".bulk-review")
        self.assertIn("Already running (1)", page.inner_text(".bulk-review"))
        self.assertEqual(page.problems, [])

    def test_a_host_is_changed_beside_the_list(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("computes"))
        page.click("td .dropdown button")
        page.click(".dropdown-menu.show a[data-vm-panel]")
        form = page.frame_locator(PANEL)
        self.assertEqual(form.locator("#host-site").input_value(), "s:Site")
        form.locator("#host-organization").select_option("o:")
        self.assertEqual(form.locator("#host-site option").count(), 2)  # that organization's alone, beside the empty one
        form.locator("#host-organization").select_option("o:Example")
        self.assertEqual(form.locator("#id_placement option:checked").inner_text(), "Main")
        self.assertEqual(form.locator("#id_hostname").count(), 0)  # the panel's own machine
        form.locator("#id_details").fill("Rack 7")
        form.locator("#host-form button.btn-primary").click()
        page.wait_for_selector("text=Rack 7")
        self.assertFalse(page.is_visible("#vm-panel"))
        self.assertEqual(page.problems, [])

    def test_the_heatmap_is_drawn_for_memory(self):
        page = self.open("dark")
        page.goto(self.live_server_url + reverse("index"))
        page.click("[data-heat=memory]")
        self.assertEqual(page.inner_text(".heat-cell strong"), "50%")
        self.assertEqual(page.get_attribute(".heat-cell", "data-step"), "4")
        self.assertEqual(page.problems, [])

    def test_the_host_is_shown_once(self):
        AppSettings.objects.filter(key="VIEW_INSTANCES_LIST_STYLE").update(value="nongrouped")
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index"))
        head = page.locator(".vm-table thead th")
        self.assertTrue(page.is_visible(".vm-place"))
        page.click("[data-grid-tools] summary")
        page.locator(".grid-menu label", has_text="Host").locator("input").check()
        self.assertFalse(page.is_visible(".vm-place"))
        self.assertTrue(page.is_visible("th[data-host-column]"))
        cells = page.locator(".vm-table tbody tr:not([data-group-header])").first.locator("td")
        self.assertEqual(cells.count(), head.count())
        self.assertEqual(page.problems, [])

    def test_graphs_of_the_dashboard_are_folded_on_a_phone(self):
        for name in ("kvm02", "kvm03"):  # more than one part
            host = Compute.objects.create(name=name, hostname="localhost", type=CONN_SOCKET, login="",
                                          customer="Of " + name, datacenter="Site", cluster="Main")
            HostSample.objects.create(compute=host, online=True, cpu=20, memory=40, storage=90)
        page = self.open("phone")
        page.goto(self.live_server_url + reverse("index"))
        toggle, chart = page.locator(".level-toggle").first, page.locator(".level-chart").first
        self.assertFalse(chart.is_visible())
        toggle.click()
        self.assertTrue(chart.is_visible())
        self.until(page, "document.querySelector('.level-chart canvas').offsetHeight > 50")  # drawn once it has a size
        page.evaluate("foldLevels(document)")  # as when the dashboard is read again
        self.assertEqual(toggle.get_attribute("aria-expanded"), "true")
        toggle.click()
        self.assertFalse(chart.is_visible())
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        self.assertEqual(page.problems, [])
        page = self.open("light")
        page.goto(self.live_server_url + reverse("index"))
        rows = page.locator(".level-row")
        self.assertEqual([rows.nth(n).locator(".level-chart").first.is_visible() for n in range(rows.count())],
                         [rows.nth(n).get_attribute("data-trouble") is not None for n in range(rows.count())])
        page.locator(".level-row:not([data-trouble]) .level-toggle").first.click()
        page.reload()  # it stays open
        self.assertTrue(page.locator(".level-row:not([data-trouble]) .level-chart").first.is_visible())

    def test_administration_opens_beside_the_page(self):
        page = self.open("light")
        jobs = self.live_server_url + reverse("operations:jobs")
        page.goto(jobs)
        page.click("#administration")
        frame = page.frame_locator(PANEL)
        frame.locator('.admin-menu a[data-section="tags"]').click()
        frame.locator('.admin-menu a[data-section="tags"].active').wait_for()
        self.assertEqual(page.url, jobs)
        self.assertEqual(page.get_attribute("#vm-panel-alone", "href"), self.live_server_url + reverse("admin:tag_list"))
        page.evaluate("window.kept = true")
        frame.locator("body").press("Escape")
        page.wait_for_selector("#vm-panel", state="hidden")
        self.assertTrue(page.evaluate("window.kept"))  # nothing was saved: the page is not read again
        page.click("#administration")
        frame.locator("[name=LOGS_PER_PAGE], #id_LOGS_PER_PAGE").first.fill("50")
        frame.get_by_role("button", name="Save General").click()
        frame.locator("#messages .alert").wait_for()
        self.assertEqual(AppSettings.objects.get(key="LOGS_PER_PAGE").value, "50")
        with page.expect_navigation():
            page.click("#vm-panel .btn-close")
        self.assertEqual(page.url, jobs)
        page.click("#administration")
        frame.locator('.admin-menu a[data-section="health"]').click()
        frame.locator(f'a[href="{reverse("operations:jobs")}"]').first.click()  # leads out of Administration
        page.wait_for_selector("#vm-panel", state="hidden")
        self.assertEqual(page.url, jobs)
        page.goto(self.live_server_url + reverse("admin:logs") + "?panel=1")  # without its frame
        page.wait_for_url("**" + reverse("admin:logs"))
        # the page led to is no page of a frame, which is how the panel knows it
        self.assertEqual([problem for problem in page.problems if "frame-ancestors" not in problem], [])

    def test_a_panel_asks_before_it_loses_what_was_typed(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("operations:jobs"))
        page.click("#administration")
        frame = page.frame_locator(PANEL)
        field, bar = frame.locator("[name=LOGS_PER_PAGE]"), page.locator("#vm-panel .unsaved-bar")
        field.click()
        page.keyboard.press("Escape")
        page.wait_for_selector("#vm-panel", state="hidden")  # nothing was changed
        page.click("#administration")
        field.fill("77")
        page.keyboard.press("Escape")
        bar.wait_for()
        bar.locator("[data-stay]").click()
        self.assertEqual(field.input_value(), "77")
        frame.locator('.admin-menu a[data-section="tags"]').click()
        bar.locator("[data-discard]").click()
        frame.locator('.admin-menu a[data-section="tags"].active').wait_for()
        self.assertEqual(page.locator("#vm-panel iframe").count(), 1)
        page.click("#vm-panel .btn-close")
        page.wait_for_selector("#vm-panel", state="hidden")
        # a VM's settings, on its page and in the panel of a list
        page.goto(self.live_server_url + reverse("instances:instance", args=[self.vm.pk]) + "#settings")
        title = page.locator("#settings-dialog form[action*=change_options] [name=title]")
        title.fill("another")
        page.keyboard.press("Escape")
        page.locator("#settings-dialog .unsaved-bar [data-discard]").click()
        page.wait_for_selector("#settings-dialog", state="hidden")
        self.assertNotEqual(title.input_value(), "another")
        self.assertEqual(page.problems, [])

    def test_a_schedule_is_made_beside_the_backups(self):
        BackupTargetPool.objects.create(target=self.policy.target, compute=self.host, pool="default-pool", pool_uuid="u")
        page = self.open("light")
        listed = self.live_server_url + reverse("vmbackups:index")
        page.goto(listed)
        page.locator("main, #main").get_by_role("link", name="Schedules", exact=True).click()
        frame = page.frame_locator(PANEL)
        frame.get_by_role("link", name="New schedule").first.click()
        frame.locator("[name=name]").fill("beside")
        frame.get_by_role("link", name="Cancel").click()  # asks nothing
        frame.get_by_role("link", name="Snapshot schedules").click()
        frame.locator('nav a.active:has-text("Snapshot schedules")').wait_for()
        self.assertEqual(page.url, listed)
        page.click("#vm-panel .btn-close")
        page.wait_for_selector("#vm-panel", state="hidden")
        self.assertEqual(page.problems, [])

    def test_jobs_restores_and_the_profile_open_beside_the_page(self):
        BackupTargetPool.objects.create(target=self.policy.target, compute=self.host, pool="default-pool", pool_uuid="u")
        backup = Backup.objects.create(target=self.policy.target, vm_uuid=self.vm.uuid, vm_name="app01", instance=self.vm, compute_name="kvm01", state=Backup.READY)
        job = Operation.objects.create(kind="noop", state=Operation.SUCCEEDED, username="x", resource_label="kvm01/app01", finished_at=timezone.now())
        page = self.open("light")
        title, frame = page.locator("#vm-panel-title"), page.frame_locator(PANEL)

        def closed():
            page.wait_for_selector("#vm-panel", state="hidden")
        listed = self.live_server_url + reverse("operations:jobs")
        page.goto(listed)
        page.locator(f'#job-updates a[href="{reverse("operations:job", args=[job.pk])}"]').click()
        frame.locator("#job-updates").wait_for()
        self.assertEqual((title.inner_text(), page.url), ("Job", listed))
        page.keyboard.press("Escape")
        closed()
        listed = self.live_server_url + reverse("vmbackups:index") + "?tab=all"
        page.goto(listed)
        page.locator("#backups tbody [data-bs-toggle=dropdown]").first.click()
        page.locator(f'.dropdown-menu.show a[href="{reverse("vmbackups:restore", args=[backup.uuid])}"]').click()
        frame.locator("[data-panel-cancel]").wait_for()
        self.assertEqual(title.inner_text(), "Restore")
        frame.locator("[data-panel-cancel]").click()
        closed()
        self.assertEqual(page.url, listed)
        page.click('#navbar a[title="Edit profile"]')
        frame.locator("#personal-theme").evaluate("async () => { if (document.readyState !== 'complete') await new Promise(done => addEventListener('load', () => done())); }")
        frame.locator("#personal-theme").select_option("molnheim-dark")
        frame.locator("#appearance-saved:has-text('✓')").wait_for()
        with page.expect_navigation():  # the page beneath takes the theme too
            page.click("#vm-panel .btn-close")
        self.assertEqual(page.evaluate("document.documentElement.dataset.panelTheme"), "molnheim-dark")
        self.assertEqual(page.problems, [])

    def test_the_form_of_a_host_finds_its_bmc_by_itself(self):
        page = self.open("light" if "light" in self.LOOKS else next(iter(self.LOOKS)))
        page.goto(self.live_server_url + reverse("add_host"))
        with patch("computes.hostpower.bmc.find", return_value=("192.0.2.101", False, ["ADMIN"])) as find, patch("computes.views.shutil.which", return_value="/usr/bin/ipmitool"):
            page.reload()
            page.fill("#id_hostname", "192.0.2.9")
            page.locator("#host-form details summary").last.click()
            self.until(page, "document.getElementById('id_bmc_address').value !== ''")
            self.assertEqual(page.input_value("#id_bmc_address"), "192.0.2.101")
            self.assertEqual(page.input_value("#id_bmc_login"), "ADMIN")
            self.assertIn("192.0.2.101", page.inner_text("#bmc-answer"))
            self.assertEqual(find.call_count, 1)
        self.assertEqual(page.problems, [])

    def test_the_dashboard_leaves_out_what_is_empty(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("index"))
        page.wait_for_timeout(500)
        self.assertFalse(page.locator('[data-widget="Favorites"]').is_visible())
        page.click("text=Widgets")
        page.locator('[data-name="Favorites"] input').check()
        self.assertTrue(page.locator('[data-widget="Favorites"]').is_visible())
        page.reload()
        page.wait_for_timeout(500)
        self.assertTrue(page.locator('[data-widget="Favorites"]').is_visible())
        page.click('[data-activity="alarm"]')
        self.assertEqual(page.locator('[data-kind="job"]:visible, [data-kind="change"]:visible').count(), 0)
        self.assertEqual(page.problems, [])

    def test_the_keyboard_reaches_the_page_and_shows_where_it_is(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index"))
        page.keyboard.press("Tab")
        self.assertEqual(page.evaluate("document.activeElement.hash"), "#results")
        page.keyboard.press("Enter")
        self.assertEqual(page.evaluate("document.activeElement.id"), "results")  # past the menu and the inventory
        for _stop in range(12):
            page.keyboard.press("Tab")
            marked = """() => { const style = getComputedStyle(document.activeElement);
                return document.activeElement.closest('#results') && (style.outlineStyle !== 'none' || style.boxShadow !== 'none') || document.activeElement.outerHTML }"""
            self.assertIs(page.evaluate(marked), True)
        page.goto(self.live_server_url + reverse("instances:instance", args=[self.vm.pk]))
        self.assertEqual(page.evaluate("[...document.querySelectorAll('[role=tablist]')].flatMap(list => [...list.querySelectorAll('button:not([role=tab])')]).length"), 0)
        self.assertEqual(page.problems, [])

    def test_a_host_is_one_line_of_the_list_on_a_phone(self):
        page = self.open("phone")
        page.goto(self.live_server_url + reverse("instances:index"))
        head = page.locator("tr[data-group-header]").first
        self.assertLess(head.bounding_box()["height"], 60)
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})

    def test_the_dashboard_keeps_its_order(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("index"))
        page.click("text=Widgets")
        page.click('[data-name="Host health"] [data-up]')
        page.reload()
        order = page.eval_on_selector_all("[data-widget]", "all => all.map(one => one.dataset.widget)")
        self.assertLess(order.index("Host health"), order.index("Heatmap"))

    def test_a_hidden_section_is_named_and_comes_back(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("index"))
        page.wait_for_timeout(500)
        line = page.locator("#hidden-widgets")
        page.click("text=Widgets")
        page.locator('[data-name="System events"] input').uncheck()
        page.reload()
        self.assertFalse(page.locator('[data-widget="System events"]').is_visible())
        line.get_by_role("button", name="Show Recent activity again").click()
        self.assertTrue(page.locator('[data-widget="System events"]').is_visible())
        self.assertEqual(line.locator("[data-show]").count(), 0)
        self.assertEqual(page.problems, [])

    def test_what_was_done_is_told_once(self):
        page = self.open("light")
        address = f"**{reverse('activity')}"
        with page.expect_response(address):
            page.goto(self.live_server_url + reverse("index"))
        page.wait_for_timeout(300)
        with page.expect_response(address):
            page.click("#setup-checklist form button")
        page.wait_for_timeout(300)
        self.assertTrue(page.locator("#messages .alert").is_visible())
        self.assertEqual(page.locator("#notifications .toast").count(), 0)  # the page says it
        page.click("#messages button[name=show]")
        page.wait_for_selector("#notifications .toast")  # and here it does not
        self.assertIn("The setup checklist is shown", page.inner_text("#notifications"))
        self.assertEqual(page.problems, [])

    def test_a_rule_is_chosen_for_a_new_vm(self):
        rule = Cluster.objects.get(name="Main").apart_rules.create(name="DCs")
        rule.instances.add(self.vm)
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index") + "?new=1&site=Site&customer=Example&cluster=Main")
        page.select_option("#apart", str(rule.pk))
        page.wait_for_url(f"**apart={rule.pk}*")
        self.assertEqual(page.input_value("#apart"), str(rule.pk))
        self.assertEqual(page.problems, [])

    @patch("vrtManager.hostdetails.wvmHostDetails.get_memory_usage", return_value={"total": 8 << 30, "usage": 2 << 30, "percent": 25})
    @patch.object(wvmConnect, "get_machine_types", return_value=["pc"])  # the test driver has neither
    def test_a_new_vm_is_made_beside_the_list(self, *_):
        page = self.open("light")
        listed = self.live_server_url + reverse("instances:index") + "?site=Site&customer=Example&cluster=Main"
        page.goto(listed)
        new = page.locator("a.btn[data-vm-panel][href*='new=1']")
        new.click()
        frame = page.frame_locator(PANEL)
        frame.locator("#AddInstance :checked").wait_for()  # the only host
        self.assertEqual({key: value for key, value in page.frames[1].evaluate(CHECK).items() if value}, {})
        frame.locator("[data-panel-cancel]").click()
        page.wait_for_selector("#vm-panel", state="hidden")
        self.assertEqual(page.url, listed)
        new.click()
        frame.locator("#AddInstance button").click()
        frame.locator("#next:enabled").click()
        frame.locator("#vm_name").fill("beside")
        frame.locator("#creation-steps").get_by_text("3. Disk and network").wait_for()
        self.assertEqual(page.url, listed)
        frame.locator("[data-room]").wait_for()  # what fits on the host
        self.assertIn("free on this host", frame.locator("[data-room]").inner_text())
        frame.locator("[data-next]").click()
        frame.locator("#vm_hdd_size").fill("1")
        frame.locator("[data-next]").click()
        frame.locator("[name=vcpu_mode]").select_option("host-passthrough")
        frame.locator("[data-next]").click()
        frame.locator("[name=create]").click()
        page.wait_for_url("**" + reverse("instances", args=[self.host.pk]))
        self.assertEqual(Operation.objects.get(kind="instance.create").params["name"], "beside")
        self.assertEqual(page.problems, [])

    def test_the_inventory_has_a_column_of_its_own(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index"))
        menu, tree = (page.locator(part).bounding_box() for part in (".molnheim-nav", "#main > .fleet-tree"))
        self.assertGreaterEqual(tree["x"], menu["x"] + menu["width"] - 1)
        self.assertEqual(page.problems, [])

    def test_the_settings_open_beside_the_page(self):
        page = self.open("light")
        address = self.live_server_url + reverse("instances:instance", args=[self.vm.pk])
        page.goto(address + "#options")
        page.wait_for_selector("#settings-dialog.show #options.active")
        self.until(page, "document.querySelector('#settings-dialog').contains(document.activeElement)")
        page.keyboard.press("Escape")
        page.wait_for_selector("#settings-dialog", state="hidden")
        self.assertEqual(page.url, address)
        page.click("#settings-tab")
        page.wait_for_selector("#settings-dialog.show")
        self.assertEqual(page.evaluate("document.querySelector('#vm-summary').getBoundingClientRect().top >= 0"), True)
        page.keyboard.press("Escape")
        self.until(page, "document.activeElement.id === 'settings-tab'")
        self.assertEqual(page.problems, [])

    def test_a_host_s_card_opens_its_graphs(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("index"))
        self.assertEqual(page.locator(".host-charts").count(), 0)
        page.locator(".host-card strong").first.click()
        page.wait_for_selector(".host-charts canvas")
        page.locator(".host-card strong").first.click()
        page.wait_for_selector(".host-charts", state="detached")
        self.assertEqual(page.problems, [])

    def test_the_search_does_things(self):
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:index"))
        page.keyboard.press("Control+k")
        page.wait_for_selector("#command-results a:has-text('app01')")
        page.fill("#command-palette input", "migrate app01")
        self.assertIn("app01", page.inner_text("#command-results a[aria-selected=true]"))
        page.fill("#command-palette input", "restart app01")
        page.keyboard.press("Enter")
        page.wait_for_selector("#confirm-dialog.show")
        self.assertIn("app01", page.inner_text("#confirm-dialog"))
        page.click("#confirm-dialog .btn-close")
        page.keyboard.press("Control+k")
        page.wait_for_selector("#command-results a:has-text('app01')")
        page.fill("#command-palette input", "settings app01")
        page.keyboard.press("Enter")
        page.wait_for_selector("#settings-dialog.show")
        self.assertEqual(page.problems, [])

    @override_settings(OTP_ENABLED=True)
    def test_the_code_is_asked_for_after_the_password(self):
        user = User.objects.create_user("coded", password="pw-correct-horse")
        TOTPDevice.objects.create(user=user, confirmed=True)
        for look in ("light", "phone"):
            page = self.open(look, signed_in=False)
            page.goto(self.live_server_url + reverse("accounts:login"))
            page.fill("#id_username", "coded")
            page.fill("#id_password", "pw-correct-horse")
            page.click("#btn-signin")
            page.wait_for_selector("#id_otp_token")
            self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
            page.fill("#id_otp_token", "000000")
            page.click("#btn-signin")
            page.wait_for_selector("#code-error")
            self.assertEqual(page.problems, [])

    def test_the_migration_panel_keeps_its_width(self):
        Compute.objects.create(name="kvm02", hostname="192.0.2.99", type=2, login="u", customer="Example", datacenter="Site", cluster="Main")
        page = self.open("light")
        page.goto(self.live_server_url + reverse("instances:instance", args=[self.vm.pk]) + "#migrate")
        page.wait_for_selector("#migrate-dialog.show #migrate-options")
        width = page.locator("#migrate-dialog .modal-content").bounding_box()["width"]
        page.click("#migrate-options > summary")
        page.wait_for_selector("#delete_source")
        page.click("#vm_live_migrate")
        self.assertTrue(page.is_disabled("#autoconverge"))
        page.click("#vm_live_migrate")
        self.assertTrue(page.is_enabled("#autoconverge"))
        self.assertAlmostEqual(page.locator("#migrate-dialog .modal-content").bounding_box()["width"], width, places=1)
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})

    def test_the_profile_saves_what_is_chosen(self):
        page = self.open("light")
        profile = self.live_server_url + reverse("accounts:profile")
        page.goto(profile)
        page.select_option("#personal-theme", "molnheim-dark")
        page.locator("#appearance-saved", has_text="Saved").wait_for()
        page.wait_for_selector("html[data-bs-theme=dark]")
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        page.select_option("[name=density]", "compact")
        page.locator("#workspace-saved", has_text="Saved").wait_for()
        page.select_option("#personal-theme", "auto")
        page.wait_for_selector("html:not([data-bs-theme])")
        self.assertTrue(page.is_visible("[name=theme_dark]"))
        page.locator("#appearance-saved", has_text="Saved").wait_for()
        with page.expect_navigation():
            page.select_option("#personal-language", "sv")
        page.wait_for_selector("html[lang=sv]")
        own = UserAttributes.objects.get(user=self.user)
        self.assertEqual((own.theme, own.density, own.language), ("auto", "compact", "sv"))
        # a choice that is not kept is told, and can be sent again
        page.route("**/accounts/profile/", lambda route: route.abort() if route.request.method == "POST" else route.continue_())
        page.select_option("[name=density]", "comfortable")
        page.wait_for_selector("#workspace-saved button")
        page.unroute("**/accounts/profile/")
        page.click("#workspace-saved button")
        page.locator("#workspace-saved", has_text="✓").wait_for()
        self.assertEqual(UserAttributes.objects.get(user=self.user).density, "comfortable")

    def test_findings_of_one_cause_are_a_line_that_opens(self):
        for n in range(3):
            Instance.objects.create(compute=self.host, name=f"old{n}", uuid=f"old-{n}", oldest_snapshot=timezone.now() - timezone.timedelta(days=60))
        page = self.open("phone")
        page.goto(self.live_server_url + reverse("attention"))
        group = page.locator(".health-group", has_text="Old snapshots")
        self.assertEqual(group.locator("[data-count]").inner_text(), "3")
        self.assertFalse(group.locator(".attention-row").first.is_visible())
        group.locator("summary").click()
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        group.locator(".attention-row").first.get_by_role("button", name="Acknowledge").click()  # two are left, no group any more
        group.wait_for(state="detached")
        self.assertEqual(page.locator(".attention-row[data-item=snapshots]").count(), 2)
        self.assertEqual(page.problems, [])

    def test_what_could_not_be_checked_is_one_row(self):
        for n in range(3):
            Instance.objects.create(compute=self.host, name=f"gone{n}", uuid=f"00000000-0000-4000-8000-00000000000{n}")
        page = self.open("phone")
        page.goto(self.live_server_url + reverse("tuning"))
        row = page.locator("#tuning-failed")
        row.wait_for()
        page.wait_for_selector("#tuning-failed button:enabled")
        self.assertEqual(row.locator("[data-count]").inner_text(), "3")
        self.assertEqual(page.locator("#tuning-list > section:visible", has_text="gone").count(), 0)
        row.locator("summary").click()
        self.assertEqual(" ".join(row.locator("li").all_inner_texts()), "kvm01: gone0, gone1, gone2")
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        Instance.objects.filter(name="gone0").update(uuid=self.driver.lookupByName("test").UUIDString())
        row.get_by_role("button").click()
        page.locator("#tuning-failed [data-count]", has_text="2").wait_for()
        self.assertEqual(page.problems, [])

    def test_the_page_of_a_vm_that_is_backed_up(self):
        SavedConfig.note(self.vm, VM.replace("type='test'", "type='kvm'"))
        Instance.objects.filter(pk=self.vm.pk).update(agent_issue="missing", disk_warning="Raw image")
        job = Operation.objects.create(kind="backup.create", state=Operation.RUNNING, resource=claims.instance_key(self.vm.uuid), params={"instance": self.vm.pk},
                                       submission_key="run", progress_done=1, progress_total=4)
        Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        for look in ("dark", "phone"):
            page = self.open(look)
            page.goto(self.live_server_url + reverse("instances:instance", args=[self.vm.pk]) + "#graphics")  # as a link to a tab does
            page.wait_for_selector("#usage-past canvas")
            page.wait_for_timeout(500)
            self.assertEqual(page.evaluate("[scrollY < 5, Chart.getChart(document.querySelector('[data-usage-metric=cpu]')).data.datasets[0].data.length]"), [True, 10])
            self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
            page.click("#overview-tab")
            self.assertIn("app01.qcow2", page.inner_text("#overview"))
            self.assertTrue(page.is_visible("[data-window]") and page.is_disabled(".vm-actions button:has-text('Settings')"))
            page.click("#vm-operations > button")
            page.click("#backups-tab")
            page.wait_for_selector("#backups-dialog.show #backups")
            page.wait_for_url("**#backups")
            page.keyboard.press("Escape")
            page.wait_for_selector("#backups-dialog", state="hidden")
            self.assertNotIn("#", page.url)
            page.goto(self.live_server_url + reverse("attention"))
            self.assertEqual((page.locator(".health-vm .attention-row").count(), page.locator("[data-working]").count()), (3, 1))  # no backup of it either
            page.evaluate("document.querySelector('[data-filter=kind]').value = 'Guest agent'; document.getElementById('health-filters').dispatchEvent(new Event('change'))")
            self.assertEqual(page.locator(".health-vm .attention-row:visible").count(), 1)
            self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
            self.assertEqual(page.problems, [])

    def test_what_a_filter_hides_is_not_installed(self):
        PatchServer.objects.create(url="https://manager.example.com", username="u", password="p", installs=True, read_at=timezone.now(), tried_at=timezone.now())
        other = Compute.objects.create(name="kvm02", hostname="192.0.2.99", type=2, login="u", customer="Example", datacenter="Site", cluster="Main")
        moved = Instance.objects.create(compute=other, name="far01", uuid="far-1")
        for n, vm in enumerate((self.vm, moved)):
            PatchState.objects.create(system=n, name=vm.name, instance=vm, security=1, read_at=timezone.now())
        page = self.open("light")
        page.goto(self.live_server_url + reverse("patches:index"))
        self.assertFalse(page.is_visible("#install-form"))
        page.check("#install-all-shown")
        self.assertEqual(page.inner_text("#install-button").strip(), "Install 2")
        page.click("[data-filters-toggle]")
        page.select_option("[data-filter=host]", "kvm02")
        self.assertEqual(page.inner_text("#install-button").strip(), "Install 1")
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        self.assertEqual(page.problems, [])

    def test_a_redundancy_group_is_made_at_the_side_of_the_page(self):
        other = Compute.objects.create(name="kvm02", hostname="localhost", type=CONN_SOCKET, login="", customer="Example", datacenter="Site", cluster="Main")
        for look in ("dark", "phone"):
            page = self.open(look)
            page.goto(self.live_server_url + reverse("availability") + "?customer=Example&site=Site&cluster=Main")
            page.click("#redundancy .rg-top a.btn")
            frame = page.frame_locator(PANEL)
            card, second = (frame.locator(f"[data-host='{host.pk}']") for host in (self.host, other))
            if look == "dark":
                card.locator(".rg-grip").drag_to(frame.locator("[data-side=a]"))
                second.focus()
                page.keyboard.press("ArrowRight")
                page.keyboard.press("ArrowRight")
            else:  # a finger selects and puts
                for one, side in ((card, "a"), (second, "b")):
                    one.click()
                    frame.locator(f"[data-side={side}] header").click()
            self.assertEqual([frame.locator(f"[data-side={side}] [data-host]").count() for side in "ab"], [1, 1])
            self.assertEqual({key: value for key, value in page.frames[1].evaluate(CHECK).items() if value}, {})
            with page.expect_navigation():
                frame.locator(".host-form-foot .btn-primary").click()
            page.wait_for_selector(".rg-card [data-board]")
            sides = Cluster.objects.get(name="Main").redundancy[0]["sides"]
            self.assertEqual([side["hosts"] for side in sides], [[self.host.pk], [other.pk]])
            self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
            self.assertEqual(page.problems, [])
            Cluster.objects.update(redundancy=[], failover={})

    def test_a_vm_is_added_to_a_group_and_taken_out_again(self):
        other = Compute.objects.create(name="kvm02", hostname="localhost", type=CONN_SOCKET, login="", customer="Example", datacenter="Site", cluster="Main")
        Cluster.objects.filter(name="Main").update(redundancy=[
            {"id": name.lower(), "name": name, "mode": "spread", "same": False, "both": False, "everyone": False, "room": name == "Main",
             "sides": [{"hosts": [self.host.pk]}, {"hosts": [other.pk]}], "behaviour": {}} for name in ("Main", "Critical")])
        page = self.open("light")
        # so tall that nothing scrolls beneath the pointer; from the start, as a change of size while a page fades in is an error in the console
        page.set_viewport_size({"width": 1300, "height": 2600})
        page.goto(self.live_server_url + reverse("availability") + "?customer=Example&site=Site&cluster=Main")
        self.assertEqual(page.locator(".rg-card[data-group] .rg-toggle").count(), 2)
        page.locator("a[href*='only=vms'][href*='Critical']").first.click()
        frame = page.frame_locator(PANEL)
        frame.locator(f"input[name=vm][value='{self.vm.pk}']").check()
        with page.expect_navigation():
            frame.locator(".host-form-foot .btn-primary").click()
        self.vm.refresh_from_db()
        self.assertEqual((self.vm.remote_restart, self.vm.redundancy_group), (True, "critical"))
        self.assertFalse(page.locator("form[action*='leave'] button").is_visible())  # of several groups each is one line
        page.locator("[data-group=critical] .rg-toggle").click()
        page.locator("form[action*='leave'] button").click()
        with page.expect_navigation():
            page.locator(".modal.show .modal-footer .btn:not([data-bs-dismiss])").click()
        self.vm.refresh_from_db()
        self.assertNotEqual(self.vm.remote_restart, True)
        def drag(what, onto):
            """As a hand does it: the pointer passes over the target before it lets go, which is where it stood when the pointer came."""
            what.hover()
            page.mouse.down()
            for _time in range(3):
                onto.hover(force=True)
            page.wait_for_selector(".rg-card.is-over")
            page.mouse.up()

        # dragged from none to a group, and to another
        with page.expect_navigation():
            drag(page.locator("#no-group [data-vm] span").first, page.locator("[data-group=critical] .rg-toggle"))
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.redundancy_group, "critical")
        self.assertEqual(page.locator("[data-group=critical] .rg-toggle").get_attribute("aria-expanded"), "true")  # as it was before
        with page.expect_navigation():
            drag(page.locator("[data-group=critical] [data-vm] span").first, page.locator("[data-group=main] .rg-toggle"))
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.redundancy_group, "critical")  # refused: that one keeps room, and there is none
        self.assertIn("keeps room", page.inner_text("body"))
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        self.assertEqual(page.problems, [])

    def test_a_panel_that_is_done_leads_the_page_beneath_on(self):
        from playwright.sync_api import Error as PlaywrightError

        Compute.objects.create(name="kvm02", hostname="localhost", type=CONN_SOCKET, login="", customer="Example", datacenter="Site", cluster="Main")
        page = self.open("light")
        page.goto(self.live_server_url + reverse("availability") + "?customer=Example&site=Site&cluster=Main")
        page.locator("a[href*='/redundancy/']").first.click()
        page.locator("#vm-panel iframe:not(.coming)").wait_for()
        # not while the script of its frame still runs: Safari does not go on from a frame that is gone
        inside = page.frame_locator(PANEL)
        inside.locator("#redundancy-form").wait_for()
        self.assertEqual(page.problems, [])
        self.assertTrue(page.evaluate("""() => {
            const frame = document.querySelector('#vm-panel iframe');
            window.beneath = true;
            frame.dispatchEvent(new CustomEvent('panel-saved', {detail: {goto: location.href}}));
            return frame.isConnected;
        }"""))
        for _look in range(50):
            page.wait_for_timeout(100)
            try:
                if not page.evaluate("Boolean(window.beneath)"):
                    break
            except PlaywrightError:  # it is on its way just now
                continue
        page.wait_for_load_state()
        self.assertFalse(page.is_visible("#vm-panel"))
        self.assertEqual(page.problems, [])

    def test_the_start_order_is_dragged(self):
        from power.models import StartOrder

        made = [Instance.objects.create(compute=self.host, name=name, uuid=f"order-{name}") for name in ("one", "six", "two", "four")]
        for vm, place in zip(made, (1, 2, 2, 3)):
            StartOrder.objects.create(instance=vm, place=place)
        page = self.open("light")
        page.goto(self.live_server_url + reverse("start_order") + "?customer=Example&site=Site&cluster=Main")
        rows = page.locator("#start-order [data-order] > li")
        said = lambda: rows.evaluate_all("rows => rows.map(row => row.dataset.vm + row.querySelector('[data-number]').textContent)")
        self.assertEqual(said(), ["one1", "six2", "two2", "four3"])
        page.locator("li[data-vm=four] .so-grip").drag_to(page.locator("li[data-vm=one] .so-grip"), target_position={"x": 2, "y": 1})
        self.assertEqual(said(), ["four1", "one2", "six3", "two3"])
        page.locator("li[data-vm=six] [data-step='-1']").click()  # the first of two that start together: the other stays behind
        self.assertEqual(said(), ["four1", "six2", "one3", "two4"])
        page.locator("li[data-vm=two] .so-more summary").click()
        page.locator("li[data-vm=two] [data-together]").check()
        self.assertEqual(said(), ["four1", "six2", "one3", "two3"])
        page.locator("#start-order .save-bar button").click()
        page.wait_for_load_state()
        self.assertEqual(dict(StartOrder.objects.values_list("instance__name", "place")), {"four": 1, "six": 2, "one": 3, "two": 3})
        self.assertEqual(page.problems, [])

    def test_a_readiness_check_shows_how_far_it_is(self):
        from computes.models import Cluster
        from computes.ready import key

        cluster = Cluster.objects.get(name="Main", customer="Example")
        op = Operation.objects.create(kind="cluster.readiness", resource=key(cluster), resource_label="Main", state=Operation.RUNNING, submission_key="ready", intent={"done": 1, "total": 4})
        page = self.open("light")
        page.goto(self.live_server_url + reverse("readiness") + "?customer=Example&site=Site&cluster=Main")
        page.wait_for_selector("[data-ready-running] [aria-valuenow='25']")
        Operation.objects.filter(pk=op.pk).update(state=Operation.SUCCEEDED)
        page.wait_for_selector("[data-ready-running]", state="detached")
        self.assertEqual(page.problems, [])

    def test_a_vms_settings_open_beside_the_health_page(self):
        page = self.open("dark")
        health = self.live_server_url + reverse("tuning")
        page.goto(health)
        page.locator("[data-vm-panel]").first.click()
        frame = page.frame_locator(PANEL)
        frame.locator("#vm-workspace").wait_for(state="attached")
        self.assertEqual(page.frames[1].evaluate("[...document.querySelectorAll('nav.molnheim-nav, .fleet-tree')].map(e => e.outerHTML.slice(0, 200))"), [])
        self.assertEqual({key: value for key, value in page.evaluate(CHECK).items() if value}, {})
        page.frames[1].evaluate("location.hash = '#options'")
        self.assertTrue(frame.locator("[data-save-bar] button").is_disabled())  # nothing is changed yet
        frame.locator("#options-title").fill("Shown beside the list")
        frame.locator("[data-save-bar] button").click()
        frame.locator("#settings-dialog #messages .alert").wait_for()  # saved, and said in the panel
        self.assertEqual(page.url, health)
        page.keyboard.press("Escape")
        page.wait_for_selector("#vm-panel", state="hidden")
        self.assertEqual((page.url, page.locator("#vm-panel iframe").count()), (health, 0))
        self.assertEqual(page.problems, [])
        # only the page asked for as a panel may be shown in a frame, and only by the panel itself
        vm = reverse("instances:instance", args=[self.vm.pk])
        for address, frames in ((vm, "'none'"), (vm + "?panel=1", "'self'")):
            headers = page.request.get(self.live_server_url + address).headers
            self.assertIn("frame-ancestors " + frames, headers["content-security-policy"])
