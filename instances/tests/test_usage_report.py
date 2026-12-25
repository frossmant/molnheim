"""What the VMs were given, day by day, and what it costs."""
from datetime import date, datetime, timedelta
from decimal import Decimal

from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMessage
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes.models import Compute
from instances import usage_report
from instances.models import Instance, SavedConfig, UsageDay, UsagePrice, VMSample
from logs.models import Logs
from vmbackups.models import Backup, BackupTarget

GIB = 2**30


class UsageTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("boss"))
        self.host = Compute.objects.create(name="h1", hostname="h1", login="u", type=2, customer="Acme", datacenter="S", cluster="A")
        self.vm = Instance.objects.create(compute=self.host, name="web", uuid="u1")
        SavedConfig.objects.create(instance=self.vm, digest="x", xml="<domain><memory unit='KiB'>8388608</memory><vcpu>4</vcpu></domain>")
        self.day = timezone.localdate() - timedelta(days=1)

    def test_a_day_is_written_and_stays_when_the_vm_goes(self):
        noon = timezone.make_aware(datetime.combine(self.day, datetime.min.time())) + timedelta(hours=12)
        for minutes, cpu in ((0, 5), (5, 5), (65, 5), (130, None)):
            VMSample.objects.create(instance=self.vm, at=noon + timedelta(minutes=minutes), cpu=cpu, disk_bytes=10 * GIB)
        target = BackupTarget.objects.create(name="nas")
        for uuid, name, size in (("u1", "web", 3), ("u1", "web", 4), ("gone", "old", 5)):
            row = Backup.objects.create(target=target, vm_uuid=uuid, vm_name=name, compute_name="h1", state=Backup.READY, size=size * GIB)
            Backup.objects.filter(pk=row.pk).update(created_at=noon)
        for _twice in range(2):
            usage_report.record(self.day)
        self.vm.delete()
        web, old = UsageDay.objects.get(uuid="u1"), UsageDay.objects.get(uuid="gone")
        self.assertEqual((web.customer, web.vcpus, web.memory, web.disk, web.backup, web.hours), ("Acme", 4, 8192, 10 * GIB, 7 * GIB, 2))
        self.assertEqual((old.name, old.vcpus, old.backup), ("old", 0, 5 * GIB))

    def test_the_first_time_the_last_days_are_written_too(self):
        usage_report._next = 0
        self.addCleanup(setattr, usage_report, "_next", 0)
        usage_report.run()
        self.assertEqual(UsageDay.objects.filter(uuid="u1").count(), 31)
        UsageDay.objects.update(vcpus=9)
        usage_report.run()  # not again so soon
        usage_report._next = 0
        usage_report.run()
        self.assertEqual(sorted(set(UsageDay.objects.values_list("day", "vcpus")))[-1], (timezone.localdate(), 4))
        self.assertEqual(UsageDay.objects.filter(vcpus=9).count(), 30)

    def month(self):
        for number in range(1, 32):
            UsageDay.objects.create(day=date(2026, 1, number), uuid="u1", name="web", customer="Acme", vcpus=4, memory=8192, disk=100 * GIB, backup=50 * GIB, hours=12)
        UsageDay.objects.create(day=date(2026, 1, 31), uuid="u2", name="=new", customer="", vcpus=2, memory=1024, hours=24)
        UsagePrice.objects.create(pk=1, currency="SEK", vcpus=100, memory=10, disk=1, backup=Decimal("0.5"))

    def test_a_month_costs_its_days(self):
        self.month()
        page = self.client.get(reverse("usage_report"), {"month": "2026-01"})
        acme, other = page.context["rows"]
        self.assertEqual((acme["customer"], acme["vms"], acme["mean"]["vcpus"], round(acme["cost"]["sum"], 2)), ("Acme", 1, 4, Decimal(400 + 80 + 100 + 25)))
        self.assertEqual(round(other["cost"]["sum"], 2), round(Decimal(210) / 31, 2))
        self.assertContains(page, "605.00")
        UsagePrice.objects.update(running_only=True)
        page = self.client.get(reverse("usage_report"), {"month": "2026-01", "organization": "Acme"})
        self.assertEqual(round(page.context["rows"][0]["cost"]["sum"], 2), Decimal(200 + 40 + 100 + 25))
        self.assertEqual(page.context["rows"][0]["hours"], 372)
        text = self.client.get(reverse("usage_csv"), {"month": "2026-01"}).content.decode()
        self.assertEqual(len(text.splitlines()), 3)
        self.assertIn("'=new", text)
        self.assertIn("Total (SEK)", text)

    def test_the_months(self):
        self.month()
        for text in ("2026-13", "x", "9999-01", ""):
            self.assertEqual(usage_report.month_of(text), timezone.localdate().replace(day=1))
        page = self.client.get(reverse("usage_report"), {"month": "2026-01"})
        self.assertIsNone(page.context["before"])
        self.assertIn("month=2026-02", page.context["after"])
        self.assertContains(self.client.get(reverse("usage_report"), {"month": "2026-02"}), "Nothing was counted")

    def test_the_prices(self):
        url, data = reverse("usage_report"), {"currency": "EUR", "vcpus": "12.5", "memory": "2", "disk": "0.1", "backup": "0"}
        self.client.post(url, data)
        self.assertEqual((UsagePrice.objects.get().vcpus, UsagePrice.objects.count()), (Decimal("12.5"), 1))
        self.assertTrue(Logs.objects.filter(message__contains="prices: currency EUR").exists())
        self.assertContains(self.client.post(url, {**data, "disk": "-1"}), "A price is not negative")
        self.assertEqual(UsagePrice.objects.get().disk, Decimal("0.1"))
        self.client.force_login(User.objects.create_user("plain"))
        for name in ("usage_report", "usage_csv"):
            self.assertNotEqual(self.client.get(reverse(name)).status_code, 200)

    def test_last_months_report_is_mailed_once(self):
        first = usage_report._month_before(timezone.localdate())
        UsageDay.objects.create(day=first, uuid="u1", name="web", customer="Acme", vcpus=4, memory=8192, disk=100 * GIB, hours=24)
        url = reverse("usage_report")
        self.client.post(url, {"mail": "save", "mail_to": "a@example.com, b@example.com"})
        usage_report.send_due(timezone.localdate())
        self.assertEqual(mail.outbox, [])  # the first is of the month it was set up in
        self.client.post(url, {"mail": "save", "mail_to": "not an address"})
        UsagePrice.objects.update(mailed=usage_report._month_before(first))
        with patch.object(EmailMessage, "send", side_effect=ConnectionRefusedError()), self.assertLogs("instances.usage_report", "WARNING"):
            usage_report.send_due(timezone.localdate())
        self.assertContains(self.client.get(url), "Nothing listens on this port")
        for _twice in range(2):
            usage_report.send_due(timezone.localdate())
        (sent,) = mail.outbox
        self.assertEqual((sent.to, UsagePrice.objects.get().mail_error), (["a@example.com", "b@example.com"], ""))
        self.assertIn("Acme: 1 VM, 4.0 vCPU, 8.0 GiB memory", sent.body)
        name, content, _kind = sent.attachments[0]
        self.assertEqual(name, f"usage-{first:%Y-%m}.csv")
        self.assertIn("web", content if isinstance(content, str) else content.decode())
        self.client.post(url + f"?month={first:%Y-%m}", {"mail": "now", "mail_to": "c@example.com"})
        self.assertEqual(mail.outbox[-1].to, ["c@example.com"])
        self.assertEqual(UsagePrice.objects.get().mail_to, "a@example.com, b@example.com")

    def test_the_api(self):
        self.month()
        data = self.client.get("/api/v1/usage/", {"month": "2026-01", "organization": "Acme"}).json()
        self.assertEqual((data["month"], data["days_counted"], data["currency"], data["prices"]["vcpus"]), ("2026-01", 31, "SEK", 100.0))
        (vm,) = data["vms"]
        self.assertEqual((vm["name"], vm["hours_running"], vm["memory_gib"], vm["cost"]["sum"]), ("web", 372, 8.0, 605.0))
        self.assertEqual(self.client.get("/api/v1/usage/", {"month": "January"}).status_code, 400)
        self.client.force_login(User.objects.create_user("plain"))
        self.assertEqual(self.client.get("/api/v1/usage/").status_code, 403)
