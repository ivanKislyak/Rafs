import importlib
import smtplib
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core import mail
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User
from config.celery import app as celery_app
from feedback.models import Feedback
from feedback.tasks import resend_unsent_feedback, send_feedback_email
from notifications.models import Notification
from notifications.tasks import cleanup_read_notifications

SEND = "django.core.mail.EmailMessage.send"


class EagerCeleryMixin:
    """Run .delay() inline, so tests never touch the real broker or the live worker.

    task_eager_propagates stays False: with True, Celery raises its internal Retry instead of
    retrying. The final error is read with .get() on the eager result instead."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._celery_conf = (celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates)
        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = False

    @classmethod
    def tearDownClass(cls):
        celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = cls._celery_conf
        super().tearDownClass()


class FeedbackTaskTests(EagerCeleryMixin, TestCase):
    longMessage = False

    def setUp(self):
        self.feedback = Feedback.objects.create(email="guest@mail.test", message="The button does not work on iPhone")

    def test_01_retries_on_smtp_outage(self):
        """SMTP failed twice, the third attempt succeeded – one email, email_sent_at is set"""
        with mock.patch(SEND, side_effect=[smtplib.SMTPServerDisconnected("down"), ConnectionResetError("reset"), 1]) as send:
            send_feedback_email.delay(self.feedback.pk)
        self.assertEqual(send.call_count, 3,
                         f"Expected 3 send attempts, got {send.call_count}. SMTPServerDisconnected and "
                         "ConnectionResetError are OSError subclasses: check autoretry_for.")
        self.feedback.refresh_from_db()
        self.assertIsNotNone(self.feedback.email_sent_at, "The email was sent, but email_sent_at is empty.")

    def test_02_gives_up(self):
        """SMTP is down for good – at most 6 attempts (1 + 5 retries), no sent mark"""
        with mock.patch(SEND, side_effect=smtplib.SMTPConnectError(421, "busy")) as send:
            with self.assertRaises(smtplib.SMTPException):
                send_feedback_email.delay(self.feedback.pk).get()
        self.assertLessEqual(send.call_count, 6, f"{send.call_count} attempts: max_retries=5 is the ceiling.")
        self.assertGreaterEqual(send.call_count, 4, f"{send.call_count} attempts – there are almost no retries.")
        self.feedback.refresh_from_db()
        self.assertIsNone(self.feedback.email_sent_at,
                          "The email was not sent, but the record is marked as sent – the scheduled resend will never find it.")

    def test_03_bug_is_not_retried(self):
        """A bug in the code (not the network) is not retried"""
        with mock.patch(SEND, side_effect=ValueError("template bug")) as send:
            with self.assertRaises(ValueError):
                send_feedback_email.delay(self.feedback.pk).get()
        self.assertEqual(send.call_count, 1,
                         f"ValueError was retried {send.call_count - 1} time(s). A retry heals a network outage but only "
                         "multiplies a bug: do not use autoretry_for=(Exception,).")

    def test_04_backoff(self):
        """Pauses between retries grow (retry_backoff)"""
        self.assertTrue(getattr(send_feedback_email, "retry_backoff", False),
                        "Without retry_backoff all retries fire back to back while SMTP is still down.")
        self.assertEqual(getattr(send_feedback_email, "max_retries", None), 5)

    def test_05_idempotent(self):
        """The task ran twice – one email"""
        send_feedback_email.delay(self.feedback.pk)
        send_feedback_email.delay(self.feedback.pk)
        self.assertEqual(len(mail.outbox), 1,
                         f"{len(mail.outbox)} emails. Celery guarantees \"at least once\", not \"exactly once\": "
                         "the task must survive a repeat.")

    def test_06_deleted_record(self):
        """The record was deleted meanwhile – the task exits quietly"""
        pk = self.feedback.pk
        self.feedback.delete()
        send_feedback_email.delay(pk)
        self.assertEqual(len(mail.outbox), 0)

    def test_07_resend_unsent(self):
        """resend_unsent_feedback: only unsent records older than 10 minutes"""
        old_unsent = Feedback.objects.create(email="a@mail.test", message="Old unsent feedback")
        old_sent = Feedback.objects.create(email="b@mail.test", message="Old feedback, its email went out long ago",
                                           email_sent_at=timezone.now())
        long_ago = timezone.now() - timedelta(hours=1)
        Feedback.objects.filter(pk__in=[old_unsent.pk, old_sent.pk]).update(created_at=long_ago)
        queued = resend_unsent_feedback()
        self.assertEqual(queued, 1,
                         f"{queued} queued. Leave the fresh record alone: its first task may still be on the way.")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].reply_to, ["a@mail.test"])


class CleanupTests(TestCase):
    longMessage = False

    def setUp(self):
        self.user = User.objects.create_user(username="ivan", email="ivan@mail.test")

    def note(self, days_ago, is_read):
        n = Notification.objects.create(recipient=self.user, kind=Notification.Kind.FRAMES, amount=100, is_read=is_read)
        Notification.objects.filter(pk=n.pk).update(created_at=timezone.now() - timedelta(days=days_ago))
        return n

    def test_08_cleanup(self):
        """cleanup_read_notifications: only old read notifications are deleted"""
        old_read = self.note(120, True)
        old_unread = self.note(120, False)
        fresh_read = self.note(5, True)
        deleted = cleanup_read_notifications(days=90)
        left = set(Notification.objects.values_list("pk", flat=True))
        self.assertNotIn(old_read.pk, left, "The old read notification must be gone.")
        self.assertIn(old_unread.pk, left, "Never delete unread ones, even old: the person has not seen them yet.")
        self.assertIn(fresh_read.pk, left)
        self.assertEqual(deleted, 1, f"Return the number of deleted rows, got {deleted!r}.")

    def test_09_cleanup_one_query(self):
        """cleanup_read_notifications: the same number of queries for 3 and for 30 rows"""
        for _ in range(3):
            self.note(200, True)
        with CaptureQueriesContext(connection) as small:
            cleanup_read_notifications(days=90)
        for _ in range(30):
            self.note(200, True)
        with CaptureQueriesContext(connection) as big:
            cleanup_read_notifications(days=90)
        self.assertEqual(Notification.objects.count(), 0, "Old read notifications were not deleted.")
        self.assertEqual(len(big), len(small),
                         f"3 rows – {len(small)} queries, 30 rows – {len(big)}. Call delete() on the QuerySet, "
                         "not on every object in a loop.")


class ScheduleTests(TestCase):
    longMessage = False

    def entry_for(self, task_name):
        for entry in settings.CELERY_BEAT_SCHEDULE.values():
            if entry.get("task") == task_name:
                return entry
        self.fail(f"CELERY_BEAT_SCHEDULE has no entry with task={task_name!r}. "
                  "The task name is the module path plus the function name.")

    def test_10_schedule_entries(self):
        """Schedule: both tasks are there and the names point to real tasks"""
        for task_name in ("notifications.tasks.cleanup_read_notifications", "feedback.tasks.resend_unsent_feedback"):
            self.entry_for(task_name)
            module, _, attr = task_name.rpartition(".")
            task = getattr(importlib.import_module(module), attr, None)
            self.assertTrue(hasattr(task, "delay"), f"{task_name} is not a Celery task (no @shared_task?).")

    def test_11_schedule_times(self):
        """Schedule: cleanup once a day, resend every 30 minutes"""
        from celery.schedules import crontab
        cleanup = self.entry_for("notifications.tasks.cleanup_read_notifications")["schedule"]
        resend = self.entry_for("feedback.tasks.resend_unsent_feedback")["schedule"]
        self.assertIsInstance(cleanup, crontab, "For \"once a day\" use crontab(minute=…, hour=…).")
        self.assertTrue(len(cleanup.hour) == 1 and len(cleanup.minute) == 1,
                        f"Cleanup must run once a day: one number in hour and minute, got {cleanup!r}.")
        self.assertIsInstance(resend, crontab)
        self.assertEqual(resend.minute, {0, 30}, f"Every 30 minutes is minute='*/30', got {resend!r}.")
        self.assertEqual(len(resend.hour), 24, f"Every 30 minutes means every hour too, got {resend!r}.")