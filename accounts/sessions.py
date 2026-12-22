from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.utils import timezone


def end_sessions(user, keep=None):
    """Also revoke LDAP sessions, which can survive a password change."""
    sessions = Session.objects.filter(expire_date__gt=timezone.now()).exclude(session_key=keep)
    for session in sessions.iterator(chunk_size=200):
        if session.get_decoded().get(SESSION_KEY) == str(user.pk):
            session.delete()
