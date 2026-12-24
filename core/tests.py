from xml.etree import ElementTree

from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from core.perf import QueryBudget
from movies.models import Movie, Review
from django.urls import reverse


class DefaultAvatarTests(SimpleTestCase):
    def test_shared_default_avatar_has_one_valid_source(self):
        sources = finders.find("images/default-avatar.svg", find_all=True)
        self.assertEqual(len(sources), 1, sources)
        # Pillow does not open SVG: parse it as XML (a broken file raises ParseError) and check the root.
        svg = ElementTree.parse(sources[0]).getroot()
        self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(svg.get("viewBox"), "0 0 100 100")
        self.assertGreater(len(svg), 0, "the picture is empty")


class TestHomePageView(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user(
            username="home-reviewer",
            password="test-password",
        )
        # The home top shows titles with an average of 8 and above.
        movie_ratings = (
            ("Forrest Gump", 8.3, 1994),
            ("Great mile", 9, 1999),
            ("Scary movie 6", 10, 2026),
            ("10 lives", 8, 2024),
            ("Titan", 8.2, 2021),
            ("One Piece", 8.8, 1997),
        )

        for name, rating, year in movie_ratings:
            movie = Movie.objects.create(name=name, rate=10 - rating, year=year)
            Review.objects.create(user=user, movie=movie, rating=rating)

    def setUp(self):
        # The top lives in the cache (LocMemCache in tests), which outlives a single test.
        cache.clear()
        self.addCleanup(cache.clear)
        self.url = reverse("core:home")
        self.response = self.client.get(self.url)

    def test_code_200(self):
        self.assertTemplateUsed(self.response, "core/home.html")
        self.assertEqual(self.response.status_code, 200)

    def test_top_movies(self):
        top_movies = [movie.name for movie in self.response.context["top_movies"]]
        len_movies = len(top_movies)

        self.assertEqual(top_movies, ["Scary movie 6", "Great mile", "One Piece", "Forrest Gump", "Titan", "10 lives"])
        self.assertEqual(len_movies, 6)

    def test_movie_without_reviews_is_not_in_top(self):
        Movie.objects.create(name="Movie without reviews", rate=10, year=1997)
        response = self.client.get(self.url)
        top_movies = [movie.name for movie in response.context["top_movies"]]

        self.assertNotIn("Movie without reviews", top_movies)

    def test_top_skips_movie_deleted_after_caching(self):
        Movie.objects.filter(name="Great mile").delete()
        response = self.client.get(self.url)
        self.assertEqual([movie.name for movie in response.context["top_movies"]],
                         ["Scary movie 6", "One Piece", "Forrest Gump", "Titan", "10 lives"])


class HomeTopQueryBudgetTests(TestCase):
    """The home page with the top costs a fixed number of queries, whatever the size of the top:
    cold cache – the top's annotate + movies + translations + collections; warm – without the annotate."""
    COLD_BUDGET = 4
    WARM_BUDGET = 3

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="budget-reviewer", password="test-password")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.url = reverse("core:home")

    def add_rated_movies(self, total):
        for index in range(Movie.objects.count(), total):
            movie = Movie.objects.create(name=f"Budget movie {index}", year=2000 + index)
            if index % 2:
                movie.set_current_language("en")
                movie.wikidata_name = f"Wikidata movie {index}"
                movie.save()
            Review.objects.create(user=self.user, movie=movie, rating=8 + index % 3)  # the top needs 8+

    def measure(self):
        cache.clear()
        with QueryBudget(self.COLD_BUDGET) as cold:
            response = self.client.get(self.url)
        with QueryBudget(self.WARM_BUDGET) as warm:
            self.client.get(self.url)
        self.assertFalse(any("AVG(" in sql for sql in warm.queries), warm.queries)
        return len(response.context["top_movies"]), cold.count, warm.count

    def test_query_count_does_not_grow_with_top(self):
        self.add_rated_movies(3)
        shown, cold_small, warm_small = self.measure()
        self.assertEqual(shown, 3)
        self.add_rated_movies(10)
        shown, cold_large, warm_large = self.measure()
        self.assertEqual(shown, 10)
        self.assertEqual((cold_small, warm_small), (cold_large, warm_large))

    def test_cards_get_rating_without_extra_queries(self):
        self.add_rated_movies(3)
        response = self.client.get(self.url)
        with QueryBudget(0):
            ratings = [movie.avg_rating for movie in response.context["top_movies"]]
        self.assertEqual(ratings, [10.0, 9.0, 8.0])

