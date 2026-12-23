"""The reviews feed runs a fixed number of queries, however many reviews a page shows.

Every card reads the title's translation, the author, the replies with their authors and the
votes; all of it must come from a few queries for the whole page, not one per card.
Run with:
    python manage.py test movies.test_review_feed
"""
from decimal import Decimal

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User
from movies.models import Movie, Review, ReviewReply, ReviewVote


def add_reviews(author, replier, start, count):
    """`count` reviews by `author`, each on its own translated title, with a reply and a vote."""
    for index in range(start, start + count):
        movie = Movie.objects.create(name=f"Title {index}", year=2000 + index % 20)
        for language, title in (("en", f"Title {index}"), ("ru", f"Фильм {index}")):
            movie.set_current_language(language)
            movie.wikidata_name = title
            movie.save()
        review = Review.objects.create(user=author, movie=movie, rating=Decimal("7.5"), text=f"Review {index}")
        ReviewReply.objects.create(review=review, user=replier, text=f"Reply {index}")
        ReviewVote.objects.create(review=review, user=replier, value=ReviewVote.VoteChoice.LIKE)


class FeedQueryCountTests(TestCase):
    longMessage = False

    def setUp(self):
        # Parler caches translations by pk, and pks are reused after each test's rollback:
        # leave no cached titles behind for the next test.
        self.addCleanup(cache.clear)
        self.author = User.objects.create_user(username="feed_author", email="author@rafs.test")
        self.reader = User.objects.create_user(username="feed_reader", email="reader@rafs.test")

    def count_queries(self, url, data=None):
        cache.clear()  # parler keeps translations in the cache; count the cold page.
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, data or {}, HTTP_ACCEPT_LANGUAGE="ru")
        self.assertEqual(response.status_code, 200)
        return len(queries)

    def assert_constant(self, url, data=None):
        add_reviews(self.author, self.reader, 0, 2)
        few = self.count_queries(url, data)
        add_reviews(self.author, self.reader, 2, 8)
        many = self.count_queries(url, data)
        self.assertEqual(many, few, f"{url}: {few} queries for 2 reviews, {many} for 10: the count grows per card.")

    def test_feed_guest(self):
        self.assert_constant(reverse("movies:show_reviews"))

    def test_feed_signed_in(self):
        self.client.force_login(self.reader)
        self.assert_constant(reverse("movies:show_reviews"))

    def test_feed_next_page_json(self):
        add_reviews(self.author, self.reader, 100, 10)  # page 1 is full, page 2 gets the rest
        self.client.force_login(self.reader)
        self.assert_constant(reverse("movies:show_reviews"), {"page": 2, "format": "json"})


class FeedDeleteReturnTests(TestCase):
    """Deleting from the feed brings the reader back to the same feed page."""

    longMessage = False

    def setUp(self):
        self.author = User.objects.create_user(username="ret_author", email="ret_author@rafs.test")
        self.movie = Movie.objects.create(name="Return title")
        self.review = Review.objects.create(user=self.author, movie=self.movie, rating=Decimal("8"), text="Text")
        self.reply = ReviewReply.objects.create(review=self.review, user=self.author, text="Own reply")
        self.client.force_login(self.author)

    def test_review_returns_to_feed_page(self):
        response = self.client.post(reverse("movies:delete_review", args=[self.review.pk]), {"source": "reviews", "page": "2"})
        self.assertRedirects(response, reverse("movies:show_reviews") + "?page=2", fetch_redirect_response=False)
        self.assertFalse(Review.objects.filter(pk=self.review.pk).exists())

    def test_reply_returns_to_feed_page_with_thread_open(self):
        response = self.client.post(reverse("movies:delete_reply", args=[self.reply.pk]), {"source": "reviews", "page": "3"})
        expected = f"{reverse('movies:show_reviews')}?page=3&replies={self.review.pk}#review-{self.review.pk}"
        self.assertRedirects(response, expected, fetch_redirect_response=False)

    def test_bad_page_falls_back_to_first(self):
        for page in ("0", "-4", "x", ""):
            with self.subTest(page=page):
                review = Review.objects.create(user=self.author, movie=Movie.objects.create(name=f"T{page}"), rating=8, text="t")
                response = self.client.post(reverse("movies:delete_review", args=[review.pk]), {"source": "reviews", "page": page})
                self.assertRedirects(response, reverse("movies:show_reviews") + "?page=1", fetch_redirect_response=False)

    def test_unknown_source_returns_to_the_title(self):
        for source in ("", "elsewhere", "https://evil.example/"):
            with self.subTest(source=source):
                review = Review.objects.create(user=self.author, movie=Movie.objects.create(name=f"S{source}"), rating=8, text="t")
                response = self.client.post(reverse("movies:delete_review", args=[review.pk]), {"source": source, "page": "2"})
                self.assertRedirects(response, reverse("movies:detail", args=[review.movie_id]), fetch_redirect_response=False)

    def test_feed_cards_carry_the_return_fields(self):
        response = self.client.get(reverse("movies:show_reviews"))
        self.assertContains(response, 'name="source"')
        self.assertContains(response, 'value="reviews"')
        self.assertContains(response, f'data-success-url="{reverse("movies:show_reviews")}?page=1&amp;replies={self.review.pk}#review-{self.review.pk}"')
