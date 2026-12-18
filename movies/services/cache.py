# movies/services/cache.py – новый файл рядом с liked_titles.py.
from django.core.cache import cache
from django.db.models import Avg, Count, F

from movies.models import Movie, Review

CACHE_TIMEOUT = 600
TOP_SIZE = 50
TOP_MOVIES_KEY = "home:top-movies"


def movie_stats_key(movie_id):
    return f"movie:{movie_id}:stats"

def round_decimal_field(record, field):
    record[field] = round(float(record[field]), 1) if record[field] is not None else None

def top_movies(limit=10):
    data = cache.get(TOP_MOVIES_KEY)
    if data is None:
        data = list(
            Movie.objects
            .annotate(reviews_count=Count("reviews"), avg_rating=Avg("reviews__avg_rating"))
            .filter(reviews_count__gt=0, avg_rating__gte=8)
            .order_by('-reviews_count', F("imdb_rating").desc(nulls_last=True), F("avg_rating").desc(nulls_last=True), "name")
            .values("id", "name", "reviews_count", "avg_rating")[:TOP_SIZE])
        for record in data:
            round_decimal_field(record, "avg_rating")
        cache.set(TOP_MOVIES_KEY, data, timeout=CACHE_TIMEOUT)
    return data[:limit]

def movie_stats(movie_id):
    movie_cache_key = movie_stats_key(movie_id)
    data = cache.get(movie_cache_key)
    if data is None:
        data = Movie.objects.annotate(reviews_count=Count("reviews"), avg_rating=Avg("reviews__avg_rating")).values("reviews_count", "avg_rating").get(pk=movie_id)
        round_decimal_field(data, "avg_rating")
        cache.set(movie_cache_key, data, timeout=CACHE_TIMEOUT)
    return data

def invalidate_movie(movie_id):
    cache.delete_many([movie_stats_key(movie_id), TOP_MOVIES_KEY])
