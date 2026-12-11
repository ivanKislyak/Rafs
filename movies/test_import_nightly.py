"""Nightly import readiness: search documents, popularity, stop signals, the recent window.

Fixture HTTP and isolated test databases only; never TMDB, Wikidata or production data.
"""
import copy
import io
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
from movies.services.search import search_documents
from movies.test_import_animation import FixtureAPI, ImportFixtures as AnimationFixtures
from movies.test_import_anime import FixtureAPI as AnimeFixtureAPI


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
