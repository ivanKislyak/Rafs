
from movies.models import Movie, Review
from django.db.models import Count, Avg, Max
from django.db import transaction
from math import log10
from decimal import Decimal

DEFAULT_SITE_AVG = 7.5
DEFAULT_TYPICAL_REVIEWS = 1.0
MIN_IMDB_VOTES = 1000
PRIOR_WEIGHT = 2

def bayesian_score(
    rafs_count: int, rafs_avg: Decimal | float | None, 
    imdb_votes: int | None, imdb_rating: Decimal | float | None, 
    *, typical_reviews: float, site_avg: float | None, 
    max_imdb_votes: int | None) -> float:
    """Compute a title's rank score as a weighted average of three opinions.

    The score blends the RAFS review average, the IMDb rating and the site-wide
    average. Each opinion is weighted by how much evidence stands behind it:
    RAFS reviews count one each, IMDb votes are log-scaled relative to the most
    voted title in the catalogue, and since the site-wide average is always given 
    double the weight, search terms with a small amount of data remain close to that value.

    A missing rating means its source is ignored (weight 0) rather than
    treated as a rating of 0. The result always lies between the lowest and
    the highest of the averaged ratings.

    Args:
        rafs_count: Number of RAFS reviews for the title.
        rafs_avg: Average RAFS review rating, or None if there is none.
        imdb_votes: Number of IMDb votes, or None if unknown.
        imdb_rating: IMDb rating, or None if unknown.
        typical_reviews: Average number of reviews per reviewed title on the
            site; the IMDb weight of the most voted title equals this value.
        site_avg: Average rating of all RAFS reviews; DEFAULT_SITE_AVG is used
            when there are no reviews yet.
        max_imdb_votes: Highest IMDb vote count in the catalogue; IMDb is
            ignored when it is None or 0.

    Returns:
        The rank score on the same 0–10 scale as the ratings.
    """
    imdb_votes = imdb_votes if imdb_votes is not None else 0
    max_imdb_votes = max_imdb_votes if max_imdb_votes is not None else 0
    denominator = log10(1 + max_imdb_votes) - log10(MIN_IMDB_VOTES)
    if denominator <= 0:
        imdb_popularity_share = 0
    else:
        imdb_popularity_share = (
            (
                log10(1 + imdb_votes) - log10(MIN_IMDB_VOTES)
                if imdb_votes >= MIN_IMDB_VOTES 
                else 0
            )
            / denominator
        )
    imdb_weight = (typical_reviews * imdb_popularity_share) if imdb_rating is not None else 0
    rafs_weight = rafs_count if rafs_avg is not None else 0
    
    rafs_avg = float(rafs_avg) if rafs_avg is not None else 0.0
    imdb_rating = float(imdb_rating) if imdb_rating is not None else 0.0
    site_avg = float(site_avg) if site_avg is not None else DEFAULT_SITE_AVG

    score = (
        rafs_weight * rafs_avg + imdb_weight * imdb_rating + PRIOR_WEIGHT * site_avg
    ) / (
        rafs_weight + imdb_weight + PRIOR_WEIGHT
    )
    return score


def recalculate_rank_scores():
    """Recalculate rank_score for every movie in the catalogue.

    Computes the site-wide values once per run (typical reviews per reviewed
    title, average review rating, highest IMDb vote count), loads every movie
    with its review count and average in a single query, and scores each one
    with bayesian_score.

    Writes updated values with ``bulk_update`` (in batches of 1000), so model
    signals are not triggered and caches are not invalidated.

    Intended to run as a batch job, for example after the nightly IMDb
    ratings sync.

    Returns:
        int: Number of movies updated.
    """
    movies_with_reviews = Review.objects.values('movie').distinct().count()
    typical_reviews = (Review.objects.count() / movies_with_reviews) if movies_with_reviews else DEFAULT_TYPICAL_REVIEWS
    site_avg = Review.objects.aggregate(all_avg=Avg('avg_rating')).get('all_avg')
    max_imdb_votes = Movie.objects.aggregate(max_imdb=Max('imdb_votes')).get('max_imdb')
    movies = Movie.objects.annotate(
        reviews_qty=Count('reviews'),
        rafs_avg=Avg('reviews__avg_rating')).only(
            'imdb_votes', 'imdb_rating'
        )

    to_update = []
    for movie in movies:
        movie.rank_score = bayesian_score(
            rafs_count=movie.reviews_qty,
            rafs_avg=movie.rafs_avg,
            imdb_votes=movie.imdb_votes,
            imdb_rating=movie.imdb_rating,
            typical_reviews=typical_reviews,
            site_avg=site_avg,
            max_imdb_votes=max_imdb_votes
        )
        to_update.append(movie)
    with transaction.atomic():
        Movie.objects.bulk_update(
            to_update, ['rank_score'], batch_size=1000
        )
    return len(to_update)
