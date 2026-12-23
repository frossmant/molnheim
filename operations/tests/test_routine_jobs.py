"""The worker's every-minute tasks keep their last success only, and failures."""

from django.test import TestCase

from logs.models import Logs
from operations import jobs
from operations.models import Operation


class RoutineJobTests(TestCase):
    def test_a_success_replaces_the_earlier_ones_of_its_task_without_a_logs_row(self):
        with self.assertRaises(RuntimeError), jobs.system_run("Task", routine=True):
            raise RuntimeError("broken")
        for label in ("Task", "Task", "Other", "Task"):
            with jobs.system_run(label, routine=True) as last:
                pass
        with jobs.system_run("Task"):  # one that is not routine is kept, and logged
            pass
        rows = Operation.objects.filter(kind="panel.maintenance")
        self.assertEqual(rows.filter(state=Operation.FAILED).count(), 1)
        self.assertEqual(rows.filter(resource_label="Other").count(), 1)
        self.assertEqual(rows.filter(resource_label="Task", state=Operation.SUCCEEDED).count(), 2)
        self.assertTrue(rows.filter(pk=last.pk).exists())
        self.assertEqual(Logs.objects.count(), 2)
