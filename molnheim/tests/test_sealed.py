"""Stored passwords are encrypted, stay readable with an earlier key, and are not lost with a wrong one."""
from django.db import connection
from django.test import TestCase, override_settings

from computes.models import Compute
from molnheim import sealed
from operations.models import NotifyTarget


def raw(table, column):
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {column} FROM {table}")
        return [row[0] for row in cursor.fetchall()]


@override_settings(SECRET_KEY="first", PASSWORD_KEY="")
class SealedTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2, bmc_password="s3cret")

    def test_the_database_has_no_password(self):
        stored, = raw("computes_compute", "bmc_password")
        self.assertTrue(stored.startswith(sealed.MARK))
        self.assertNotIn("s3cret", stored)
        host = Compute.objects.get()
        self.assertEqual((host.bmc_password, host.bmc_login), ("s3cret", ""))
        self.assertEqual(Compute.objects.values_list("bmc_password", flat=True).get(), "s3cret")
        Compute.objects.update(bmc_password="other")
        self.assertEqual(Compute.objects.get().bmc_password, "other")

    def test_a_target_s_settings(self):
        NotifyTarget.objects.create(name="x", kind="webhook", config={"url": "https://example.com/", "secret": "tok"})
        self.assertNotIn("tok", raw("operations_notifytarget", "config")[0])
        self.assertEqual(NotifyTarget.objects.get().config["secret"], "tok")

    def test_another_key(self):
        with override_settings(PASSWORD_KEY="own"):
            self.assertEqual(Compute.objects.get().bmc_password, "s3cret")
            before, = raw("computes_compute", "bmc_password")
            sealed.reseal()
            after, = raw("computes_compute", "bmc_password")
            self.assertNotEqual(before, after)
            sealed.reseal()
            self.assertEqual(raw("computes_compute", "bmc_password"), [after])
        with self.assertLogs("molnheim.sealed", "ERROR"):
            self.assertEqual(sealed.unreadable(), 1)
            host = Compute.objects.get()
            self.assertEqual(host.bmc_password, "")
            host.details = "x"
            host.save()  # what cannot be read is not lost
            sealed.reseal()
        with override_settings(PASSWORD_KEY="own"):
            self.assertEqual(Compute.objects.get().bmc_password, "s3cret")

    def test_what_was_stored_before(self):
        sealed.store(Compute, Compute._meta.get_field("bmc_password"), self.host.pk, "plain")
        self.assertEqual(Compute.objects.get().bmc_password, "plain")
        sealed.reseal()
        self.assertTrue(raw("computes_compute", "bmc_password")[0].startswith(sealed.MARK))
        self.assertEqual(Compute.objects.get().bmc_password, "plain")
