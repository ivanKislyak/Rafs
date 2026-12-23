"""The recalculate_rank_scores management command, run as cron and import_daily run it."""

import io
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase

from movies.models import Movie


class RecalculateRankScoresCommandTests(TestCase):
    def test_every_title_gets_a_score_and_the_count_is_printed(self):
        rated = Movie.objects.create(name="Rated", imdb_rating=Decimal("8.1"), imdb_votes=250_000)
        unrated = Movie.objects.create(name="Unrated")
        self.assertIsNone(rated.rank_score)

        out = io.StringIO()
        call_command("recalculate_rank_scores", stdout=out)

        self.assertEqual(out.getvalue().strip(), "Recalculated: 2 titles")
        rated.refresh_from_db()
        unrated.refresh_from_db()
        self.assertIsNotNone(rated.rank_score)
        self.assertIsNotNone(unrated.rank_score)
        # IMDb evidence lifts the rated title above the one with no ratings at all.
        self.assertGreater(rated.rank_score, unrated.rank_score)

    def test_empty_catalogue_prints_zero(self):
        out = io.StringIO()
        call_command("recalculate_rank_scores", stdout=out)
        self.assertEqual(out.getvalue().strip(), "Recalculated: 0 titles")
