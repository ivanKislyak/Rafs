from django.test import SimpleTestCase, TestCase
from decimal import Decimal
from django.contrib.auth import get_user_model

from .services.ranking import DEFAULT_SITE_AVG, MIN_IMDB_VOTES, bayesian_score, recalculate_rank_scores
from movies.models import Movie, Review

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
        self.assertAlmostEqual(result, 7.85, places=2)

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
                self.assertAlmostEqual(result, 7.87, places=2)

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
    
    def test_max_imdb_votes_less_than_MIN_IMDB_VOTES_return_zero_weight(self):
        less_than_min_votes = MIN_IMDB_VOTES - 1
        result = bayesian_score(
            rafs_count=2,
            rafs_avg=8.6,
            imdb_votes=less_than_min_votes,
            imdb_rating=7.8,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=less_than_min_votes,
        )
        self.assertAlmostEqual(result, 7.8, places=2)

    def test_imdb_votes_less_than_MIN_IMDB_VOTES_return_zero_weight(self):
        result = bayesian_score(
            rafs_count=2,
            rafs_avg=8.6,
            imdb_votes=500,
            imdb_rating=7.8,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=15_000,
        )
        self.assertAlmostEqual(result, 7.8, places=2)

    def test_more_imdb_votes_more_weight(self):
        less_votes = bayesian_score(
            rafs_count=0,
            rafs_avg=None,
            imdb_votes=15_000,
            imdb_rating=7.8,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=5_000_000,
        )

        more_votes = bayesian_score(
            rafs_count=0,
            rafs_avg=None,
            imdb_votes=2_100_000,
            imdb_rating=7.8,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=5_000_000,
        ) 
        self.assertGreater(more_votes, less_votes)

    def test_more_imdb_votes_and_less_rating_better_than_movie_with_less_imdb_votes(self):
        less_votes = bayesian_score(
            rafs_count=0,
            rafs_avg=None,
            imdb_votes=15_000,
            imdb_rating=9.5,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=5_000_000,
        )

        more_votes = bayesian_score(
            rafs_count=0,
            rafs_avg=None,
            imdb_votes=2_100_000,
            imdb_rating=9.2,
            typical_reviews=2.5,
            site_avg=7.0,
            max_imdb_votes=5_000_000,
        ) 
        self.assertGreater(more_votes, less_votes)

class RecalculateRankTests(TestCase):
    def setUp(self):
        # Users
        self.kind_user = get_user_model().objects.create_user(username="kind_user", email="kind_user@example.com")
        self.evil_user = get_user_model().objects.create_user(username="evil_user", email="evil_user@example.com")
        
        # Movies
        self.first_movie = Movie.objects.create(
            name="first_movie",
            imdb_votes=10_000,
            imdb_rating=Decimal('8.7')
        )
        self.second_movie = Movie.objects.create(
            name="second_movie",
            imdb_votes=8_000,
            imdb_rating=Decimal('6.7')
        )
        self.third_movie = Movie.objects.create(name="third_movie")
        self.fourth_movie = Movie.objects.create(
            name="fourth_movie",
            imdb_votes=12_000,
            imdb_rating=Decimal('7.6')
        )
        self.fifth_movie = Movie.objects.create(
            name="fifth_movie",
            imdb_votes=12_000,
            imdb_rating=Decimal('4.0')
        )
        
        # Reviews
        self.kind_for_first_movie = Review.objects.create(
            user=self.kind_user, 
            movie=self.first_movie, 
            rating=Decimal("8.9")
        )
        self.evil_for_first_movie = Review.objects.create(
            user=self.evil_user, 
            movie=self.first_movie, 
            rating=Decimal("5.9")
        )
        self.evil_for_second_movie = Review.objects.create(
            user=self.evil_user, 
            movie=self.second_movie, 
            rating=Decimal("4.0")
        )

        # Tools
        self.titles = (
            self.first_movie, self.second_movie, self.third_movie,
            self.fourth_movie, self.fifth_movie
        )
    
    def test_returns_the_number_of_updated_movies(self):
        self.assertEqual(recalculate_rank_scores(), len(self.titles))

    def test_all_movies_have_been_assigned_a_rank_score(self):
        recalculate_rank_scores()
        for title in self.titles:
            title.refresh_from_db()
            with self.subTest(title=title):
                self.assertIsNotNone(title.rank_score)
        
    def test_a_mediocre_movie_gets_an_average_rating_on_the_site(self):
        recalculate_rank_scores()
        self.third_movie.refresh_from_db()
        self.assertAlmostEqual(self.third_movie.rank_score, 6.27, places=2)

    def test_IMDb_if_there_are_no_reviews_on_the_site(self):
        Review.objects.all().delete() # we should delete all data
        recalculate_rank_scores()
        self.fourth_movie.refresh_from_db()
        self.fifth_movie.refresh_from_db()
        self.assertGreater(
            self.fourth_movie.rank_score,
            self.fifth_movie.rank_score)


    def test_restarting_doesnt_change_anything(self):
        # Step 1
        recalculate_rank_scores()
        rank_score_values = []
        for title in self.titles:
            title.refresh_from_db()
            rank_score_values.append(title.rank_score)
        
        # Step 2
        recalculate_rank_scores()
        for title, value in zip(self.titles, rank_score_values):
            title.refresh_from_db()
            with self.subTest(title=title, value=value):
                self.assertEqual(title.rank_score, value)