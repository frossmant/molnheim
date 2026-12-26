from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.utils import timezone

from .models import ApiToken, ExternalIdentity, Passkey


def end_sessions(user, keep=None):
    """Also revoke LDAP sessions, which can survive a password change."""
    sessions = Session.objects.filter(expire_date__gt=timezone.now()).exclude(session_key=keep)
    for session in sessions.iterator(chunk_size=200):
        if session.get_decoded().get(SESSION_KEY) == str(user.pk):
            session.delete()


def forget_ways_in(user, linked):
    """What someone who took the account over may have added to come back without its password: API tokens and passkeys.
    linked: also the accounts of a single sign-on provider joined to it, for a user who can sign in with a password and join them again."""
    ApiToken.objects.filter(user=user).delete()
    Passkey.objects.filter(user=user).delete()
    if linked:
        ExternalIdentity.objects.filter(user=user).delete()
