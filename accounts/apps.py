# Modified for Molnheim.
import os

from django.apps import AppConfig
from django.db.models.signals import post_migrate
from django.db import transaction


def admin_password_path():
    from django.conf import settings

    return os.path.join(str(settings.BASE_DIR), "config", "admin_password")


def _migrated(state_apps, model, field=None):
    """post_migrate follows every migrate, also targeted ones and rollbacks:
    act only once the post-migration state has the model (and field)."""
    if state_apps is None:
        return False
    try:
        fields = state_apps.get_model(model)._meta.get_fields()
    except LookupError:
        return False
    return field is None or any(f.name == field for f in fields)


def grant_change_password(sender, instance, created, raw=False, **kwargs):
    """New users may change their own password unless an admin takes the
    permission away; the user form saves its own choice after this."""
    if not created or raw:
        return
    from django.contrib.auth.models import Permission

    permission = Permission.objects.filter(content_type__app_label="accounts", codename="change_password").first()
    if permission is not None:  # created by post_migrate on a fresh database
        instance.user_permissions.add(permission)


def sync_group_permissions(groups):
    """Each group's own permissions, which has_perm() and LDAP's group permissions read, are those of
    its roles; not the VM permissions of a group with an inventory, which count only there (accounts.rights)."""
    from django.contrib.auth.models import Group, Permission

    for group in Group.objects.filter(pk__in=groups).select_related("inventory"):
        permissions = Permission.objects.filter(role__groups=group).distinct()
        if hasattr(group, "inventory"):
            permissions = permissions.exclude(content_type__app_label="instances")
        group.permissions.set(permissions)


def inventory_changed(sender, instance, **kwargs):
    sync_group_permissions([instance.group_id])


def role_changed(sender, instance, action, reverse, pk_set, raw=False, **kwargs):
    """A role's permissions or groups changed (Role.permissions, Role.groups), from either end."""
    if action not in ("post_add", "post_remove", "pre_clear", "post_clear"):
        return
    from .models import Role

    groups_changed = sender is Role.groups.through
    if action == "pre_clear":  # afterwards nothing tells which groups the role had
        instance._groups_cleared = list(instance.groups.values_list("pk", flat=True)) if groups_changed and not reverse else []
        return
    if groups_changed and reverse:  # group.roles
        groups = [instance.pk]
    elif reverse:  # permission.role_set
        groups = list(Role.groups.through.objects.values_list("group_id", flat=True))
    elif groups_changed:
        groups = pk_set or instance.__dict__.pop("_groups_cleared", [])
    else:
        groups = list(instance.groups.values_list("pk", flat=True))
    sync_group_permissions(groups)


def role_deleting(sender, instance, **kwargs):
    instance._groups_left = list(instance.groups.values_list("pk", flat=True))


def role_deleted(sender, instance, **kwargs):
    sync_group_permissions(instance._groups_left)


def _store_generated_password(password, *, setup=False):
    """
    Write the generated admin password to config/admin_password (mode 0600)
    instead of printing it, so it does not end up in install logs or
    `docker logs`. Abort provisioning if private storage fails.
    """
    path = admin_password_path()
    if setup:
        path = os.path.join(os.path.dirname(path), "setup_token")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Never write through a pre-existing file or symlink (this runs as
        # root in Docker, while config/ belongs to www-data).
        if os.path.lexists(path):
            os.unlink(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(password + "\n")
        print(f"\033[1m* \033[93mGenerated admin password written to {path}\033[0m")
    except OSError as err:
        raise RuntimeError(
            f"Cannot securely store the generated admin password at {path}. "
            "Fix the config directory permissions and run migrate again."
        ) from err


def create_admin(sender, **kwargs):
    """
    Create initial admin user
    """
    import os
    import secrets
    from django.contrib.auth.models import User

    from accounts.models import UserAttributes

    # Any real migrate run provisions while no user exists, so a run that
    # failed to store the password can simply be repeated. flush (used by
    # tests) sends plan=None.
    if kwargs.get("plan") is None:
        return
    state_apps = kwargs.get("apps")
    if not (_migrated(state_apps, "auth.User") and _migrated(state_apps, "accounts.UserAttributes", "must_change_password")):
        return
    if User.objects.exists():
        return

    admin_user = os.environ.get("ADMIN_USERNAME", "admin")
    admin_pass = os.environ.get("ADMIN_PASSWORD")
    generated_password = not admin_pass

    from django.conf import settings
    setup = generated_password and settings.FIRST_RUN_SETUP
    if generated_password:
        admin_pass = secrets.token_urlsafe(32 if setup else 16)
        _store_generated_password(admin_pass, setup=setup)

    print(f"\033[1m* \033[92mCreating default admin user '{admin_user}'\033[0m")
    with transaction.atomic():
        admin = User.objects.create_superuser(admin_user, None, admin_pass, is_active=not setup)
        UserAttributes.objects.create(
            user=admin,
            must_change_password=generated_password,
            max_instances=-1,
            max_cpus=-1,
            max_memory=-1,
            max_disk_size=-1,
        )


class AccountsConfig(AppConfig):
    name = "accounts"
    verbose_name = "Accounts"

    def ready(self):
        post_migrate.connect(create_admin, sender=self)
        from molnheim import sealed

        sealed.seal_code_keys()
        from django.conf import settings
        from django.db.models.signals import post_save

        post_save.connect(grant_change_password, sender=settings.AUTH_USER_MODEL)
        from django.db.models.signals import m2m_changed, post_delete, pre_delete

        from .models import GroupInventory, Role

        post_save.connect(inventory_changed, sender=GroupInventory)
        post_delete.connect(inventory_changed, sender=GroupInventory)
        m2m_changed.connect(role_changed, sender=Role.permissions.through)
        m2m_changed.connect(role_changed, sender=Role.groups.through)
        pre_delete.connect(role_deleting, sender=Role)
        post_delete.connect(role_deleted, sender=Role)
        from django.contrib.auth.signals import user_logged_in

        from .lockout import start_session

        user_logged_in.connect(start_session, dispatch_uid="accounts.session_length")
        from . import checks  # noqa: F401
