"""Stored passwords are encrypted, stay readable with an earlier key, and are not lost with a wrong one."""
from django.db import connection
from django.test import TestCase, override_settings

from django.contrib.auth import get_user_model
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django_otp.oath import TOTP
from django_otp.plugins.otp_totp.models import TOTPDevice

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

    def test_the_key_of_a_one_time_code(self):
        def code(key):
            return TOTP(bytes.fromhex(key)).token()

        plain = "0123456789abcdef0123456789abcdef01234567"
        user = get_user_model().objects.create_user("ann")
        TOTPDevice.objects.create(user=user, name="panel", key=plain)
        stored, = raw("otp_totp_totpdevice", "key")
        self.assertTrue(stored.startswith(sealed.SHORT) and len(stored) <= 80)
        self.assertNotIn(plain[:8], stored)
        self.assertEqual(TOTPDevice.objects.get().bin_key.hex(), plain)
        self.assertTrue(TOTPDevice.objects.get().verify_token(code(plain)))
        self.assertEqual(raw("otp_totp_totpdevice", "key"), [stored])  # saved again, not encrypted twice
        with override_settings(PASSWORD_KEY="own"):
            sealed.reseal()
            after, = raw("otp_totp_totpdevice", "key")
            self.assertNotEqual(after, stored)
            self.assertEqual(TOTPDevice.objects.get().bin_key.hex(), plain)
            sealed.reseal()
            self.assertEqual(raw("otp_totp_totpdevice", "key"), [after])
            self.assertTrue(sealed.opens(after, "own"))
        self.assertFalse(sealed.opens(after, "first"))
        TOTPDevice.objects.update(last_t=-1, throttling_failure_count=0)
        with self.assertLogs("molnheim.sealed", "ERROR"):
            self.assertEqual(sealed.unreadable(), 2)  # and the BMC's password
            self.assertFalse(TOTPDevice.objects.get().verify_token(code(plain)))  # no error either: a recovery code is asked for
        TOTPDevice.objects.update(key=plain)  # of a version before
        sealed.reseal()
        self.assertTrue(raw("otp_totp_totpdevice", "key")[0].startswith(sealed.SHORT))


class CodeKeyMigrationTests(TransactionTestCase):
    def test_keys_are_encrypted_and_back(self):
        plain = "0123456789abcdef0123456789abcdef01234567"
        TOTPDevice.objects.create(user=get_user_model().objects.create_user("ann"), name="panel")
        TOTPDevice.objects.update(key=plain)
        before, after = [("accounts", "0027_two_factor_and_push")], [("accounts", "0028_sealed_code_keys")]
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(after))
        MigrationExecutor(connection).migrate(before)
        self.assertEqual(raw("otp_totp_totpdevice", "key"), [plain])
        MigrationExecutor(connection).migrate(after)
        self.assertTrue(raw("otp_totp_totpdevice", "key")[0].startswith(sealed.SHORT))
        MigrationExecutor(connection).migrate(before)
        self.assertEqual(raw("otp_totp_totpdevice", "key"), [plain])
