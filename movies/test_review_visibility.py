"""Which reviews of an author a viewer sees: the author sees all of them, everyone else only those with text.

Run with:
    python manage.py test movies.test_review_visibility
"""
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import TestCase

from accounts.models import User
from movies.models import Movie, Review
from movies.services.review_visibility import reviews_visible_to


class ReviewsVisibleToTests(TestCase):
    longMessage = False

    def setUp(self):
        self.addCleanup(cache.clear)  # parler caches titles by pk; pks are reused between tests
        self.author = User.objects.create_user(username="visible_author", email="author@rafs.test")
        self.other = User.objects.create_user(username="visible_other", email="other@rafs.test")
        # Two movies: a user can review a movie only once.
        self.written = self.review(self.author, "Written", text="Loved it")
        self.rating_only = self.review(self.author, "Rated", text="")

    def review(self, user: User, name: str, *, text: str) -> Review:
        return Review.objects.create(user=user, movie=Movie.objects.create(name=name),
                                     rating=Decimal("7"), text=text)

    def ids(self, viewer: User | AnonymousUser) -> set[int]:
        return set(reviews_visible_to(viewer, self.author).values_list("pk", flat=True))

    def test_author_sees_all_own_reviews(self):
        self.assertEqual(self.ids(self.author), {self.written.pk, self.rating_only.pk})

    def test_other_user_sees_only_review_with_text(self):
        self.assertEqual(self.ids(self.other), {self.written.pk})

    def test_guest_sees_only_review_with_text(self):
        self.assertEqual(self.ids(AnonymousUser()), {self.written.pk})

    def test_reviews_of_other_users_are_not_included(self):
        others = self.review(self.other, "Not the author's", text="Someone else's")
        for label, viewer in (("author", self.author), ("other", self.other), ("guest", AnonymousUser())):
            with self.subTest(label):
                self.assertNotIn(others.pk, self.ids(viewer),
                                 f"{label}: a review by another user is not the author's review.")
