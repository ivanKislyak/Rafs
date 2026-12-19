from django.test import SimpleTestCase

from .services.ranking import DEFAULT_SITE_AVG, bayesian_score


class BayesianScoreTests(SimpleTestCase):
    def test_full_data_matches_hand_calculation(self):
        result = bayesian_score(
            rafs_count=1,
            rafs_avg=8,
            imdb_votes=10_000,
            imdb_rating=7.8,
            typical_reviews=2.5,
            site_avg=7.8,
            max_imdb_votes=3_000_000,
        )
        self.assertAlmostEqual(result, 7.86, places=2)

    def test_empty_data_returns_default_site_avg(self):
        result = bayesian_score(
            rafs_count=0,
            rafs_avg=None,
            imdb_votes=None,
            imdb_rating=None,
            typical_reviews=2.5,
            site_avg=None,
            max_imdb_votes=None,
        )
        self.assertAlmostEqual(result, DEFAULT_SITE_AVG, places=2)

    def test_imdb_is_ignored_without_max_votes(self):
        for max_imdb_votes in (None, 0):
            with self.subTest(max_imdb_votes=max_imdb_votes):
                result = bayesian_score(
                    rafs_count=1,
                    rafs_avg=8,
                    imdb_votes=15_000,
                    imdb_rating=7.8,
                    typical_reviews=2.5,
                    site_avg=7.8,
                    max_imdb_votes=max_imdb_votes,
                )
                self.assertAlmostEqual(result, 7.9, places=2)

    def test_imdb_votes_without_rating_are_ignored(self):
        result = bayesian_score(
            rafs_count=0,
            rafs_avg=None,
            imdb_votes=50_000,
            imdb_rating=None,
            typical_reviews=2.5,
            site_avg=7.8,
            max_imdb_votes=3_000_000,
        )
        self.assertAlmostEqual(result, 7.8, places=2)

    def test_score_lies_between_averaged_ratings(self):
        cases = (
            {
                'rafs_count': 1,
                'rafs_avg': 8,
                'imdb_votes': 10_000,
                'imdb_rating': 7.8,
                'typical_reviews': 2.5,
                'site_avg': 7.8,
                'max_imdb_votes': 3_000_000,
            },
            {
                'rafs_count': 5,
                'rafs_avg': 5.0,
                'imdb_votes': 200_000,
                'imdb_rating': 9.2,
                'typical_reviews': 2.5,
                'site_avg': 6.5,
                'max_imdb_votes': 3_000_000,
            },
            {
                'rafs_count': 12,
                'rafs_avg': 9.5,
                'imdb_votes': 500_000,
                'imdb_rating': 4.0,
                'typical_reviews': 2.5,
                'site_avg': 7.0,
                'max_imdb_votes': 3_000_000,
            },
            {
                'rafs_count': 3,
                'rafs_avg': 6.2,
                'imdb_votes': 80_000,
                'imdb_rating': 6.8,
                'typical_reviews': 2.5,
                'site_avg': 8.5,
                'max_imdb_votes': 3_000_000,
            },
        )
        for case in cases:
            with self.subTest(**case):
                result = bayesian_score(**case)
                ratings = (case['rafs_avg'], case['imdb_rating'], case['site_avg'])
                self.assertGreaterEqual(result, min(ratings))
                self.assertLessEqual(result, max(ratings))

    def test_reviews_without_average_are_ignored(self):
        result = bayesian_score(
            rafs_count=2,
            rafs_avg=None,
            imdb_votes=15_000,
            imdb_rating=7.8,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=0,
        )
        self.assertAlmostEqual(result, 7.0, places=2)