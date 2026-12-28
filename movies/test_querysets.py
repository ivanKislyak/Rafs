"""Custom querysets of the movies app (movies/querysets.py)."""
from decimal import Decimal

from django.test import TestCase

from accounts.models import User
from movies.models import Movie, Review
from movies.querysets import ReviewQuerySet
from movies.review_feed import feed_queryset


class ReviewWithTextTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.ivan = User.objects.create_user(username="ivan", email="ivan@mail.test")
        cls.erkhan = User.objects.create_user(username="erkhan", email="erkhan@mail.test")
        cls.mask = Movie.objects.create(name="The Mask", year=1994)
        cls.bruce = Movie.objects.create(name="Bruce Almighty", year=2003)
        cls.ivan_mask = cls.review(cls.ivan, cls.mask, "Carrey at his best")
        cls.ivan_bruce = cls.review(cls.ivan, cls.bruce, "")
        cls.erkhan_mask = cls.review(cls.erkhan, cls.mask, "Funny, but not for me")

    @staticmethod
    def review(user, movie, text):
        return Review.objects.create(user=user, movie=movie, rating=Decimal("8.0"), text=text)

    def test_skips_ratings_without_text(self):
        """A bare rating is left out, reviews with text stay."""
        self.assertCountEqual(Review.objects.with_text(), [self.ivan_mask, self.erkhan_mask])

    def test_chains_in_any_order(self):
        """with_text works before and after filter() and returns a queryset, not a list."""
        self.assertCountEqual(Review.objects.with_text().filter(user=self.ivan), [self.ivan_mask])
        self.assertCountEqual(Review.objects.filter(user=self.ivan).with_text(), [self.ivan_mask])
        self.assertIsInstance(Review.objects.with_text(), ReviewQuerySet)

    def test_works_on_related_manager(self):
        """user.reviews is built from the model's manager, so it has the method too."""
        self.assertCountEqual(self.ivan.reviews.with_text(), [self.ivan_mask])

    def test_works_on_feed_queryset(self):
        """The review feed calls it after annotate() and prefetch_related()."""
        self.assertCountEqual(feed_queryset(self.ivan).with_text(), [self.ivan_mask, self.erkhan_mask])
