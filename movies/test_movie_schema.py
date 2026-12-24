"""JSON-LD of a title page: Movie or TVSeries with the RAFS rating only."""

import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from core.perf import QueryBudget
from core.test_seo import PageHTML
from movies.models import Movie, Review, TmdbType
from movies.movie_models import Person, TypeOfWork


class MovieSchemaTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def html(self, movie: Movie, language: str = "en") -> str:
        response = self.client.get(reverse("movies:detail", args=[movie.pk]), HTTP_ACCEPT_LANGUAGE=language)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def schema(self, movie: Movie, language: str = "en") -> dict:
        schemas = PageHTML(self.html(movie, language)).schemas
        self.assertEqual(len(schemas), 1)
        return json.loads(schemas[0])

    def rate(self, movie: Movie, *ratings: str, text: str = "") -> None:
        for rating in ratings:
            number = get_user_model().objects.count()
            user = get_user_model().objects.create_user(username=f"user{number}", email=f"user{number}@example.com")
            Review.objects.create(user=user, movie=movie, rating=Decimal(rating), text=text)

    def test_film_with_everything(self):
        movie = Movie.objects.create(
            name="Alien", year=1979, runtime_minutes=117, wikidata_id="Q103569", tmdb_id=348, tmdb_type=TmdbType.MOVIE,
            description="<p>In space & beyond.</p>", cover_url="https://image.tmdb.org/t/p/w500/alien.jpg",
        )
        director = Person.objects.create(wikidata_id="Q1")
        director.set_current_language("en")
        director.name = "Ridley Scott"
        director.save()
        movie.director.add(director)
        self.assertEqual(self.schema(movie), {
            "@context": "https://schema.org",
            "@type": "Movie",
            "name": "Alien",
            "url": f"https://rafs.app/movies/{movie.pk}/",
            "description": "In space & beyond.",
            "image": "https://image.tmdb.org/t/p/w500/alien.jpg",
            "datePublished": "1979",
            "duration": "PT117M",
            "director": [{"@type": "Person", "name": "Ridley Scott", "url": f"https://rafs.app/people/{director.pk}/"}],
            "sameAs": ["https://www.wikidata.org/wiki/Q103569", "https://www.themoviedb.org/movie/348"],
        })

    def test_series_by_tmdb_record_then_by_wikidata_type(self):
        series, film = (TypeOfWork.objects.create(wikidata_id=qid) for qid in ("Q5398426", "Q11424"))
        cases = (
            ({"tmdb_type": TmdbType.TV, "tmdb_id": 1}, "TVSeries"),
            ({"tmdb_type": TmdbType.MOVIE, "tmdb_id": 2, "type_of_work": series}, "Movie"),
            ({"type_of_work": series}, "TVSeries"),
            ({"type_of_work": film}, "Movie"),
            ({}, "Movie"),
        )
        for fields, expected in cases:
            with self.subTest(fields=fields):
                data = self.schema(Movie.objects.create(name="Title", year=2001, runtime_minutes=50, **fields))
                self.assertEqual(data["@type"], expected)
                self.assertEqual("startDate" in data, expected == "TVSeries")
                self.assertEqual("duration" in data, expected == "Movie")

    def test_rating_comes_from_rafs_users_and_matches_the_page(self):
        movie = Movie.objects.create(name="Rated", imdb_rating=Decimal("9.9"), imdb_votes=12345, rate=Decimal("3.3"))
        self.rate(movie, "8.0", "7.0")
        self.rate(movie, "6.5", text="With text")
        self.assertEqual(self.schema(movie)["aggregateRating"], {
            "@type": "AggregateRating", "ratingValue": 7.2, "ratingCount": 3, "bestRating": 10, "worstRating": 0,
        })
        self.assertIn("<strong>7.2</strong> / 10", self.html(movie))

    def test_no_rafs_rating_means_no_rating_at_all(self):
        movie = Movie.objects.create(name="Unrated", imdb_id="tt0078748", imdb_rating=Decimal("8.5"), imdb_votes=999999)
        self.assertNotIn("aggregateRating", self.schema(movie))
        html = self.html(movie)
        self.assertIn("Not rated yet", html)
        for trace in ("8.5", "999999", "imdb"):
            self.assertNotIn(trace, json.dumps(self.schema(movie)).lower())

    def test_an_average_of_zero_is_still_a_rating(self):
        movie = Movie.objects.create(name="Awful")
        self.rate(movie, "0.0")
        self.assertEqual(self.schema(movie)["aggregateRating"]["ratingValue"], 0)
        self.assertNotIn("Not rated yet", self.html(movie))

    def test_name_and_description_follow_the_page_language(self):
        movie = Movie.objects.create(name="Alien")
        movie.set_current_language("ru")
        movie.wikidata_name, movie.wikidata_description = "Чужой", "Фильм Ридли Скотта"
        movie.save()
        data = self.schema(movie, "ru")
        self.assertEqual((data["name"], data["description"]), ("Чужой", "Фильм Ридли Скотта"))

    def test_script_delimiters_are_escaped(self):
        movie = Movie.objects.create(name='</script><script>alert("x")</script>')
        self.assertEqual(self.schema(movie)["name"], movie.name)
        self.assertNotIn('<script>alert("x")', self.html(movie))

    def test_ratings_and_cast_add_no_queries(self):
        movie = Movie.objects.create(name="Big", type_of_work=TypeOfWork.objects.create(wikidata_id="Q11424"))
        self.rate(movie, "5.0")
        movie.actors.add(Person.objects.create(wikidata_id="Q900"))
        self.html(movie)
        with QueryBudget(9) as small:  # 10 before the rating moved into the query of the title
            self.html(movie)
        self.rate(movie, "6.0", "7.0", "8.0")
        movie.actors.add(*(Person.objects.create(wikidata_id=f"Q90{number}") for number in range(1, 20)))
        self.html(movie)
        with QueryBudget(small.count):
            self.assertEqual(len(self.schema(movie)["actor"]), 12)
