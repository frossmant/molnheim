"""Power cuts: a UPS that is read, VMs that stop and start in order, on a small libvirt of its own."""
import socketserver
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from libvirt import VIR_CONNECT_LIST_DOMAINS_AUTOSTART, libvirtError

from computes.models import Compute
from instances.models import Instance
from operations.models import Alert, NotifyTarget
from operations.utils import words
from power import nut, order, watch
from power.models import HostPower, StartOrder, Ups
from vrtManager.util import OperationError


class Host:
    """A libvirt connection: names of VMs that run, and what was asked."""

    def __init__(self, *names):
        self.vms, self.asked, self.up, self.stuck, self.broken = {name: True for name in names}, [], 90000, set(), {}

    def getCPUStats(self, *_):
        return {"kernel": 0, "user": self.up * 10**9, "idle": self.up * 3 * 10**9, "iowait": 0}

    def dom(self, name):
        def shutdown():
            self.asked.append(f"-{name}")
            self.vms[name] = name in self.stuck

        def create():
            if self.broken.get(name, 0):
                self.broken[name] -= 1
                raise libvirtError("no storage")
            self.asked.append(f"+{name}")
            self.vms[name] = True
        return SimpleNamespace(UUIDString=lambda: f"u-{name}", isActive=lambda: self.vms[name], shutdown=shutdown, create=create, state=lambda: (1 if self.vms[name] else 5, 0))

    def listAllDomains(self, flags):
        return [] if flags == VIR_CONNECT_LIST_DOMAINS_AUTOSTART else [self.dom(name) for name, runs in self.vms.items() if runs]

    def lookupByUUIDString(self, uuid):
        return self.dom(uuid[2:])


class NutTests(TestCase):
    def serve(self, answer):
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.server.asked = self.rfile.readline()
                self.wfile.write(answer.encode())
        server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        return server

    def test_variables_are_read(self):
        server = self.serve('BEGIN LIST VAR ups\nVAR ups battery.charge "87"\nVAR ups ups.status "OB DISCHRG"\nVAR ups device.model "Back-UPS \\"ES\\" 700"\nEND LIST VAR ups\n')
        found = nut.variables(*server.server_address, "ups")
        self.assertEqual(found, {"battery.charge": "87", "ups.status": "OB DISCHRG", "device.model": 'Back-UPS "ES" 700'})
        self.assertEqual(server.asked, b"LIST VAR ups\n")

    def test_refusals_are_told(self):
        for answer, text in (("ERR ACCESS-DENIED\n", "allow it there"), ("ERR UNKNOWN-UPS\n", "no UPS of that name"), ("ERR X\n", "answered"), ("", "ended the connection")):
            with self.assertRaisesRegex(OperationError, text):
                nut.variables(*self.serve(answer).server_address, "ups")
        with self.assertRaisesRegex(OperationError, "does not answer"):
            nut.variables("127.0.0.1", 1, "ups")


class PowerTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(name="kvm1", hostname="192.0.2.1", login="root", type=2)
        self.libvirt = Host("db", "web", "dc", "extra", "off")
        self.libvirt.vms["off"] = False
        self.vms = {name: Instance.objects.create(compute=self.host, name=name, uuid=f"u-{name}") for name in self.libvirt.vms}
        for name, place in (("dc", 1), ("db", 2), ("web", 3), ("off", 1)):
            StartOrder.objects.create(instance=self.vms[name], place=place, wait=0)
        self.ups = Ups.objects.create(name="rack", server="nas", after=5, left=10)
        self.ups.hosts.add(self.host)
        NotifyTarget.objects.create(name="t", kind="webhook", config={}, events=["ups.battery", "ups.shutdown", "ups.lost", "host.started"])
        self.values = {"ups.status": "OL", "battery.charge": "100", "battery.runtime": "3600"}
        self.answers = True
        proxy = SimpleNamespace(wvm=self.libvirt, host_info=[0, 0, 4])
        self.clock = 0.0
        for patcher in (patch("power.order.close_old_connections"), patch.object(Compute, "connection", self.libvirt), patch.object(Compute, "proxy", proxy), patch.object(Compute, "status", property(lambda _s: self.answers)),
                        patch("power.nut.variables", side_effect=self.read), patch("power.order.time.sleep", side_effect=self.sleep),
                        patch("power.order.time.monotonic", side_effect=lambda: self.clock)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def read(self, *_):
        if self.values is None:
            raise OperationError("gone")
        return self.values

    def sleep(self, seconds):
        self.clock += seconds

    def step(self):
        watch.look()
        for pk in HostPower.objects.exclude(phase="").values_list("pk", flat=True):
            order.go_on(pk)
        return HostPower.objects.filter(compute=self.host).first()

    def battery(self, minutes, **values):
        self.values = {**(self.values or {}), "ups.status": "OB DISCHRG", **values}
        self.step()
        Ups.objects.filter(name="rack").update(battery_since=timezone.now() - timedelta(minutes=minutes))

    def test_a_short_cut_only_tells(self):
        self.battery(1)
        self.values["ups.status"] = "OL"
        self.step()
        self.assertEqual(self.libvirt.asked, [])
        self.assertEqual([(a.event, a.resolved) for a in Alert.objects.order_by("pk")], [("ups.battery", False), ("ups.battery", True)])

    def test_a_long_one_stops_in_reverse_and_starts_in_order(self):
        self.battery(6)
        row = self.step()
        self.assertEqual((self.libvirt.asked, row.phase), (["-extra", "-web", "-db", "-dc"], "waiting"))
        self.assertEqual(self.step().phase, "waiting")
        self.values["ups.status"] = "OL CHRG"
        self.assertEqual(self.step().phase, "waiting")  # for two minutes
        Ups.objects.update(mains_since=timezone.now() - timedelta(minutes=3))
        self.libvirt.asked.clear()
        self.assertEqual((self.step().phase, self.libvirt.asked), ("", ["+dc", "+db", "+web", "+extra"]))
        self.assertFalse(self.libvirt.vms["off"])
        self.assertEqual(Alert.objects.filter(event="host.started", level="info").count(), 1)

    def test_what_starts_a_shutdown(self):
        now = timezone.now()
        for since, status, runtime, lost, due in ((None, "OL", 60, None, False), (1, "OB", 3600, None, False), (6, "OB", 3600, None, True), (1, "OB LB", 3600, None, True),
                                                  (1, "OB", 500, None, True), (1, "OB", None, None, False), (2, "OB", 3600, 4, True), (2, "OB", 3600, 1, False)):
            ups = Ups(after=5, left=10, status=status, runtime=runtime, battery_since=since and now - timedelta(minutes=since), lost_since=lost and now - timedelta(minutes=lost))
            self.assertEqual(watch.due(ups, now), due, (since, status, runtime, lost))

    def test_two_supplies_must_both_fail(self):
        other = Ups.objects.create(name="other", server="b", unit="b")
        other.hosts.add(self.host)
        with patch("power.nut.variables", side_effect=lambda server, _port, _unit: self.values if server == "nas" else {"ups.status": "OL"}):
            self.battery(6)
            self.assertIsNone(self.step())
        self.assertTrue(watch.mains(self.host))

    def test_a_vm_that_hangs_does_not_hold_the_rest(self):
        self.libvirt.stuck = {"web"}
        self.battery(6)
        row = self.step()
        self.assertEqual(self.libvirt.asked, ["-extra", "-web", "-db", "-dc"])
        self.assertIn("web: it had not shut down after 120 seconds", words(row.problems))

    def test_mains_back_while_stopping(self):
        self.battery(6)
        down = Host.dom

        def dom(host, name):
            found = down(host, name)
            shutdown = found.shutdown

            def last():
                shutdown()
                Ups.objects.update(battery_since=None, mains_since=timezone.now() - timedelta(minutes=5))
            found.shutdown = last
            return found
        with patch.object(Host, "dom", dom), patch("power.watch.read"):
            self.step()
        self.assertEqual(self.libvirt.asked, ["-extra", "+extra"])

    def test_the_host_is_powered_off_and_waited_for(self):
        Ups.objects.update(power_off=True)
        self.battery(6)
        with patch("power.order.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
            row = self.step()
        self.assertIn(b"systemctl --no-block poweroff", run.call_args.kwargs["input"])
        self.assertTrue(row.off)
        self.values["ups.status"] = "OL"
        self.step()
        Ups.objects.update(mains_since=timezone.now() - timedelta(minutes=3))
        self.libvirt.asked.clear()
        self.assertEqual(self.step().phase, "waiting")  # it answers, but goes down
        self.answers = False
        self.assertEqual(self.step().phase, "waiting")
        self.answers, self.libvirt.up = True, 20
        HostPower.objects.update(since=timezone.now() - timedelta(minutes=10))
        self.assertEqual((self.step().phase, self.libvirt.asked[0]), ("", "+dc"))

    def test_a_host_that_cannot_be_powered_off(self):
        Ups.objects.update(power_off=True)
        self.battery(6)
        with patch("power.order.subprocess.run", return_value=SimpleNamespace(returncode=1)):
            row = self.step()
        self.assertFalse(row.off)
        self.assertIn("could not be powered off", words(row.problems))

    def test_a_restarted_host_gets_what_ran_before(self):
        order.note(self.host)
        row = HostPower.objects.get()
        self.assertEqual((row.uptime, row.running), (90000, ["u-db", "u-dc", "u-extra", "u-web"]))
        order.note(self.host)  # it still runs
        self.assertEqual(HostPower.objects.get().phase, "")
        self.libvirt.vms.update(db=False, web=False, dc=False, extra=False)
        self.libvirt.up, self.libvirt.broken = 60, {"db": 2, "web": 1000}  # storage that comes up late, and one that never does
        order.note(self.host)
        self.step()
        self.assertEqual((self.libvirt.asked, HostPower.objects.get().phase), (["+dc", "+db"], ""))
        self.assertIn("web: no storage", words(Alert.objects.get(event="host.started", level="warning").text))

    def test_a_vm_shut_down_while_the_host_was_away_stays_off(self):
        order.note(self.host)
        self.libvirt.vms["db"] = False
        order.note(self.host)
        self.assertEqual(HostPower.objects.get().phase, "")


    def test_a_restart_is_noticed_between_two_readings(self):
        order.note(self.host)
        with patch("power.order.threading.Thread") as thread:
            order.look_again()
            thread.call_args.kwargs["target"]()
        order._looks.clear()
        self.assertEqual(HostPower.objects.get().phase, "")
        self.libvirt.vms.update(db=False, web=False, dc=False, extra=False)
        self.libvirt.up = 60
        with patch("power.order.threading.Thread") as thread:  # a test's database is of its own thread
            order.look_again()
            thread.call_args.kwargs["target"]()
        order._looks.clear()
        self.assertEqual((HostPower.objects.get().phase, HostPower.objects.get().vms), ("starting", ["u-db", "u-dc", "u-web"]))

    def test_vms_that_stopped_just_before_a_restart_start_again(self):
        from operations.claims import instance_key
        from operations.models import Operation

        order.note(self.host)
        self.libvirt.vms.update(db=False, web=False)  # the host shuts them down in good order
        order.note(self.host)
        self.assertEqual(set(HostPower.objects.get().stopped), {"u-db", "u-web"})
        Operation.objects.create(kind="instance.shutdown", resource=instance_key("u-web"), state=Operation.SUCCEEDED)  # somebody wanted this one off
        self.libvirt.vms["dc"], self.libvirt.up = False, 60
        order.note(self.host)
        self.assertEqual(HostPower.objects.get().vms, ["u-db", "u-dc"])

    def test_a_power_cut_on_paper(self):
        Ups.objects.filter(pk=self.ups.pk).update(power_off=True)
        found = self.client_of_boss().get(reverse("power:practice", args=[self.ups.pk]))
        host = found.context["hosts"][0]
        self.assertEqual([[vm.name for vm in step["vms"]] for step in host.steps], [["extra"], ["web"], ["db"], ["dc"]])
        # 60 minutes of battery; after 5 of them they shut down: four steps of two minutes each, and the host
        self.assertEqual([found.context[key] for key in ("starts", "left", "most")], [300, 3300, 600])
        self.values["battery.runtime"] = "600"  # it begins at once then, with ten minutes left
        self.assertContains(self.client.get(reverse("power:practice", args=[self.ups.pk])), "only just")
        self.assertEqual(self.libvirt.asked, [])

    def client_of_boss(self):
        self.client.force_login(User.objects.create_superuser("boss"))
        return self.client

    def test_a_host_in_maintenance_is_left_alone(self):
        order.note(self.host)
        self.host.maintenance_since = timezone.now()
        self.libvirt.vms.update(db=False)
        self.libvirt.up = 60
        order.note(self.host)
        self.assertEqual(HostPower.objects.get().phase, "")

    def test_a_silent_server(self):
        self.values = None
        self.step()
        Ups.objects.update(lost_since=timezone.now() - timedelta(minutes=11))
        self.step()
        self.step()
        self.assertEqual(Alert.objects.filter(event="ups.lost").count(), 1)
        self.values = {"ups.status": "OL"}
        self.step()
        self.assertEqual(Alert.objects.filter(event="ups.lost", resolved=True).count(), 1)
        self.assertEqual(self.libvirt.asked, [])

    def test_the_pages(self):
        self.client.force_login(User.objects.create_user("plain"))
        for name in ("power:index", "power:add"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403)
        self.client.force_login(User.objects.create_superuser("boss"))
        page = self.client.get(reverse("power:index"))
        self.assertContains(page, "rack")
        form = {"name": "two", "server": "nas", "port": 3493, "unit": "ups", "enabled": "on", "hosts": [self.host.pk], "after": 0, "left": 0, "guest": 60}
        self.assertContains(self.client.post(reverse("power:add"), form), "Choose when to shut down")
        self.assertContains(self.client.post(reverse("power:add"), {**form, "server": "a b"}), "Enter a host name")
        self.assertRedirects(self.client.post(reverse("power:add"), {**form, "left": 5}), reverse("power:index"))
        self.assertEqual(Ups.objects.get(name="two").charge, 100)
        first = StartOrder.objects.get(instance=self.vms["dc"])
        gone = StartOrder.objects.get(instance=self.vms["off"])
        self.client.post(reverse("power:order"), {f"place-{first.pk}": 7, f"wait-{first.pk}": 90, f"remove-{gone.pk}": "on", "vm": [self.vms["extra"].pk]})
        self.assertEqual(sorted(StartOrder.objects.values_list("instance__name", "place", "wait")), [("db", 2, 0), ("dc", 7, 90), ("extra", 8, 30), ("web", 3, 0)])
        self.assertEqual(self.client.post(reverse("power:order"), {f"place-{first.pk}": 0}).status_code, 400)
        Ups.objects.filter(name="two").delete()
        self.battery(6)
        row = self.step()
        self.assertContains(self.client.get(reverse("power:index")), "its VMs are off until mains power")
        self.client.post(reverse("power:act", args=[row.pk]), {"action": "forget"})
        self.assertEqual(HostPower.objects.get().phase, "")

    def test_hosts_of_a_cluster_wait_for_lower_numbers(self):
        """The web server on one host starts after the database on the other, but not for ever when that one stays away."""
        Compute.objects.filter(pk=self.host.pk).update(cluster="Main", datacenter="S", customer="C")
        self.host.refresh_from_db()
        other = Compute.objects.create(name="kvm2", hostname="192.0.2.2", login="root", type=2, cluster="Main", datacenter="S", customer="C")
        base = Instance.objects.create(compute=other, name="base", uuid="u-base")
        StartOrder.objects.create(instance=base, place=2, wait=0)
        row = HostPower.objects.create(compute=self.host, phase="starting", vms=["u-dc", "u-web"], since=timezone.now())
        there = HostPower.objects.create(compute=other, phase="starting", vms=["u-base"], since=timezone.now())
        self.libvirt.vms.update(dc=False, web=False)
        order.start(row)
        self.assertEqual((self.libvirt.asked, self.clock >= StartOrder.AGENT_WAIT), (["+dc", "+web"], True))
        self.libvirt.vms.update(dc=False, web=False)
        self.libvirt.asked.clear()
        HostPower.objects.filter(pk=row.pk).update(phase="starting", vms=["u-dc", "u-web"])
        row.refresh_from_db()
        begun = self.clock

        def sleep(seconds):
            self.clock += seconds
            if self.clock - begun > 30:
                HostPower.objects.filter(pk=there.pk).update(vms=[])
        with patch("power.order.time.sleep", side_effect=sleep):
            order.start(row)
        self.assertEqual((self.libvirt.asked, self.clock - begun < 60), (["+dc", "+web"], True))

    def test_a_number_turns_autostart_off_and_back(self):
        asked = []
        proxy = SimpleNamespace(set_autostart=lambda on: asked.append(on), get_autostart=lambda: 1)
        HostPower.objects.create(compute=self.host, autostart=["u-db", "u-extra"])
        self.client.force_login(User.objects.create_superuser("boss"))
        with patch.object(Instance, "proxy", proxy):
            self.client.post(reverse("power:order"), {"vm": [self.vms["extra"].pk]})
            self.assertEqual((asked, HostPower.objects.get().autostart), ([0, 0], []))
            self.assertEqual(sorted(StartOrder.objects.filter(autostart=True).values_list("instance__name", flat=True)), ["db", "extra"])
            row = StartOrder.objects.get(instance=self.vms["db"])
            self.client.post(reverse("power:order"), {f"remove-{row.pk}": "on", f"back-{row.pk}": "on"})
            self.assertEqual((asked[2:], HostPower.objects.get().autostart), ([1], ["u-db"]))
            self.client.post(reverse("instances:set_autostart", args=[self.vms["web"].pk]))
        self.assertEqual(asked[3:], [])  # it has a number
