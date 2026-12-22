"""Request limits: the client's real IP, the 429 text and every limited endpoint.

Rates are lowered with patch.dict for speed: the endpoints read them when a request
comes in, so a test can say "two per hour" and send three requests.
"""

from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from feedback.models import Feedback
from movies.models import KindChoice, Movie, Playlist, Review, ReviewReply, ReviewVote

from .client_ip import client_ip
from .throttling import retry_message

User = get_user_model()


class ClientIPTests(SimpleTestCase):
    factory = RequestFactory()

    def ip(self, remote_addr: str, header: str | None = None) -> str:
        extra = {"REMOTE_ADDR": remote_addr}
        if header is not None:
            extra["HTTP_CF_CONNECTING_IP"] = header
        return client_ip(self.factory.get("/", **extra))

    def test_cloudflare_header_is_trusted_from_the_local_proxy(self):
        self.assertEqual(self.ip("127.0.0.1", "203.0.113.7"), "203.0.113.7")
        self.assertEqual(self.ip("::1", " 203.0.113.7 "), "203.0.113.7")
        self.assertEqual(self.ip("127.0.0.1", "2001:DB8::1"), "2001:db8::1")

    def test_header_from_anyone_else_is_ignored(self):
        self.assertEqual(self.ip("198.51.100.4", "203.0.113.7"), "198.51.100.4")

    def test_missing_or_broken_header_falls_back_to_remote_addr(self):
        for header in (None, "", "not-an-ip", "203.0.113.7, 10.0.0.1"):
            with self.subTest(header=header):
                self.assertEqual(self.ip("127.0.0.1", header), "127.0.0.1")


class RetryMessageTests(SimpleTestCase):
    def test_rounds_up_to_minutes_then_hours(self):
        with translation.override("en"):
            self.assertEqual(retry_message(5), "Too many requests. Please try again in 1 minute.")
            self.assertEqual(retry_message(121), "Too many requests. Please try again in 3 minutes.")
            self.assertEqual(retry_message(86400), "Too many requests. Please try again in 24 hours.")
            self.assertEqual(retry_message(None), "Too many requests. Please try again later.")

    def test_is_translated(self):
        with translation.override("ru"):
            self.assertEqual(retry_message(120), "Слишком много запросов. Попробуйте через 2 минуты.")
        with translation.override("de"):
            self.assertEqual(retry_message(3600 * 3), "Zu viele Anfragen. Versuche es in 3 Stunden erneut.")


class ConfiguredRatesTests(SimpleTestCase):
    def test_rates_agreed_for_the_contest(self):
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"],
            {
                "feedback": "5/hour",
                "register": "30/hour",
                "review": "20/hour",
                "vote_burst": "30/min",
                "vote_day": "300/day",
                "reply": "30/hour",
                "playlist_save": "60/hour",
                "search": "60/min",
            },
        )


class ThrottleTestCase(TestCase):
    """Fresh counters for every test: they live in the cache, which outlives a test."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def rates(self, **rates: str) -> None:
        patcher = patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertThrottled(self, response, text: str = "Too many requests. Please try again in") -> None:
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertContains(response, text, status_code=429)


class RegisterThrottleTests(ThrottleTestCase):
    URL = reverse("accounts:register")

    def payload(self, name: str) -> dict[str, str]:
        return {"username": name, "email": f"{name}@example.com", "password1": "strongpassword123", "password2": "strongpassword123",
                "privacy_consent": "on"}

    def test_sign_up_works_until_the_limit_then_429(self):
        self.rates(register="2/hour")
        self.assertEqual(self.client.post(self.URL, {**self.payload("typo"), "password2": "other"}).status_code, 200)
        self.assertEqual(self.client.post(self.URL, self.payload("first")).status_code, 302)
        self.client.logout()
        response = self.client.post(self.URL, self.payload("second"))
        self.assertThrottled(response)
        self.assertFalse(User.objects.filter(username="second").exists())
        self.assertContains(response, 'value="second"', status_code=429)  # the form keeps what was typed

    def test_limit_is_per_real_ip(self):
        self.rates(register="1/hour")
        self.client.post(self.URL, self.payload("campus-1"), HTTP_CF_CONNECTING_IP="203.0.113.1")
        self.client.logout()
        self.assertThrottled(self.client.post(self.URL, self.payload("campus-2"), HTTP_CF_CONNECTING_IP="203.0.113.1"))
        self.assertEqual(self.client.post(self.URL, self.payload("home-1"), HTTP_CF_CONNECTING_IP="203.0.113.2").status_code, 302)

    def test_page_itself_is_not_counted(self):
        self.rates(register="1/hour")
        for _ in range(3):
            self.assertEqual(self.client.get(self.URL).status_code, 200)
        self.assertEqual(self.client.post(self.URL, self.payload("reader")).status_code, 302)

    def test_text_is_in_the_visitor_language(self):
        self.rates(register="0/hour")
        response = self.client.post(self.URL, self.payload("ru-user"), HTTP_ACCEPT_LANGUAGE="ru")
        self.assertThrottled(response, "Слишком много запросов")


class ReviewThrottleTests(ThrottleTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="critic", email="critic@example.com")
        self.movie = Movie.objects.create(name="Throttled film")
        self.url = reverse("movies:review_form", args=[self.movie.pk])
        self.client.force_login(self.user)

    def test_review_is_saved_until_the_limit(self):
        self.rates(review="1/hour")
        self.assertEqual(self.client.post(self.url, {"rating": "8.0", "text": "First"}).status_code, 302)
        self.assertThrottled(self.client.post(self.url, {"rating": "8.0", "text": "Edited"}))
        self.assertEqual(Review.objects.get(user=self.user).text, "First")


class VoteThrottleTests(ThrottleTestCase):
    URL = reverse("movies:vote_review")

    def setUp(self):
        super().setUp()
        author = User.objects.create_user(username="author", email="author@example.com")
        self.review = Review.objects.create(user=author, movie=Movie.objects.create(name="Voted film"), rating=8, text="Good")
        self.voter = User.objects.create_user(username="voter", email="voter@example.com")
        self.client.force_login(self.voter)

    def vote(self):
        return self.client.post(self.URL, {"review_id": self.review.pk, "vote_value": 1}, content_type="application/json")

    def test_per_minute_limit(self):
        self.rates(vote_burst="2/min", vote_day="100/day")
        self.assertEqual([self.vote().status_code for _ in range(2)], [200, 200])
        response = self.vote()
        self.assertThrottled(response, "minute")
        self.assertIn("error", response.json())  # review-votes.js shows data.error

    def test_per_day_limit(self):
        self.rates(vote_burst="100/min", vote_day="2/day")
        self.vote(), self.vote()
        self.assertThrottled(self.vote(), "hours")
        self.assertFalse(ReviewVote.objects.filter(user=self.voter).exists())  # liked, unliked, then refused

    def test_counted_per_user(self):
        self.rates(vote_burst="1/min", vote_day="100/day")
        self.vote()
        self.assertEqual(self.vote().status_code, 429)
        self.client.force_login(User.objects.create_user(username="second-voter", email="second@example.com"))
        self.assertEqual(self.vote().status_code, 200)


class ReplyThrottleTests(ThrottleTestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(username="replier", email="replier@example.com")
        movie = Movie.objects.create(name="Discussed film")
        self.review = Review.objects.create(user=self.user, movie=movie, rating=7, text="Review")
        self.url = reverse("movies:review_reply_api", args=[self.review.pk])
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_new_replies_and_edits_share_the_limit_reading_does_not(self):
        self.rates(reply="2/hour")
        self.assertEqual(self.client.post(self.url, {"text": "One"}, format="json").status_code, 201)
        reply = ReviewReply.objects.get()
        edit_url = reverse("movies:edit_reply_api", args=[reply.pk])
        self.assertEqual(self.client.patch(edit_url, {"text": "One, edited"}, format="json").status_code, 200)
        response = self.client.post(self.url, {"text": "Two"}, format="json", HTTP_ACCEPT_LANGUAGE="uk")
        self.assertEqual(response.status_code, 429)
        self.assertTrue(response.json()["detail"].startswith("Забагато запитів. Спробуйте через"))
        self.assertEqual(self.client.patch(edit_url, {"text": "Again"}, format="json").status_code, 429)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(ReviewReply.objects.get().text, "One, edited")


class PlaylistSaveThrottleTests(ThrottleTestCase):
    def test_save_and_unsave_share_the_limit(self):
        self.rates(playlist_save="2/hour")
        owner = User.objects.create_user(username="curator", email="curator@example.com")
        playlist = Playlist.objects.create(owner=owner, name="Best of", kind=KindChoice.CUSTOM, is_public=True)
        client = APIClient()
        client.force_authenticate(User.objects.create_user(username="fan", email="fan@example.com"))
        url = reverse("movies:playlist_save_api", args=[playlist.external_id])
        self.assertEqual(client.put(url).status_code, 201)
        self.assertEqual(client.delete(url).status_code, 204)
        response = client.put(url)
        self.assertEqual(response.status_code, 429)
        self.assertIn("Too many requests", response.json()["detail"])
        self.assertTrue(response.has_header("Retry-After"))


class SearchThrottleTests(ThrottleTestCase):
    URL = reverse("movies:search_results_api")

    def test_guest_is_limited_by_real_ip(self):
        self.rates(search="2/min")
        client = APIClient()
        ip = {"HTTP_CF_CONNECTING_IP": "203.0.113.9"}
        self.assertEqual([client.get(self.URL, {"query": ""}, **ip).status_code for _ in range(2)], [200, 200])
        self.assertEqual(client.get(self.URL, {"query": ""}, **ip).status_code, 429)
        self.assertEqual(client.get(self.URL, {"query": ""}, HTTP_CF_CONNECTING_IP="203.0.113.10").status_code, 200)


class FeedbackThrottleIdentityTests(ThrottleTestCase):
    def test_a_made_up_forwarded_for_header_does_not_reset_the_counter(self):
        # DRF's own get_ident() would read X-Forwarded-For, which any client can invent.
        self.rates(feedback="1/hour")
        client = APIClient()
        url = reverse("feedback:feedback_api")
        data = {"kind": "bug", "message": "The poster is missing.", "email": "guest@example.com"}
        self.assertEqual(client.post(url, data, format="json").status_code, 201)
        response = client.post(url, data, format="json", HTTP_X_FORWARDED_FOR="198.51.100.77")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(Feedback.objects.count(), 1)
