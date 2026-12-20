import inspect
import time
from decimal import Decimal

from django.core.cache import cache
from django.db import connection
from django.db.models.signals import post_save
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

import movies.cache_signals
from accounts.models import User
from movies.models import Movie, Review
from movies.services import cache as movie_cache
from movies.services.cache import movie_stats, top_movies

LOCMEM_CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


@override_settings(CACHES=LOCMEM_CACHE)
class CacheTestCase(TestCase):
    longMessage = False

    def setUp(self):
        cache.clear()
        self.users = [User.objects.create_user(username=f"u{i}", email=f"u{i}@mail.test") for i in range(4)]
        self.mask = Movie.objects.create(name="The Mask", year=1994)
        self.bruce = Movie.objects.create(name="Bruce Almighty", year=2003)
        self.truman = Movie.objects.create(name="The Truman Show", year=1998)
        self.empty = Movie.objects.create(name="No Reviews", year=2000)
        # The top only shows movies with an average of 8 and above.
        self.review(0, self.mask, "9.0")
        self.review(1, self.mask, "8.0")
        self.review(0, self.bruce, "9.0")
        self.review(0, self.truman, "8.5")

    def review(self, user_index, movie, rating):
        with self.captureOnCommitCallbacks(execute=True):
            return Review.objects.create(user=self.users[user_index], movie=movie, rating=Decimal(rating),
                                         avg_rating=Decimal(rating), text="…")

    def queries(self, fn, *args):
        with CaptureQueriesContext(connection) as ctx:
            result = fn(*args)
        return result, len(ctx)


class TopMoviesTests(CacheTestCase):
    def test_01_top_shape_and_order(self):
        """top_movies: a list of dicts, ordered by "more reviews → higher average → name\""""
        top = top_movies()
        self.assertIsInstance(top, list,
                              f"Expected a list, got {type(top).__name__}. A lazy QuerySet in the cache is a trap: "
                              "store ready-made data.")
        self.assertEqual([m["name"] for m in top], ["The Mask", "Bruce Almighty", "The Truman Show"],
                         "The Mask has 2 reviews, so it is first; the others have one each, so the higher average "
                         "(9.0) wins. A movie without reviews is not in the top.")
        self.assertEqual(top[0], {"id": self.mask.pk, "name": "The Mask", "reviews_count": 2, "avg_rating": 8.5},
                         f"Item format: id, name, reviews_count, avg_rating (float). Got {top[0]!r}")

    def test_02_top_cached(self):
        """top_movies: the second call makes zero SQL queries"""
        first = top_movies()
        self.assertTrue(first, "top_movies() returned nothing – make test 1 pass first.")
        second, n = self.queries(top_movies)
        self.assertEqual(second, first, "The second call returned different data.")
        self.assertEqual(n, 0, f"The repeated call made {n} query(ies). cache.get first, the database only on a miss.")

    def test_03_top_limit(self):
        """top_movies: limit slices the cached list; top(1), then top(10) – both correct, the second without the database"""
        self.assertEqual([m["name"] for m in top_movies(1)], ["The Mask"])
        top, n = self.queries(top_movies, 10)
        self.assertEqual(len(top), 3,
                         f"top_movies(10) returned {len(top)}. It looks like the list cut by top_movies(1) went "
                         "into the cache. Store TOP_SIZE, slice on the way out.")
        self.assertEqual(n, 0, f"top_movies(10) after top_movies(1) made {n} query(ies) – one cache for any limit.")

    def test_04_new_review_updates_top(self):
        """A new review → the top is recalculated"""
        top_movies()
        self.review(1, self.truman, "10.0")
        self.review(2, self.truman, "9.0")
        self.assertEqual(top_movies()[0]["name"], "The Truman Show",
                         "After two new reviews The Truman Show leads (3 reviews), but the cache returned the old top. "
                         "A post_save receiver on Review must reset the cache.")

    def test_05_deleted_review_updates_top(self):
        """A deleted review → the top is recalculated"""
        top_movies()
        with self.captureOnCommitCallbacks(execute=True):
            Review.objects.filter(movie=self.bruce).delete()
        names = [m["name"] for m in top_movies()]
        self.assertNotIn("Bruce Almighty", names,
                         "The review was deleted but the movie stayed in the top: deleting sends post_delete, not post_save.")

    def test_06_rename_updates_top(self):
        """A movie was renamed → the top shows the new name"""
        top_movies()
        with self.captureOnCommitCallbacks(execute=True):
            self.mask.name = "The Mask (1994)"
            self.mask.save()
        self.assertEqual(top_movies()[0]["name"], "The Mask (1994)",
                         "The cache stores the movie name, so editing the movie must reset the cache too.")

    def test_13_top_needs_an_average_of_8(self):
        """The top starts at an average of 8.0 inclusive: 8.0 is in, 7.9 is not"""
        below = Movie.objects.create(name="Almost", year=2001)
        edge = Movie.objects.create(name="Just enough", year=2002)
        self.review(3, below, "7.9")
        self.review(3, edge, "8.0")
        names = [m["name"] for m in top_movies()]
        self.assertIn("Just enough", names, "An average of exactly 8.0 belongs in the top: the bound is inclusive.")
        self.assertNotIn("Almost", names, "An average of 7.9 is below the top's bound of 8.")


class MovieStatsTests(CacheTestCase):
    def test_07_stats_values(self):
        """movie_stats: review count and average; without reviews – 0 and None"""
        self.assertEqual(movie_stats(self.mask.pk), {"reviews_count": 2, "avg_rating": 8.5})
        self.assertEqual(movie_stats(self.empty.pk), {"reviews_count": 0, "avg_rating": None})

    def test_08_stats_cached_even_if_empty(self):
        """movie_stats: served from the cache – even for a movie without reviews"""
        movie_stats(self.mask.pk)
        value, n = self.queries(movie_stats, self.mask.pk)
        self.assertEqual(value, {"reviews_count": 2, "avg_rating": 8.5}, "The cache returned something other than what was computed.")
        self.assertEqual(n, 0, f"The repeated call made {n} query(ies).")
        movie_stats(self.empty.pk)
        value, n = self.queries(movie_stats, self.empty.pk)
        self.assertEqual(value, {"reviews_count": 0, "avg_rating": None})
        self.assertEqual(n, 0,
                         f"For a movie without reviews the repeated call made {n} query(ies). \"Empty\" is an answer "
                         "too and must be cached. Think about how \"None in the cache\" differs from \"nothing in the cache\".")

    def test_09_stats_key_per_movie(self):
        """movie_stats: every movie has its own key"""
        movie_stats(self.mask.pk)
        self.assertEqual(movie_stats(self.bruce.pk)["reviews_count"], 1,
                         "Bruce Almighty got the stats of The Mask. The cache key must contain the movie id.")

    def test_10_invalidation_is_targeted(self):
        """A review of The Mask resets its stats, while the cache of Bruce Almighty stays"""
        movie_stats(self.mask.pk)
        movie_stats(self.bruce.pk)
        self.review(2, self.mask, "10.0")
        self.assertEqual(movie_stats(self.mask.pk)["reviews_count"], 3, "The stats of The Mask are stale: the cache was not reset.")
        _, n = self.queries(movie_stats, self.bruce.pk)
        self.assertEqual(n, 0, "A review of The Mask also reset the cache of Bruce Almighty. Reset only what changed.")


class SignalsTests(CacheTestCase):
    @staticmethod
    def review_receivers():
        live = post_save._live_receivers(Review)
        return live[0] if isinstance(live, tuple) else live

    def test_11_dispatch_uid(self):
        """Importing the signals module again does not duplicate receivers (dispatch_uid)"""
        self.assertTrue(any(getattr(r, "__module__", "") == "movies.cache_signals" for r in self.review_receivers()),
                        "movies/cache_signals.py has no post_save receiver for Review.")
        before = len(self.review_receivers())
        module = movies.cache_signals
        namespace = dict(module.__dict__)
        exec(compile(inspect.getsource(module), module.__file__, "exec"), namespace)
        after = len(self.review_receivers())
        self.assertEqual(before, after,
                         f"Review had {before} receivers, after importing again it has {after}. Without dispatch_uid "
                         "the cache would be reset twice, and an email would be sent twice.")

    def test_12_timeout(self):
        """The cache entry has a timeout, it is not stored forever"""
        top_movies()
        expire = cache._expire_info.get(cache.make_and_validate_key(movie_cache.TOP_MOVIES_KEY))
        self.assertIsNotNone(expire,
                             "The top is cached without an expiry. If invalidation ever misses, stale data would stay forever.")
        self.assertGreater(expire - time.time(), 60, "The expiry is too short – the cache barely works.")