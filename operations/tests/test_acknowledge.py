"""A failed job is acknowledged: it stays failed, but no user's red count has it any more."""

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from operations.models import Operation
from operations.templatetags.operations import nav_job_counts
from operations.utils import say


class AcknowledgeTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.root, self.other_root = users.create_superuser("ak-root"), users.create_superuser("ak-other")
        self.alice, self.bob = users.create_user("ak-alice"), users.create_user("ak-bob")
        self.client.force_login(self.root)

    def job(self, state=Operation.FAILED, user=None, **kwargs):
        user = user or self.alice
        return Operation.objects.create(kind="instance.clone", user=user, username=user.username, state=state,
                                        resource="instance:x", resource_label="host/vm", submission_key=str(Operation.objects.count()), **kwargs)

    def failed(self, *users):
        return [nav_job_counts(user)["failed"] for user in users]

    def test_one_acknowledged_is_counted_for_nobody_and_stays_failed(self):
        parent = self.job()
        self.job(parent=parent)  # as a balance and its migrations
        self.job()
        self.assertEqual(self.failed(self.root, self.other_root, self.alice), [3, 3, 3])
        page = self.client.get(reverse("operations:job", args=[parent.pk]))
        self.assertContains(page, reverse("operations:acknowledge", args=[parent.pk]))
        self.client.post(reverse("operations:acknowledge", args=[parent.pk]))
        self.assertEqual(self.failed(self.root, self.other_root, self.alice), [1, 1, 1])
        parent.refresh_from_db()
        self.assertEqual((parent.state, parent.resolved_by), (Operation.FAILED, self.root))
        page = self.client.get(reverse("operations:job", args=[parent.pk]))
        self.assertContains(page, "Acknowledged by ak-root")
        self.assertNotContains(page, reverse("operations:acknowledge", args=[parent.pk]))

    def test_all_are_those_the_user_sees_and_an_uncertain_job_is_not_one(self):
        mine, theirs, unsure = self.job(), self.job(user=self.bob), self.job(state=Operation.UNCERTAIN)
        alice = Client()
        alice.force_login(self.alice)
        self.assertEqual(alice.post(reverse("operations:acknowledge", args=[theirs.pk])).status_code, 404)
        self.assertContains(alice.get(reverse("operations:jobs"), {"tab": "failed"}), reverse("operations:acknowledge_all"))
        alice.post(reverse("operations:acknowledge_all"))
        self.assertEqual({op.pk for op in Operation.objects.filter(resolution="acknowledged")}, {mine.pk})
        self.client.post(reverse("operations:acknowledge_all"))
        self.assertEqual(self.failed(self.root, self.bob), [0, 0])
        unsure.refresh_from_db()
        self.assertEqual((unsure.state, unsure.resolution), (Operation.UNCERTAIN, ""))
        self.assertNotContains(self.client.get(reverse("operations:jobs"), {"tab": "failed"}), reverse("operations:acknowledge_all"))

    def test_the_whole_error_is_shown(self):
        error = "Destination host emulator is different. " * 6
        Operation.objects.filter(pk=self.job().pk).update(error=say(error.strip()))
        self.assertContains(self.client.get(reverse("operations:jobs")), error.strip())
