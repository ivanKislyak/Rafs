from collections import defaultdict
import csv
from decimal import Decimal

from django.core.cache import cache
from django.db import transaction

from movies.models import Movie
from movies.services.cache import TOP_MOVIES_KEY
from movies.values import Rating

DATASET_RATING_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"


def parse_rating_row(row: dict[str, str]) -> tuple[str, Decimal, int] | None:
    """Parses a single line from a TSV file into (imdb_id, rating, votes) or returns None if the line is corrupted or contains \\N"""
    imdb_id, rating, votes = (row.get(k, None) for k in ('tconst', 'averageRating', 'numVotes'))
    if {None, "", "\\N"} & {imdb_id, rating, votes}:
        return None

    try:
        rating = Rating(rating).value
        votes = int(votes)
        if votes < 0: 
            return None
    except ValueError:
        return None

    return (imdb_id, rating, votes)


def sync_imdb_ratings(file_obj, *, dry_run: bool = False) -> dict[str, int]:
    """Reads an open TSV text stream and updates the imdb_rating and imdb_votes fields for matching movies"""
    movies = Movie.objects.filter(imdb_id__isnull=False).only("id", "imdb_id", "imdb_rating", "imdb_votes")
    movies_by_imdb = defaultdict(list)
    for movie in movies:
        movies_by_imdb[movie.imdb_id].append(movie)
    
    examined = matched = skipped = 0
    to_update = []

    reader = csv.DictReader(file_obj, delimiter="\t")
    for row in reader:
        examined += 1
        if row.get("tconst") not in movies_by_imdb:
            continue

        parsed = parse_rating_row(row=row)
        if parsed is None:
            skipped += 1
            continue

        imdb_id, rating, votes = parsed
        for movie in movies_by_imdb[imdb_id]:
            matched += 1
            if movie.imdb_rating != rating or movie.imdb_votes != votes:
                movie.imdb_rating = rating
                movie.imdb_votes = votes
                to_update.append(movie)

    if not dry_run and to_update:
        with transaction.atomic():
            Movie.objects.bulk_update(
                to_update, ["imdb_rating", "imdb_votes"], batch_size=1000
            )
        # bulk_update sends no signals, so movies/cache_signals.py does not reset the top.
        cache.delete(TOP_MOVIES_KEY)

    return {
        'examined': examined,
        'matched': matched,
        'updated': len(to_update),
        'skipped': skipped,
    }