"""The frames ledger: every change of a user's frames leaves exactly one FramesTransaction."""
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Sum

from accounts.models import FramesTransaction, User
from accounts.services.frames import award_frames
from accounts.wallet import check_is_positive_integer
from movies.models import Review
from notifications.models import Notification

INITIAL_FRAMES = 1  # A new user's frames; not written to the ledger.
MIN_FRAMES = 1  # MinValueValidator(1) of User.user_frames.


def revoke_helper(user: User, user_frames: int) -> None:
    """Set the new balance; User.save() recalculates user_lvl from it."""
    User.objects.filter(pk=user.pk).update(user_frames=user_frames)
    user.refresh_from_db()
    user.save()


class FramesService:
    """Changes the frames of one user. `reason` is always a value of FramesTransaction.Reason."""

    def __init__(self, user: User) -> None:
        """`user` is the owner of the frames, not the person who pressed the button."""
        self.user = user

    @transaction.atomic
    def award(self, amount: int, reason: str, review: Review | None = None) -> FramesTransaction:
        """Add frames and return the ledger entry; ValueError when amount is not positive."""
        award_frames(user=self.user, amount=amount)
        return FramesTransaction.objects.create(user=self.user, amount=amount, reason=reason, review=review)

    @transaction.atomic
    def revoke(self, amount: int, reason: str, review: Review | None = None,
               actor: User | None = None) -> FramesTransaction | None:
        """Take up to `amount` frames, never going below MIN_FRAMES.

        The returned entry holds what was really taken, with a minus sign; None when there was nothing to take.
        """
        if not check_is_positive_integer(amount):
            raise ValueError("The number of frames to revoke must be a positive integer")

        # The balance comes from the locked row: self.user may be stale.
        selected_user = User.objects.select_for_update().only("pk", "user_frames").get(pk=self.user.pk)
        user_frames: int = selected_user.user_frames
        new_balance: int = MIN_FRAMES

        if user_frames <= MIN_FRAMES:
            return None
        elif (user_frames - amount) > MIN_FRAMES:
            new_balance = user_frames - amount

        revoke_helper(user=self.user, user_frames=new_balance)
        removed = -(user_frames - new_balance)

        return FramesTransaction.objects.create(
            user=self.user, amount=removed, reason=reason, review=review, actor=actor)

    def revocable_for(self, review: Review) -> int:
        """Frames the user got for this review and has not lost yet; never negative."""
        frames_earned: int = FramesTransaction.objects.filter(
            user=self.user, review=review).aggregate(frames_earned=Sum("amount")).get("frames_earned") or 0
        return max(0, frames_earned)

    def ledger_balance(self) -> int:
        """The balance according to the ledger: INITIAL_FRAMES plus all entries of the user."""
        frames_earned: int = FramesTransaction.objects.filter(
            user=self.user).aggregate(frames_earned=Sum("amount")).get("frames_earned") or 0
        return frames_earned + INITIAL_FRAMES

    @classmethod
    @transaction.atomic
    def delete_review(cls, review: Review, by: User) -> int:
        """Delete a review, take back the frames awarded for it and return how many were taken.

        Only the author or a superuser may delete. The author is notified when someone else deleted
        the review and frames were really taken. If the deletion fails, the frames stay.
        """
        review_author: User = review.user
        if not by.is_superuser and by != review_author:
            raise PermissionDenied("Only the author or a moderator can delete this review")
        
        # Lock the author before counting: a second delete must wait and then find nothing to take.
        User.objects.select_for_update().only("pk").get(pk=review_author.pk)
        user_frames_service = cls(review_author)
        frames_to_remove = user_frames_service.revocable_for(review)

        if frames_to_remove == 0:
            review.delete()
            return 0

        revoked_transaction = user_frames_service.revoke(
            amount=frames_to_remove, reason=FramesTransaction.Reason.REVIEW_REVOKED, review=review, actor=by)
        revoked_frames = abs(revoked_transaction.amount) if revoked_transaction else 0
        if revoked_frames:
            # The reward was taken back, so a new review of this movie may earn it again.
            review_author.movies.remove(review.movie_id)

        if revoked_frames and by != review_author:
            # Without a link to the review: Notification.review is CASCADE and would delete the notification.
            Notification.objects.create(
                recipient=review_author, kind=Notification.Kind.FRAMES_REVOKED, actor=by, amount=revoked_frames)

        review.delete()
        return revoked_frames