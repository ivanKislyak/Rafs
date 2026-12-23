from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.services.frames import award_frames
from movies.models import Movie, Review, ReviewReply

from .context_processors import unread_notifications
from .models import Notification


class NotificationFixtures(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.author = User.objects.create_user(username="author", email="author@example.com")
        cls.replier = User.objects.create_user(username="replier", email="replier@example.com")
        cls.movie = Movie.objects.create(name="Notified movie", year=2024)
        cls.review = Review.objects.create(user=cls.author, movie=cls.movie, rating=8, text="A review")


class ReplyNotificationTests(NotificationFixtures):
    def test_reply_notifies_the_review_author(self):
        ReviewReply.objects.create(review=self.review, user=self.replier, text="I disagree")
        notification = Notification.objects.get()
        self.assertEqual(
            (notification.recipient, notification.kind, notification.actor, notification.review, notification.is_read),
            (self.author, Notification.Kind.REPLY, self.replier, self.review, False),
        )

    def test_own_reply_and_edits_notify_nobody(self):
        own = ReviewReply.objects.create(review=self.review, user=self.author, text="Thanks all")
        own.text = "Edited"
        own.save()
        self.assertFalse(Notification.objects.exists())

    def test_editing_a_reply_does_not_notify_again(self):
        reply = ReviewReply.objects.create(review=self.review, user=self.replier, text="First")
        reply.text = "Second"
        reply.save()
        self.assertEqual(Notification.objects.count(), 1)


class NotificationAPITests(NotificationFixtures):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.author)

    def test_addresses_have_a_single_api_prefix(self):
        self.assertEqual(reverse("notifications:list_api"), "/api/v1/notifications/")
        self.assertEqual(reverse("notifications:unread_count_api"), "/api/v1/notifications/unread-count/")
        self.assertEqual(reverse("notifications:mark_read_api"), "/api/v1/notifications/read/")

    def test_guests_are_rejected(self):
        guest = APIClient()
        for name, method in (("list_api", "get"), ("unread_count_api", "get"), ("mark_read_api", "post")):
            with self.subTest(name=name):
                self.assertIn(getattr(guest, method)(reverse(f"notifications:{name}")).status_code, (401, 403))

    def test_list_shows_only_own_notifications_newest_first(self):
        ReviewReply.objects.create(review=self.review, user=self.replier, text="One")
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=100)
        Notification.objects.create(recipient=self.replier, kind=Notification.Kind.FRAMES, amount=5)
        response = self.client.get(reverse("notifications:list_api"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {"count", "next", "previous", "results"})
        self.assertEqual((response.data["count"], response.data["next"], response.data["previous"]), (2, None, None))
        self.assertEqual([item["kind"] for item in response.data["results"]], ["frames", "reply"])
        frames, reply = response.data["results"]
        self.assertEqual(set(reply), {"id", "kind", "text", "text_parts", "url", "is_read", "created_at"})
        self.assertEqual((reply["text"], reply["is_read"]), ("replier replied to your review", False))
        self.assertEqual(reply["text_parts"], [{"text": "replier", "strong": True},
                                               {"text": " replied to your review", "strong": False}])
        movie_url = reverse("movies:detail", kwargs={"movie_id": self.movie.pk})
        self.assertEqual(reply["url"], f"{movie_url}?replies={self.review.pk}#review-{self.review.pk}")
        self.assertEqual((frames["text"], frames["url"]), ("+100 Frames", "/@author/"))

    def test_texts_follow_the_request_language(self):
        ReviewReply.objects.create(review=self.review, user=self.replier, text="One")
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=21)
        results = self.client.get(reverse("notifications:list_api"), HTTP_ACCEPT_LANGUAGE="ru").data["results"]
        self.assertEqual([item["text"] for item in results], ["+21 кадр", "replier ответил(а) на вашу рецензию"])

    def test_deleted_actor_gives_the_anonymous_text(self):
        ReviewReply.objects.create(review=self.review, user=self.replier, text="One")
        Notification.objects.update(actor=None)
        item = self.client.get(reverse("notifications:list_api")).data["results"][0]
        self.assertEqual(item["text_parts"], [{"text": "Someone replied to your review", "strong": False}])

    def test_an_unknown_kind_is_left_out_and_the_rest_still_shows(self):
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=1)
        Notification.objects.create(recipient=self.author, kind="badge")  # e.g. a kind from a newer release
        with self.assertLogs("notifications.formatters", "WARNING"):
            response = self.client.get(reverse("notifications:list_api"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["kind"] for item in response.data["results"]], ["frames"])

    def test_queries_do_not_grow_with_the_page(self):
        def page_queries() -> int:
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(reverse("notifications:list_api")).status_code, 200)
            return len(queries)

        ReviewReply.objects.create(review=self.review, user=self.replier, text="One")
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.LEVEL_UP, amount=2)
        small = page_queries()
        for number in range(10):
            ReviewReply.objects.create(review=self.review, user=self.replier, text=f"More {number}")
            Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=number + 1)
        self.assertEqual(page_queries(), small)

    def test_list_is_paged_by_the_project_default(self):
        Notification.objects.bulk_create(
            Notification(recipient=self.author, kind=Notification.Kind.FRAMES, amount=i) for i in range(30)
        )
        url = reverse("notifications:list_api")
        first = self.client.get(url).data
        self.assertEqual((first["count"], len(first["results"]), first["previous"]), (30, 25, None))
        self.assertTrue(first["next"].endswith("/api/v1/notifications/?page=2"))
        second = self.client.get(url, {"page": 2}).data
        self.assertEqual((len(second["results"]), second["next"]), (5, None))
        ids = [item["id"] for item in first["results"] + second["results"]]
        self.assertEqual(len(set(ids)), 30)

    def test_unread_count_and_mark_all_read(self):
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=1)
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=2)
        other = Notification.objects.create(recipient=self.replier, kind=Notification.Kind.FRAMES, amount=3)
        count = reverse("notifications:unread_count_api")
        self.assertEqual(self.client.get(count).data, {"unread": 2})
        self.assertEqual(self.client.post(reverse("notifications:mark_read_api")).status_code, 204)
        self.assertEqual(self.client.get(count).data, {"unread": 0})
        other.refresh_from_db()
        self.assertFalse(other.is_read)

    def test_award_frames_shows_the_amount_and_the_new_level_in_the_api(self):
        # Level is int(0.1 * sqrt(frames)): 350 frames is level 1, 350 + 100 = 450 is level 2.
        earner = get_user_model().objects.create_user(username="earner", email="earner@example.com", user_frames=350)
        self.assertEqual(earner.user_lvl, 1)
        award_frames(earner, 100)
        self.client.force_authenticate(earner)
        results = self.client.get(reverse("notifications:list_api")).data["results"]
        texts = {item["kind"]: item["text"] for item in results}
        self.assertEqual(len(results), 2)
        self.assertEqual(texts["frames"], "+100 Frames")
        self.assertEqual(texts["level_up"], "New level: 2")
        self.assertEqual(get_user_model().objects.get(pk=earner.pk).user_lvl, 2)
        self.assertEqual({item["url"] for item in results}, {"/@earner/"})

    def test_mark_read_is_post_only(self):
        self.assertEqual(self.client.get(reverse("notifications:mark_read_api")).status_code, 405)


class UnreadContextProcessorTests(NotificationFixtures):
    def test_counts_unread_for_the_signed_in_user_and_zero_for_guests(self):
        from django.contrib.auth.models import AnonymousUser

        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=1)
        Notification.objects.create(recipient=self.author, kind=Notification.Kind.FRAMES, amount=1, is_read=True)
        request = RequestFactory().get("/")
        request.user = self.author
        self.assertEqual(unread_notifications(request), {"unread_notifications_count": 1})
        request.user = AnonymousUser()
        self.assertEqual(unread_notifications(request), {"unread_notifications_count": 0})


class NotificationAdminTests(NotificationFixtures):
    def setUp(self):
        boss = get_user_model().objects.create_superuser(username="boss", email="boss@example.com", password="x")
        self.client.force_login(boss)
        ReviewReply.objects.create(review=self.review, user=self.replier, text="One")
        Notification.objects.create(recipient=self.replier, kind=Notification.Kind.FRAMES, amount=100)

    def test_changelist_filters_and_searches_by_recipient(self):
        url = reverse("admin:notifications_notification_changelist")
        response = self.client.get(url, {"kind__exact": "reply", "is_read__exact": "0"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["cl"].result_list), list(Notification.objects.filter(kind="reply")))
        found = self.client.get(url, {"q": "replier"}).context["cl"].result_list
        self.assertEqual([n.recipient.username for n in found], ["replier"])

    def test_change_form_uses_raw_id_widgets(self):
        notification = Notification.objects.get(kind="reply")
        response = self.client.get(reverse("admin:notifications_notification_change", args=[notification.pk]))
        self.assertEqual(response.status_code, 200)
        for field in ("recipient", "actor", "review"):
            self.assertContains(response, f'name="{field}" value=')
            self.assertContains(response, f'id="lookup_id_{field}"')
