from django.db import migrations

from molnheim import sealed


def change(turn):
    def every(apps, schema_editor):
        devices = apps.get_model("otp_totp", "TOTPDevice").objects
        for pk, stored in devices.values_list("pk", "key"):
            new = turn(stored)
            if new is not None and new != stored:
                devices.filter(pk=pk).update(key=new)
    return every


class Migration(migrations.Migration):
    dependencies = [("accounts", "0027_two_factor_and_push"), ("otp_totp", "0003_add_timestamps")]
    operations = [migrations.RunPython(change(sealed.seal_key), change(sealed.unseal_key))]
