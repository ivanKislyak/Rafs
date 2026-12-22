import io
import tempfile
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from accounts.models import Achievement, SearchHistory, User, UserAchievement
from feedback.models import Feedback
from movies.models import (
    GlobalSearchIndex, Movie, Playlist, PlaylistItem, ReplyVote, Review, ReviewReply, ReviewVote, SavedPlaylist,
    WatchStatus,
)
from movies.services.cache import TOP_MOVIES_KEY
from notifications.models import Notification


class EraseUserTests(TestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        self.media = Path(media.name)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        cache.clear()
        self.addCleanup(cache.clear)

        self.victim = User.objects.create_user(username="victim", email="victim@example.com")
        self.other = User.objects.create_user(username="other", email="other@example.com")
        self.victim.avatar_image.save("victim.webp", ContentFile(b"avatar"))
        self.other.avatar_image.save("other.webp", ContentFile(b"avatar"))
        movie = Movie.objects.create(name="Film")

        self.victim_review = Review.objects.create(user=self.victim, movie=movie, rating=9, text="Mine")
        self.other_review = Review.objects.create(user=self.other, movie=movie, rating=7, text="Theirs")
        # A reply by the other user under the victim's review: it goes with the review.
        ReviewReply.objects.create(review=self.victim_review, user=self.other, text="Under the victim's review")
        victim_reply = ReviewReply.objects.create(review=self.other_review, user=self.victim, text="Victim replies")
        self.other_own_reply = ReviewReply.objects.create(review=self.other_review, user=self.other, text="Kept")
        ReviewVote.objects.create(review=self.other_review, user=self.victim, value=1)
        ReviewVote.objects.create(review=self.victim_review, user=self.other, value=1)
        ReplyVote.objects.create(reply=self.other_own_reply, user=self.victim, value=1)
        WatchStatus.objects.create(user=self.victim, movie=movie)
        WatchStatus.objects.create(user=self.other, movie=movie)

        self.victim_playlist = Playlist.objects.create(owner=self.victim, name="Victim list", is_public=True)
        self.victim_playlist.cover.save("cover.jpg", ContentFile(b"cover"))
        PlaylistItem.objects.create(playlist=self.victim_playlist, movie=movie)
        self.other_playlist = Playlist.objects.create(owner=self.other, name="Other list", is_public=True)
        SavedPlaylist.objects.create(user=self.victim, playlist=self.other_playlist)
        SavedPlaylist.objects.create(user=self.other, playlist=self.victim_playlist)

        achievement = Achievement.objects.create(name="First", description="First review")
        UserAchievement.objects.create(user=self.victim, achievement=achievement)
        UserAchievement.objects.create(user=self.other, achievement=achievement)
        SearchHistory.objects.create(user=self.victim, query="victim query")
        SearchHistory.objects.create(user=self.other, query="other query")
        Notification.objects.create(recipient=self.victim, kind=Notification.Kind.FRAMES, amount=5)
        Feedback.objects.create(user=self.victim, message="Signed-in feedback")
        Feedback.objects.create(email="VICTIM@example.com", message="Guest feedback from the same address")
        Feedback.objects.create(email="someone@example.com", message="A stranger's feedback")
        Feedback.objects.create(user=self.other, message="The other user's feedback")

        for model, pk in ((User, self.victim.pk), (Review, self.victim_review.pk), (Playlist, self.victim_playlist.pk),
                          (User, self.other.pk), (Review, self.other_review.pk), (Playlist, self.other_playlist.pk)):
            GlobalSearchIndex.objects.get_or_create(content_type=ContentType.objects.get_for_model(model), object_id=pk)
        self.victim_reply = victim_reply
        self.files = [self.victim.avatar_image.name, self.victim_playlist.cover.name]

    def erase(self, *args: str) -> str:
        out = io.StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("erase_user", "victim", *args, stdout=out)
        return out.getvalue()

    def snapshot(self) -> dict[str, int]:
        models = (User, Review, ReviewReply, ReviewVote, ReplyVote, WatchStatus, Playlist, PlaylistItem,
                  SavedPlaylist, UserAchievement, SearchHistory, Notification, Feedback, GlobalSearchIndex)
        return {model.__name__: model.objects.count() for model in models}

    def test_dry_run_lists_everything_and_deletes_nothing(self):
        before = self.snapshot()
        output = self.erase()

        self.assertEqual(self.snapshot(), before)
        self.assertTrue(User.objects.filter(username="victim").exists())
        for name in self.files:
            self.assertTrue((self.media / name).exists())
        self.assertIn("Replies by OTHER users under this user's reviews that will disappear with them: 1", output)
        self.assertIn("Dry run: nothing deleted", output)
        self.assertRegex(output, r"\s2  feedback messages")
        for name in self.files:
            self.assertIn(name, output)

    def test_apply_erases_everything_of_the_user_and_nothing_of_others(self):
        cache.set(TOP_MOVIES_KEY, ["stale top"])
        self.erase("--apply")

        victim_id = self.victim.pk
        self.assertFalse(User.objects.filter(pk=victim_id).exists())
        self.assertFalse(Review.objects.filter(user_id=victim_id).exists())
        self.assertFalse(ReviewReply.objects.filter(user_id=victim_id).exists())
        self.assertFalse(ReviewReply.objects.filter(review_id=self.victim_review.pk).exists())
        for model in (ReviewVote, ReplyVote, WatchStatus, SavedPlaylist, UserAchievement, SearchHistory):
            self.assertFalse(model.objects.filter(user_id=victim_id).exists(), model.__name__)
        self.assertFalse(Playlist.objects.filter(owner_id=victim_id).exists())
        self.assertFalse(PlaylistItem.objects.filter(playlist_id=self.victim_playlist.pk).exists())
        self.assertFalse(Notification.objects.filter(recipient_id=victim_id).exists())
        self.assertFalse(Notification.objects.filter(actor__isnull=True, kind=Notification.Kind.REPLY).exists())
        self.assertFalse(Feedback.objects.filter(email__iexact="victim@example.com").exists())
        self.assertFalse(Feedback.objects.filter(user__isnull=True, email="").exists())
        victim_documents = [(User, victim_id), (Review, self.victim_review.pk), (Playlist, self.victim_playlist.pk)]
        for model, pk in victim_documents:
            content_type = ContentType.objects.get_for_model(model)
            self.assertFalse(GlobalSearchIndex.objects.filter(content_type=content_type, object_id=pk).exists())
        for name in self.files:
            self.assertFalse((self.media / name).exists(), name)
        self.assertIsNone(cache.get(TOP_MOVIES_KEY))

        # The other user keeps everything of their own.
        self.other.refresh_from_db()
        self.assertTrue((self.media / self.other.avatar_image.name).exists())
        self.assertTrue(Review.objects.filter(pk=self.other_review.pk).exists())
        self.assertEqual(list(ReviewReply.objects.values_list("pk", flat=True)), [self.other_own_reply.pk])
        self.assertFalse(ReviewVote.objects.filter(user=self.other).exists())  # their vote was on the victim's review
        self.assertTrue(WatchStatus.objects.filter(user=self.other).exists())
        self.assertTrue(Playlist.objects.filter(pk=self.other_playlist.pk).exists())
        self.assertFalse(SavedPlaylist.objects.filter(user=self.other).exists())  # it saved the victim's playlist
        self.assertTrue(UserAchievement.objects.filter(user=self.other).exists())
        self.assertTrue(SearchHistory.objects.filter(user=self.other).exists())
        self.assertEqual(
            set(Feedback.objects.values_list("message", flat=True)),
            {"A stranger's feedback", "The other user's feedback"},
        )
        for model, pk in ((User, self.other.pk), (Review, self.other_review.pk), (Playlist, self.other_playlist.pk)):
            content_type = ContentType.objects.get_for_model(model)
            self.assertTrue(GlobalSearchIndex.objects.filter(content_type=content_type, object_id=pk).exists())

    def test_a_file_also_used_by_another_account_is_kept(self):
        shared = self.victim.avatar_image.name
        User.objects.filter(pk=self.other.pk).update(avatar_image=shared)
        with self.captureOnCommitCallbacks(execute=True):
            call_command("erase_user", "victim", "--apply", stdout=io.StringIO())
        self.assertTrue((self.media / shared).exists())
        self.assertFalse((self.media / self.victim_playlist.cover.name).exists())

    def test_unknown_user_is_an_error(self):
        with self.assertRaisesMessage(CommandError, "No user with the username 'nobody'"):
            call_command("erase_user", "nobody", stdout=io.StringIO())

    def test_soft_delete_is_unchanged(self):
        self.victim.delete()
        self.victim.refresh_from_db()
        self.assertTrue(self.victim.is_deleted)
        self.assertFalse(self.victim.is_active)
