import gzip
import io
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from movies.models import Movie
from movies.services.cache import TOP_MOVIES_KEY
from movies.services.imdb_ratings import DATASET_RATING_URL, parse_rating_row, sync_imdb_ratings

HEADER = "tconst\taverageRating\tnumVotes\n"


def row(tconst: str | None = "tt0000001", rating: str | None = "7.5", votes: str | None = "100") -> dict:
    return {"tconst": tconst, "averageRating": rating, "numVotes": votes}


class ParseRatingRowTests(SimpleTestCase):
    def test_valid_row(self):
        self.assertEqual(parse_rating_row(row()), ("tt0000001", Decimal("7.5"), 100))

    def test_bounds_are_valid(self):
        self.assertEqual(parse_rating_row(row(rating="0", votes="0")), ("tt0000001", Decimal("0.0"), 0))
        self.assertEqual(parse_rating_row(row(rating="10")), ("tt0000001", Decimal("10.0"), 100))

    def test_missing_values(self):
        for field in ("tconst", "rating", "votes"):
            for value in ("\\N", "", None):
                with self.subTest(field=field, value=value):
                    self.assertIsNone(parse_rating_row(row(**{field: value})))
        self.assertIsNone(parse_rating_row({}))

    def test_invalid_values(self):
        for fields in ({"rating": "10.1"}, {"rating": "-0.1"}, {"rating": "NaN"}, {"rating": "good"},
                       {"votes": "-1"}, {"votes": "many"}):
            with self.subTest(**fields):
                self.assertIsNone(parse_rating_row(row(**fields)))


class SyncImdbRatingsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.same = Movie.objects.create(
            name="Same", imdb_id="tt0000001", imdb_rating=Decimal("7.5"), imdb_votes=100)
        self.changed = Movie.objects.create(
            name="Changed", imdb_id="tt0000002", imdb_rating=Decimal("6.0"), imdb_votes=50)
        self.broken = Movie.objects.create(name="Broken", imdb_id="tt0000003")
        self.tsv = HEADER + (
            "tt0000001\t7.5\t100\n"
            "tt0000002\t6.4\t70\n"
            "tt0000003\t\\N\t5\n"
            "tt9999999\t9.9\t999\n"
        )
        cache.set(TOP_MOVIES_KEY, ["cached top"])

    def test_updates_only_changed_movies(self):
        with patch.object(Movie.objects, "bulk_update", wraps=Movie.objects.bulk_update) as bulk_update:
            stats = sync_imdb_ratings(io.StringIO(self.tsv))

        self.assertEqual(stats, {"examined": 4, "matched": 2, "updated": 1, "skipped": 1})
        self.assertEqual(bulk_update.call_args.args[0], [self.changed])
        self.changed.refresh_from_db()
        self.assertEqual((self.changed.imdb_rating, self.changed.imdb_votes), (Decimal("6.4"), 70))
        self.broken.refresh_from_db()
        self.assertIsNone(self.broken.imdb_rating)
        self.assertIsNone(cache.get(TOP_MOVIES_KEY))

    def test_dry_run_writes_nothing(self):
        stats = sync_imdb_ratings(io.StringIO(self.tsv), dry_run=True)

        self.assertEqual(stats["updated"], 1)
        self.changed.refresh_from_db()
        self.assertEqual((self.changed.imdb_rating, self.changed.imdb_votes), (Decimal("6.0"), 50))
        self.assertEqual(cache.get(TOP_MOVIES_KEY), ["cached top"])

    def test_cache_stays_when_nothing_changed(self):
        stats = sync_imdb_ratings(io.StringIO(HEADER + "tt0000001\t7.5\t100\n"))

        self.assertEqual(stats["updated"], 0)
        self.assertEqual(cache.get(TOP_MOVIES_KEY), ["cached top"])

    def test_command_downloads_with_a_timeout(self):
        response = io.BytesIO(gzip.compress(self.tsv.encode()))
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            call_command("sync_imdb_ratings", stdout=io.StringIO())

        urlopen.assert_called_once_with(DATASET_RATING_URL, timeout=60)
        self.changed.refresh_from_db()
        self.assertEqual(self.changed.imdb_votes, 70)
