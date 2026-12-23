from functools import wraps
from django.core.exceptions import PermissionDenied


def superuser_only(function):
    @wraps(function)
    def _inner(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return function(request, *args, **kwargs)

    return _inner


def needs(codename):
    """For users with the permission accounts.codename (accounts.rights.CATALOG), superusers too."""
    def decorator(function):
        @wraps(function)
        def _inner(request, *args, **kwargs):
            if not request.user.has_perm(f"accounts.{codename}"):
                raise PermissionDenied
            return function(request, *args, **kwargs)

        return _inner

    return decorator
