from collections import defaultdict
import csv
from decimal import Decimal, InvalidOperation

from django.db import transaction

from movies.models import Movie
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

