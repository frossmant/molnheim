"""Run by rehearse-update.sh in a container of the new version, on a copy of the panel's data and without a network: whether what the panel had is
still there and readable, and whether its pages open. python conf/docker/rehearse.py HOSTS VMS USERS"""
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "molnheim.settings")

# those that open without a host: none is reached here
PAGES = ("index", "instances:index", "inventory", "computes", "activity", "operations:jobs", "vmbackups:index", "vmbackups:panel", "vmbackups:targets", "vmbackups:policies",
         "notify:targets", "appsettings", "admin:health", "admin:user_list", "admin:group_list", "admin:logs", "admin:tag_list", "accounts:profile", "instances:flavors")


def look(expected):
    """What is wrong, a line each; it prints what is good."""
    from django.contrib.auth.models import User
    from django.test import Client
    from django.urls import reverse

    from computes.models import Compute
    from instances.models import Instance
    from molnheim import sealed

    wrong, found = [], [model.objects.count() for model in (Compute, Instance, User)]
    for name, had, has in zip(("hosts", "virtual machines", "users"), expected, found):
        # a VM or user may have been added or deleted between the copy and the count
        (print if abs(had - has) <= 1 else wrong.append)(f"{has} {name}, {had} before")
    if lost := sealed.unreadable():
        wrong.append(f"{lost} stored passwords cannot be read: is MOLNHEIM_PASSWORD_KEY or the secret key another one?")
    boss = User.objects.filter(is_superuser=True, is_active=True).order_by("pk").first()
    if boss is None:
        return [*wrong, "no superuser can sign in"]
    client = Client(raise_request_exception=False, HTTP_HOST="localhost", HTTP_X_FORWARDED_PROTO="https")
    client.force_login(boss, backend="django.contrib.auth.backends.ModelBackend")
    opened = 0
    for name in PAGES:
        status = client.get(reverse(name)).status_code
        if status == 200:
            opened += 1
        elif status == 302:  # a password to change, a one-time code to set up: the panel asks for it as before
            opened += 1
        else:
            wrong.append(f"the page {reverse(name)} answers {status}")
    print(f"{opened} of {len(PAGES)} pages open")
    return wrong


if __name__ == "__main__":
    import django

    django.setup()
    logging.disable(logging.WARNING)  # what cannot be reached from here; an error is shown
    problems = look([int(number) for number in sys.argv[1:4]])
    print(*("Wrong: " + line for line in problems), sep="\n", end="\n" if problems else "")
    sys.exit(1 if problems else 0)
