import django.utils.translation
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0019_language"), ("auth", "0012_alter_user_first_name_max_length"),
                    ("instances", "0029_snapshot_warning"), ("computes", "0024_cluster_automation")]
    operations = [
        migrations.CreateModel(name="Role", fields=[
            ("id", models.BigAutoField(primary_key=True, serialize=False)),
            ("name", models.CharField(
                error_messages={"unique": django.utils.translation.gettext_lazy("There is a role with this name already")},
                max_length=150, unique=True, verbose_name="name")),
            ("groups", models.ManyToManyField(blank=True, related_name="roles", to="auth.group")),
            ("permissions", models.ManyToManyField(blank=True, to="auth.permission")),
        ]),
        migrations.CreateModel(name="GroupInventory", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("everything", models.BooleanField(default=False)),
            ("sites", models.JSONField(blank=True, default=list)),
            ("clusters", models.ManyToManyField(blank=True, related_name="+", to="computes.cluster")),
            ("vm_groups", models.JSONField(blank=True, default=list)),
            ("group", models.OneToOneField(on_delete=models.CASCADE, related_name="inventory", to="auth.group")),
            ("instances", models.ManyToManyField(blank=True, related_name="group_inventories", to="instances.instance")),
        ]),
        migrations.AlterModelOptions(name="permissionset", options={
            "managed": False, "default_permissions": (), "permissions": (
                ("change_password", "Can change password"),
                ("monitor_hosts", "Read host health and hardware history"),
                ("view_events", "Read system events"),
                ("download_diagnostics", "Download system diagnostics"),
                ("manage_settings", "Can change panel settings"),
                ("manage_users", "Can manage users"),
                ("read_logs", "Can read the audit log"),
                ("manage_tags", "Can manage tags"),
                ("manage_panel_backup", "Can manage panel backups"),
                ("view_health", "Can see system health"),
            )}),
        *[migrations.AddField("userinstance", flag, models.BooleanField(default=False))
          for flag in ("is_media", "is_snapshot", "is_backup", "is_clone")],
        # whoever has a VM has seen its details
        migrations.AddField("userinstance", "is_details", models.BooleanField(default=True)),
    ]
