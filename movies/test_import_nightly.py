"""Nightly import readiness: search documents, popularity, stop signals, the recent window.

Fixture HTTP and isolated test databases only; never TMDB, Wikidata or production data.
"""
import copy
import io
import signal
import threading
import tempfile
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase

from movies.management.commands import import_anime as anime
from movies.management.commands import import_popular_movies as popular
from movies.models import GlobalSearchIndex, Movie
from movies.movie_models import Person, Studio
from movies.services.search import search_documents
from movies.test_import_animation import FixtureAPI, ImportFixtures as AnimationFixtures
from movies.test_import_anime import FixtureAPI as AnimeFixtureAPI, entity
from movies.test_import_catalogue import FixtureAPI as CatalogueAPI, ImportFixtures as CatalogueFixtures


def found(query: str, obj) -> bool:
    content_type = ContentType.objects.get_for_model(type(obj))
    return search_documents(query).filter(content_type=content_type, object_id=obj.pk).exists()


def retitle(item: dict, title: str) -> dict:
    """Every translation of a TMDB detail fixture gets one searchable title."""
    item = copy.deepcopy(item)
    for row in item["translations"]["translations"]:
        for field in ("title", "name"):
            if field in row["data"]:
                row["data"][field] = title
    return item


class LegacyAPI(FixtureAPI):
    """import_popular_movies' API on top of the animation fixtures (movie details only)."""

    def details(self, tmdb_id):
        return super().details("movie", tmdb_id)

    def get(self, url, params=None):
        if url.endswith("/discover/movie"):
            ids = sorted(number for kind, number in self.items if kind == "movie")
            return {"results": [{"id": number} for number in ids], "total_pages": 1}
        return super().get(url, params)


class TitledAnimeAPI(AnimeFixtureAPI):
    title = "quasaranime"
    documents = {
        **AnimeFixtureAPI.documents,
        "Q101": entity("Q101", P31=["Q20650540"], P4947=["42"], P345=["tt101"], P136=["Q900"],
                       P161=["Q950"], P272=["Q960"]),
        "Q950": entity("Q950"), "Q960": entity("Q960"),
    }

    def get(self, url, params=None):
        result = super().get(url, params)
        return retitle(result, self.title) if url.endswith(("/movie/42", "/tv/42")) else result


class OldCommandFixtures(AnimationFixtures):
    def run_popular(self, **options):
        with patch.object(popular, "API", LegacyAPI), patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture"}):
            call_command("import_popular_movies", limit=options.pop("limit", 20), skip_backfill=True, without_genres="",
                         state_dir=str(Path(self.temp.name) / "popular"), stdout=self.output, **options)

    def run_anime(self, **options):
        with patch.object(anime, "AnimeAPI", TitledAnimeAPI), \
                patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture-token"}), \
                patch.object(anime.settings, "BASE_DIR", Path(self.temp.name)):
            call_command("import_anime", state_dir=str(Path(self.temp.name) / "anime"), stdout=self.output,
                         limit=20, **options)


@skipUnless(connection.vendor == "postgresql", "Search documents exist only on PostgreSQL")
class OldCommandSearchTests(OldCommandFixtures, TestCase):
    def test_popular_card_is_searchable_right_after_the_import(self):
        FixtureAPI.items[("movie", 1)] = retitle(FixtureAPI.items[("movie", 1)], "quasarpopular")
        self.run_popular()
        movie = Movie.objects.get(wikidata_id="Q1001")
        self.assertTrue(found("quasarpopular", movie))

    def test_popular_filled_card_gets_a_fresh_document(self):
        movie = Movie.objects.create(name="Old name", wikidata_id="Q1001", imdb_id="tt1001")
        popular.refresh_movie_documents([movie.pk])
        self.assertFalse(found("quasarfilled", movie))
        FixtureAPI.items[("movie", 1)] = retitle(FixtureAPI.items[("movie", 1)], "quasarfilled")
        self.run_popular()
        self.assertEqual(Movie.objects.get().pk, movie.pk)
        self.assertTrue(found("quasarfilled", movie))  # A new Russian/German... title of the same card.

    def test_anime_cards_are_searchable_right_after_the_import(self):
        self.run_anime()
        self.assertEqual(Movie.objects.count(), 2)
        for movie in Movie.objects.all():
            with self.subTest(movie=movie.wikidata_id):
                self.assertTrue(found("quasaranime", movie))

    def test_dry_run_writes_no_documents(self):
        self.run_popular(dry_run=True)
        self.run_anime(dry_run=True)
        self.assertFalse(GlobalSearchIndex.objects.exists())


@skipUnless(connection.vendor == "postgresql", "Animation campaigns require PostgreSQL")
class CampaignBatchIndexTests(AnimationFixtures, TestCase):
    def test_a_batch_stopped_halfway_still_indexes_what_it_committed(self):
        self.add_movie(2)
        original = popular.relation_data
        calls = 0

        def stop_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt
            return original(*args)

        with patch.object(popular, "relation_data", stop_second), self.assertRaises(CommandError) as stopped:
            self.run_import(media_type="movie")
        self.assertEqual(stopped.exception.returncode, 130)
        movie = Movie.objects.get()
        self.assertTrue(GlobalSearchIndex.objects.filter(
            content_type=ContentType.objects.get_for_model(Movie), object_id=movie.pk).exists())


def has_document(obj) -> bool:
    return GlobalSearchIndex.objects.filter(
        content_type=ContentType.objects.get_for_model(type(obj)), object_id=obj.pk).exists()


class RelationDocumentsMixin:
    def assert_new_relations_indexed(self, people: set[str], studios: set[str]) -> None:
        self.assertEqual(set(Person.objects.values_list("wikidata_id", flat=True)), people)
        self.assertEqual(set(Studio.objects.values_list("wikidata_id", flat=True)), studios)
        for obj in [*Person.objects.all(), *Studio.objects.all()]:
            with self.subTest(obj=obj.wikidata_id):
                self.assertTrue(has_document(obj))
                self.assertTrue(found(f"en {obj.wikidata_id}", obj))


@skipUnless(connection.vendor == "postgresql", "Search documents exist only on PostgreSQL")
class NewPeopleAndStudiosTests(RelationDocumentsMixin, OldCommandFixtures, TestCase):
    def setUp(self):
        super().setUp()
        FixtureAPI.documents["Q1001"] = entity("Q1001", P31=["Q20650540"], P4947=["1"], P345=["tt1001"],
                                               P725=["Q900"], P272=["Q960"])
        FixtureAPI.documents["Q960"] = entity("Q960")

    def test_popular_movies(self):
        self.run_popular()
        self.assert_new_relations_indexed({"Q900"}, {"Q960"})

    def test_anime(self):
        self.run_anime()
        self.assert_new_relations_indexed({"Q950"}, {"Q960"})

    def test_animation(self):
        self.run_import()
        self.assert_new_relations_indexed({"Q900"}, {"Q960"})

    def test_an_existing_person_keeps_its_document_untouched(self):
        person = Person.objects.create(wikidata_id="Q900")
        self.run_import()
        self.assertFalse(has_document(person))  # Not created by the import: reindex_search's business.
        self.assertTrue(has_document(Studio.objects.get()))


@skipUnless(connection.vendor == "postgresql", "Search documents exist only on PostgreSQL")
class CatalogueRelationDocumentsTests(RelationDocumentsMixin, CatalogueFixtures, TestCase):
    def setUp(self):
        super().setUp()
        CatalogueAPI.documents.update({
            "Q2001": entity("Q2001", P31=["Q5398426"], P4983=["1"], P345=["tt2001"], P161=["Q950"], P272=["Q960"]),
            "Q1001": entity("Q1001", P31=["Q24862"], P4947=["1"], P345=["tt1001"], P495=["Q159"],
                            P57=["Q951"], P272=["Q961"]),
            "Q950": entity("Q950"), "Q951": entity("Q951"), "Q960": entity("Q960"), "Q961": entity("Q961"),
        })

    def test_series(self):
        self.run_import()
        self.assert_new_relations_indexed({"Q950"}, {"Q960"})

    def test_country_movies(self):
        self.run_import("import_country_movies")
        self.assert_new_relations_indexed({"Q951"}, {"Q961"})


class PopularityTests(OldCommandFixtures, TestCase):
    """tmdb_popularity is filled on creation from TMDB details and never replaces a known value."""

    def setUp(self):
        super().setUp()
        for key in list(FixtureAPI.items):
            FixtureAPI.items[key]["popularity"] = 88.5

    def test_popular_movies_new_card(self):
        self.run_popular()
        self.assertEqual(Movie.objects.get().tmdb_popularity, 88.5)

    def test_anime_new_cards(self):
        with patch.object(TitledAnimeAPI, "get", lambda api, url, params=None: (
                {**AnimeFixtureAPI.get(api, url, params), "popularity": 12.25}
                if url.endswith(("/movie/42", "/tv/42")) else AnimeFixtureAPI.get(api, url, params))):
            self.run_anime()
        self.assertEqual(sorted(Movie.objects.values_list("tmdb_popularity", flat=True)), [12.25, 12.25])

    def test_known_value_is_kept_and_zero_counts_as_unknown(self):
        known = Movie.objects.create(name="Known", wikidata_id="Q1001", imdb_id="tt1001", tmdb_popularity=3.5)
        self.run_popular()
        known.refresh_from_db()
        self.assertEqual(known.tmdb_popularity, 3.5)
        Movie.objects.filter(pk=known.pk).update(tmdb_popularity=0)
        self.run_popular(reprocess=True)
        known.refresh_from_db()
        self.assertEqual(known.tmdb_popularity, 88.5)

    def test_invalid_values_leave_the_default(self):
        for value in (-1, float("nan"), True, "7"):
            with self.subTest(value=value):
                self.assertIsNone(popular.tmdb_popularity({"popularity": value}))
        FixtureAPI.items[("movie", 1)]["popularity"] = -1
        self.run_popular()
        self.assertEqual(Movie.objects.get().tmdb_popularity, 0)


@skipUnless(connection.vendor == "postgresql", "Animation campaigns require PostgreSQL")
class CampaignPopularityTests(AnimationFixtures, TestCase):
    def test_animation_new_card_and_its_document(self):
        FixtureAPI.items[("movie", 1)]["popularity"] = 42.5
        self.run_import(media_type="movie")
        movie = Movie.objects.get()
        self.assertEqual(movie.tmdb_popularity, 42.5)
        document = GlobalSearchIndex.objects.get(content_type=ContentType.objects.get_for_model(Movie), object_id=movie.pk)
        self.assertEqual(document.tmdb_popularity, 42.5)
        self.assertEqual(self.summary()["run"], {"examined": 1, "created": 1, "processed": 1})


class StopSignalTests(OldCommandFixtures, TestCase):
    """The old commands stop on SIGTERM like on Ctrl+C, and an interrupted run never exits with 0."""

    def stop_second_title(self, number: int):
        original = popular.relation_data
        calls = 0

        def stop(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                signal.raise_signal(number)
            return original(*args)

        return patch.object(popular, "relation_data", stop)

    def test_popular_sigterm_rolls_back_the_current_card_and_resumes(self):
        self.add_movie(2)
        before = signal.getsignal(signal.SIGTERM)
        with self.stop_second_title(signal.SIGTERM), self.assertRaises(CommandError) as stopped:
            self.run_popular()
        self.assertEqual(stopped.exception.returncode, 143)
        self.assertEqual(Movie.objects.count(), 1)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)  # Handlers are restored.
        self.run_popular()
        self.assertEqual(Movie.objects.count(), 2)

    def test_anime_sigint_exit_code(self):
        before = signal.getsignal(signal.SIGINT)
        with self.stop_second_title(signal.SIGINT), self.assertRaises(CommandError) as stopped:
            self.run_anime()
        self.assertEqual(stopped.exception.returncode, 130)
        self.assertEqual(Movie.objects.count(), 1)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_signals_outside_the_main_thread_are_left_alone(self):
        result = {}

        def run():
            with popular.stopping_signals() as stopped:
                result["stopped"] = stopped

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        self.assertEqual(result["stopped"], {"signal": None})
