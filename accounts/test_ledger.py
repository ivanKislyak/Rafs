"""The frames ledger (accounts/services/ledger.py) and taking frames back with a deleted review."""
from decimal import Decimal
from unittest import mock

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts.models import FramesTransaction, User
from accounts.services.ledger import FramesService
from movies.models import Movie, Review
from notifications.models import Notification

Reason = FramesTransaction.Reason


class LedgerTestCase(TestCase):
    def setUp(self):
        self.ivan = User.objects.create_user(username="ivan", email="ivan@mail.test")
        self.erkhan = User.objects.create_user(username="erkhan", email="erkhan@mail.test")
        self.moder = User.objects.create_user(username="moder", email="moder@mail.test", is_superuser=True)
        self.mask = Movie.objects.create(name="The Mask", year=1994)
        self.truman = Movie.objects.create(name="The Truman Show", year=1998)
        self.review = self.make_review(self.ivan, self.mask)

    def make_review(self, user, movie):
        return Review.objects.create(user=user, movie=movie, rating=Decimal("9.0"), text="Loved it")

    def frames(self, user):
        """The balance in the database, not in the object."""
        return User.objects.get(pk=user.pk).user_frames

    def revoked_notes(self):
        return Notification.objects.filter(kind=Notification.Kind.FRAMES_REVOKED)


class ModelTests(LedgerTestCase):
    def test_zero_amount_is_rejected_by_the_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FramesTransaction.objects.create(user=self.ivan, amount=0, reason=Reason.BONUS)


class AwardTests(LedgerTestCase):
    def test_award_adds_frames_an_entry_and_a_notification(self):
        entry = FramesService(self.ivan).award(100, Reason.REVIEW, review=self.review)
        self.assertEqual((entry.amount, entry.reason, entry.review_id), (100, "review", self.review.pk))
        self.assertEqual(self.frames(self.ivan), 101)
        self.assertEqual(self.ivan.user_frames, 101)  # The passed object is refreshed too.
        self.assertTrue(Notification.objects.filter(recipient=self.ivan, kind="frames", amount=100).exists())

    def test_award_of_nothing_is_an_error_and_leaves_no_trace(self):
        with self.assertRaises(ValueError):
            FramesService(self.ivan).award(0, Reason.BONUS)
        self.assertFalse(FramesTransaction.objects.exists())
        self.assertEqual(self.frames(self.ivan), 1)

    def test_award_is_rolled_back_when_the_entry_fails(self):
        with mock.patch.object(FramesTransaction.objects, "create", side_effect=RuntimeError("database is down")):
            with self.assertRaises(RuntimeError):
                FramesService(self.ivan).award(100, Reason.REVIEW, review=self.review)
        self.assertEqual(self.frames(self.ivan), 1)
        self.assertFalse(Notification.objects.exists())


class RevokeTests(LedgerTestCase):
    def test_revoke_recalculates_the_level(self):
        service = FramesService(self.ivan)
        service.award(9999, Reason.BONUS)
        self.assertEqual(self.ivan.user_lvl, 10)
        entry = service.revoke(1000, Reason.REVIEW_REVOKED)
        self.assertEqual(entry.amount, -1000)
        fresh = User.objects.get(pk=self.ivan.pk)
        self.assertEqual((fresh.user_frames, fresh.user_lvl), (9000, 9))
        self.assertEqual((self.ivan.user_frames, self.ivan.user_lvl), (9000, 9))

    def test_revoke_stops_at_one_frame_and_records_the_real_amount(self):
        service = FramesService(self.ivan)
        service.award(100, Reason.REVIEW, review=self.review)
        entry = service.revoke(500, Reason.REVIEW_REVOKED)
        self.assertEqual(self.frames(self.ivan), 1)
        self.assertEqual(entry.amount, -100)

    def test_revoke_reads_the_balance_from_the_database(self):
        """Two copies of one user, loaded before the first deduction: the second one is stale."""
        FramesService(self.ivan).award(100, Reason.BONUS)
        first, second = User.objects.get(pk=self.ivan.pk), User.objects.get(pk=self.ivan.pk)
        FramesService(first).revoke(60, Reason.REVIEW_REVOKED)
        entry = FramesService(second).revoke(60, Reason.REVIEW_REVOKED)
        self.assertEqual(entry.amount, -40)
        self.assertEqual(self.frames(self.ivan), 1)

    def test_revoke_with_nothing_to_take_returns_none(self):
        self.assertIsNone(FramesService(self.ivan).revoke(50, Reason.REVIEW_REVOKED))
        self.assertFalse(FramesTransaction.objects.exists())

    def test_revoke_rejects_amounts_that_are_not_positive(self):
        for amount in (0, -5):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                FramesService(self.ivan).revoke(amount, Reason.REVIEW_REVOKED)


class BalanceTests(LedgerTestCase):
    def test_revocable_for_counts_one_review_only(self):
        other = self.make_review(self.ivan, self.truman)
        service = FramesService(self.ivan)
        service.award(100, Reason.REVIEW, review=self.review)
        service.award(20, Reason.BONUS)
        service.award(50, Reason.REVIEW, review=other)
        self.assertEqual((service.revocable_for(self.review), service.revocable_for(other)), (100, 50))
        service.revoke(100, Reason.REVIEW_REVOKED, review=self.review)
        self.assertEqual(service.revocable_for(self.review), 0)

    def test_revocable_for_is_never_negative(self):
        service = FramesService(self.ivan)
        self.assertEqual(service.revocable_for(self.review), 0)  # No entries at all.
        service.award(100, Reason.BONUS)
        service.revoke(50, Reason.REVIEW_REVOKED, review=self.review)
        self.assertEqual(service.revocable_for(self.review), 0)

    def test_new_user_has_the_initial_balance(self):
        self.assertEqual(FramesService(self.ivan).ledger_balance(), 1)

    def test_balance_matches_the_ledger_after_any_operations(self):
        other = self.make_review(self.ivan, self.truman)
        service = FramesService(self.ivan)
        service.award(100, Reason.REVIEW, review=self.review)
        service.award(100, Reason.REVIEW, review=other)
        service.award(15, Reason.BONUS)
        FramesService.delete_review(self.review, by=self.ivan)
        service.revoke(1000, Reason.REVIEW_REVOKED)
        self.assertEqual(service.ledger_balance(), self.frames(self.ivan))


class DeleteReviewTests(LedgerTestCase):
    def award_for_review(self):
        FramesService(self.ivan).award(100, Reason.REVIEW, review=self.review)

    def test_author_deletes_without_a_notification(self):
        self.award_for_review()
        self.assertEqual(FramesService.delete_review(self.review, by=self.ivan), 100)
        self.assertFalse(Review.objects.filter(user=self.ivan).exists())
        self.assertEqual(self.frames(self.ivan), 1)
        entry = FramesTransaction.objects.get(reason=Reason.REVIEW_REVOKED)
        self.assertEqual((entry.amount, entry.review_id, entry.actor_id), (-100, None, self.ivan.pk))
        self.assertFalse(self.revoked_notes().exists())

    def test_moderator_deletes_and_the_author_is_notified(self):
        self.award_for_review()
        FramesService.delete_review(self.review, by=self.moder)
        note = self.revoked_notes().get()
        self.assertEqual((note.recipient_id, note.actor_id, note.amount), (self.ivan.pk, self.moder.pk, 100))

    def test_moderator_deleting_their_own_review_is_not_notified(self):
        own = self.make_review(self.moder, self.mask)
        FramesService(self.moder).award(100, Reason.REVIEW, review=own)
        self.assertEqual(FramesService.delete_review(own, by=self.moder), 100)
        self.assertFalse(self.revoked_notes().exists())

    def test_stranger_cannot_delete(self):
        self.award_for_review()
        with self.assertRaises(PermissionDenied):
            FramesService.delete_review(self.review, by=self.erkhan)
        self.assertTrue(Review.objects.filter(pk=self.review.pk).exists())
        self.assertEqual(self.frames(self.ivan), 101)

    def test_old_review_without_an_entry_costs_nothing(self):
        self.assertEqual(FramesService.delete_review(self.review, by=self.moder), 0)
        self.assertFalse(Review.objects.filter(user=self.ivan).exists())
        self.assertFalse(FramesTransaction.objects.exists())
        self.assertFalse(self.revoked_notes().exists())

    def test_the_real_amount_is_reported_when_frames_are_short(self):
        """100 frames were awarded, but only 50 can still be taken."""
        self.award_for_review()
        FramesService(self.ivan).revoke(50, Reason.BONUS)
        self.assertEqual(FramesService.delete_review(self.review, by=self.moder), 50)
        self.assertEqual(self.revoked_notes().get().amount, 50)

    def test_review_is_deleted_when_there_is_nothing_left_to_take(self):
        self.award_for_review()
        FramesService(self.ivan).revoke(100, Reason.BONUS)
        self.assertEqual(FramesService.delete_review(self.review, by=self.moder), 0)
        self.assertFalse(Review.objects.filter(user=self.ivan).exists())
        self.assertFalse(self.revoked_notes().exists())

    def test_frames_are_kept_when_the_deletion_fails(self):
        self.award_for_review()
        with mock.patch.object(Review, "delete", side_effect=RuntimeError("database is down")):
            with self.assertRaises(RuntimeError):
                FramesService.delete_review(self.review, by=self.ivan)
        self.assertEqual(self.frames(self.ivan), 101)
        self.assertFalse(FramesTransaction.objects.filter(reason=Reason.REVIEW_REVOKED).exists())