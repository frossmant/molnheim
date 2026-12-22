from pathlib import Path

from django.core.management.base import BaseCommand

from appsettings.integrity import verify


class Command(BaseCommand):
    help = "Check all files in a daily backup against its SHA-256 manifest."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("directory", type=Path)

    def handle(self, directory, **options):
        verify(directory)
        self.stdout.write("Backup checksums OK")
