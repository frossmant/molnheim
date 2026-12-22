# Modified for Molnheim.
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from molnheim.data_lock import lock
from operations.worker import Worker


class Command(BaseCommand):
    help = "Run the job worker (one per installation)."

    def handle(self, *args, **options):
        fd = lock(settings.BASE_DIR / "data")
        try:
            if Worker().run() != 0:
                raise CommandError("Another worker runs on this host")
        finally:
            os.close(fd)
