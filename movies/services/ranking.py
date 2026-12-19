
from movies.models import Movie, Review
from django.db.models import Count, Avg, Max
from django.db import transaction
from math import log10
from decimal import Decimal

DEFAULT_SITE_AVG = 7.5

def bayesian_score(
    rafs_count: int, rafs_avg: Decimal | float | None, 
    imdb_votes: int | None, imdb_rating: Decimal | float | None, 
    *, typical_reviews: float, site_avg: float | None, 
    max_imdb_votes: int | None) -> float:
    
    imdb_votes = imdb_votes if imdb_votes is not None else 0
    max_imdb_votes = max_imdb_votes if max_imdb_votes is not None else 0

    imdb_popularity_share = (log10(1 + imdb_votes) / log10(1 + max_imdb_votes)) if max_imdb_votes > 0 else 0
    imdb_weight = (typical_reviews * imdb_popularity_share) if imdb_rating is not None else 0
    rafs_weight = rafs_count if rafs_avg is not None else 0
    
    rafs_avg = float(rafs_avg) if rafs_avg is not None else 0.0
    imdb_rating = float(imdb_rating) if imdb_rating is not None else 0.0
    site_avg = float(site_avg) if site_avg is not None else DEFAULT_SITE_AVG

    score = (
        rafs_weight * rafs_avg + imdb_weight * imdb_rating + 1 * site_avg
    ) / (
        rafs_weight + imdb_weight + 1
    )
    return score


def recalculate_rank_scores():
    movies_with_reviews = Review.objects.values('movie').distinct().count()
    typical_reviews = (Review.objects.count() / movies_with_reviews) if movies_with_reviews else 0.0 
    site_avg = Review.objects.aggregate(all_avg=Avg('avg_rating')).get('all_avg')
    max_imdb_votes = Movie.objects.aggregate(max_imdb=Max('imdb_votes')).get('max_imdb')
    movies = Movie.objects.annotate(
        reviews_qty=Count('reviews'),
        rafs_avg=Avg('reviews__avg_rating')).only(
            'imdb_votes', 'imdb_rating'
        )

    for movie in movies:
        movie.score = bayesian_score(
            movie.reviews_qty, movie.rafs_avg,
            movie.imdb_votes, movie.imdb_rating,
            typical_reviews=typical_reviews,
            site_avg=site_avg,
            max_imdb_votes=max_imdb_votes
        )