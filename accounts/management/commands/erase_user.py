"""Erase one account for good: a request to delete personal data (see /privacy/).

User.delete() only hides an account (is_deleted). This command removes the row and everything that
belongs to it. Without --apply it only lists what would go; with --apply it deletes in one transaction
and, after the commit, removes the uploaded files and resets the cached top.

Copies in the backups (~/backups) are not touched: they go away together with the old backups.
"""

from axes.models import AccessAttempt
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.files.storage import Storage
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.db.models import Q, QuerySet

from accounts.models import SearchHistory, User, UserAchievement
from feedback.models import Feedback
from movies.models import (
    GlobalSearchIndex, Playlist, PlaylistItem, ReplyVote, Review, ReviewReply, ReviewVote, SavedPlaylist,
    WatchStatus,
)
from movies.services.cache import TOP_MOVIES_KEY, invalidate_movie
from notifications.models import Notification


class Command(BaseCommand):
    help = "Erase a user and all their data for good. Dry run by default; --apply deletes."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("username", help="Exact username of the account to erase.")
        parser.add_argument("--apply", action="store_true", help="Delete for real (default: only list).")

    def handle(self, *args, **options) -> None:
        user = User.objects.filter(username=options["username"]).first()
        if user is None:
            raise CommandError(f"No user with the username {options['username']!r}.")

        plan = self.plan(user)
        self.stdout.write(f"User #{user.pk} {user.username} <{user.email}>, joined {user.date_joined:%Y-%m-%d}")
        for label, queryset in plan:
            self.stdout.write(f"  {queryset.count():>6}  {label}")
        files = self.files(user)
        self.stdout.write(f"  {len(files):>6}  uploaded files (avatar, playlist covers)")
        for name in files:
            self.stdout.write(f"          {name}")
        others = ReviewReply.objects.filter(review__user=user).exclude(user=user).count()
        self.stdout.write(self.style.WARNING(
            f"Replies by OTHER users under this user's reviews that will disappear with them: {others}"
        ))

        if not options["apply"]:
            self.stdout.write("Dry run: nothing deleted. Run again with --apply to erase.")
            return

        movie_ids = list(Review.objects.filter(user=user).values_list("movie_id", flat=True).distinct())
        storage = User._meta.get_field("avatar_image").storage
        with transaction.atomic():
            # Feedback first: its user is SET_NULL, and a feedback without an email may not lose its user.
            self.feedback(user).delete()
            self.search_documents(user).delete()
            AccessAttempt.objects.filter(username=user.username).delete()
            Notification.objects.filter(actor=user).delete()
            # QuerySet.delete(), not user.delete(): the model method only hides the account.
            User.objects.filter(pk=user.pk).delete()
            transaction.on_commit(lambda: self.after_commit(storage, files, movie_ids))
        self.stdout.write(self.style.SUCCESS(f"Erased {user.username}."))

    def plan(self, user: User) -> list[tuple[str, QuerySet]]:
        """What --apply removes, in the order shown to the operator."""
        return [
            ("account", User.objects.filter(pk=user.pk)),
            ("reviews", Review.objects.filter(user=user)),
            ("replies written by the user", ReviewReply.objects.filter(user=user)),
            ("replies by other users under the user's reviews", ReviewReply.objects.filter(review__user=user).exclude(user=user)),
            ("votes on reviews", ReviewVote.objects.filter(user=user)),
            ("votes on replies", ReplyVote.objects.filter(user=user)),
            ("watch statuses", WatchStatus.objects.filter(user=user)),
            ("playlists", Playlist.objects.filter(owner=user)),
            ("titles in those playlists", PlaylistItem.objects.filter(playlist__owner=user)),
            ("playlists the user saved", SavedPlaylist.objects.filter(user=user)),
            ("saves of the user's playlists by others", SavedPlaylist.objects.filter(playlist__owner=user).exclude(user=user)),
            ("achievements", UserAchievement.objects.filter(user=user)),
            ("search history", SearchHistory.objects.filter(user=user)),
            ("notifications received", Notification.objects.filter(recipient=user)),
            ("notifications to others about the user's replies", Notification.objects.filter(actor=user)),
            ("feedback messages (by account or by the account's email)", self.feedback(user)),
            ("search documents (account, reviews, playlists)", self.search_documents(user)),
            ("failed sign-in records", AccessAttempt.objects.filter(username=user.username)),
            ("admin log entries", LogEntry.objects.filter(user=user)),
        ]

    @staticmethod
    def feedback(user: User) -> QuerySet:
        # Guest messages sent from the account's address are theirs too (an empty email matches nothing).
        by_email = Q(email__iexact=user.email) if user.email else Q(pk__in=[])
        return Feedback.objects.filter(Q(user=user) | by_email)

    @staticmethod
    def search_documents(user: User) -> QuerySet:
        # GlobalSearchIndex points to objects through a generic relation: nothing cascades to it.
        owned = (
            (User, [user.pk]),
            (Review, Review.objects.filter(user=user).values_list("pk", flat=True)),
            (Playlist, Playlist.objects.filter(owner=user).values_list("pk", flat=True)),
        )
        condition = Q(pk__in=[])
        for model, ids in owned:
            condition |= Q(content_type=ContentType.objects.get_for_model(model), object_id__in=list(ids))
        return GlobalSearchIndex.objects.filter(condition)

    @staticmethod
    def files(user: User) -> list[str]:
        names = [user.avatar_image.name] if user.avatar_image else []
        names += [name for name in Playlist.objects.filter(owner=user).values_list("cover", flat=True) if name]
        return names

    def after_commit(self, storage: Storage, files: list[str], movie_ids: list[int]) -> None:
        """Only once the rows are gone: a rolled-back erase must keep its files."""
        for name in files:
            # A path set by hand on another account or playlist stays: only files nobody else uses go.
            shared = User.objects.filter(avatar_image=name).exists() or Playlist.objects.filter(cover=name).exists()
            if not shared and storage.exists(name):
                storage.delete(name)
        cache.delete(TOP_MOVIES_KEY)
        for movie_id in movie_ids:
            invalidate_movie(movie_id)
