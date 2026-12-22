"""Check Docker worker settings."""

from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

BASE = Path(settings.BASE_DIR)


class WorkerInstallTestCase(SimpleTestCase):
    def test_docker(self):
        conf = (BASE / "conf/docker/supervisord.conf").read_text()
        worker = conf[conf.index("[program:worker]"):].split("\n\n")[0]
        for text in ("user=www-data", "manage.py run_worker",
                     'MOLNHEIM_LOG_FILE="/srv/molnheim/runtime-logs/molnheim-worker.log"', "stopwaitsecs=80"):
            self.assertIn(text, worker)
        # a stop signals every program at once: the worker's drain is not behind the others' stops
        self.assertRegex(conf, r"programs=.*\bworker\b")
        compose = (BASE / "docker-compose.yml").read_text()
        self.assertRegex(compose, r"stop_grace_period:\s*9\ds")
        # the worker's host identity lives in the config volume, not in a fixed hostname
        self.assertIn("molnheim-config}:/srv/molnheim/config", compose)
        self.assertNotIn("hostname:", compose)
