"""schema.org data of a title page (JSON-LD): Movie or TVSeries."""

from collections.abc import Iterable

from django.urls import reverse
from django.utils.html import strip_tags
from django.utils.text import Truncator

from core.seo import PUBLIC_ORIGIN, public_image_url
from movies.models import Movie, TmdbType
from movies.services.people import CreditRow

# Wikidata types of series, for the few titles without a TMDB record.
SERIES_TYPES = frozenset({
    "Q5398426",    # television series
    "Q1259759",    # miniseries
    "Q3297186",    # limited series
    "Q526877",     # web series
    "Q63952888",   # anime television series
    "Q117467246",  # animated television series
    "Q581714",     # animated series
    "Q113671041",  # original net animation series
    "Q117467240",  # animated web series
})
DESCRIPTION_LENGTH = 500
ACTORS_LIMIT = 12


def is_series(movie: Movie) -> bool:
    if movie.tmdb_type:
        return movie.tmdb_type == TmdbType.TV
    return movie.type_of_work is not None and movie.type_of_work.wikidata_id in SERIES_TYPES


def movie_json_ld(movie: Movie, credits: Iterable[CreditRow]) -> dict:
    """Built only from what the page has already loaded, so it adds no queries.

    ``movie`` carries reviews_count and review_avg_rating (movies.views.movie_detail). The rating is the one
    RAFS users gave, the same number the page shows; IMDb ratings must never get here.
    """
    series = is_series(movie)
    data = {
        "@context": "https://schema.org",
        "@type": "TVSeries" if series else "Movie",
        "name": movie.safe_translation_getter("wikidata_name") or movie.name,
        "url": PUBLIC_ORIGIN + reverse("movies:detail", args=[movie.pk]),
    }
    description = strip_tags(movie.safe_translation_getter("wikidata_description") or movie.description).strip()
    if description:
        data["description"] = Truncator(description).chars(DESCRIPTION_LENGTH)
    if movie.cover and movie.image_exists:
        data["image"] = public_image_url(movie.cover.url)
    elif movie.cover_url:
        data["image"] = public_image_url(movie.cover_url)
    if movie.year:
        data["startDate" if series else "datePublished"] = str(movie.year)
    if movie.runtime_minutes and not series:  # schema.org has no duration for a series
        data["duration"] = f"PT{movie.runtime_minutes}M"

    people = {row.role.key: row.people for row in credits}
    for key, limit in (("director", None), ("actor", ACTORS_LIMIT)):
        if people.get(key):
            data[key] = [
                {"@type": "Person", "name": person.display_name,
                 "url": PUBLIC_ORIGIN + reverse("people:detail", args=[person.pk])}
                for person in people[key][:limit]
            ]

    same_as = []
    if movie.wikidata_id:
        same_as.append(f"https://www.wikidata.org/wiki/{movie.wikidata_id}")
    if movie.tmdb_id:
        same_as.append(f"https://www.themoviedb.org/{movie.tmdb_type}/{movie.tmdb_id}")
    if same_as:
        data["sameAs"] = same_as

    if movie.reviews_count:
        data["aggregateRating"] = {
            "@type": "AggregateRating",
            "ratingValue": float(movie.avg_rating),
            "ratingCount": movie.reviews_count,
            "bestRating": 10,
            "worstRating": 0,
        }
    return data
