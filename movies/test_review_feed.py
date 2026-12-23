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
