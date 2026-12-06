"""Global search: candidates from full text OR trigrams, ordered by one combined score.

How a query is processed:
1. It is normalized like the index (services/search_text.py): "Тёмный  Рыцарь!" -> "темный рыцарь".
2. Candidates are rows that match the full-text query (morphology, prefix of the
   last word, descriptions, cast) OR whose search_title is trigram-similar to the
   query (typos, Ukrainian titles, diacritics). Queries shorter than
   TRIGRAM_MIN_QUERY_LENGTH use the full-text prefix only.
3. A Latin-only query is also tried converted to the Russian layout ("gbkf" ->
   "пила"); matches of that variant score LAYOUT_WEIGHT times less.
4. Every candidate gets the score below; the API orders by it.

score = FTS_WEIGHT * ts_rank
      + TRIGRAM_WEIGHT * word_similarity(query, search_title)
      + POPULARITY_WEIGHT * popularity scaled to 0..1
      + EXACT_MATCH_WEIGHT * (query equals a whole title, optionally plus the year)
      + TYPE_WEIGHTS[type of the result]
"""

import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.search import SearchQuery, SearchRank, TrigramWordSimilarity
from django.db import connection, transaction
from django.db.models import Case, F, FloatField, Q, QuerySet, TextField, Value, When
from django.db.models.expressions import Combinable
from django.db.models.functions import Coalesce, Concat, Greatest, Least, Ln, StrIndex
from django.db.models.lookups import GreaterThan

from accounts.models import User
from movies.models import GlobalSearchIndex, Movie, Playlist, Review
from movies.movie_models import Person, Studio
from movies.services.search_text import SEARCH_TITLE_SEPARATOR, convert_keyboard_layout, normalize_search_text


# --- Score weights and thresholds: tune here, the tests in movies/test_search_quality.py
# --- pin the expected order of real queries.

# ts_rank of the full-text match, squashed to 0..1 by rank / (rank + 1). Rewards
# matched words in the title (weight A) over the description and cast (B, C, D)
# and understands word forms ("мстителей" -> "Мстители").
FTS_WEIGHT = 0.75
# word_similarity(query, search_title), 0..1: share of the query's trigrams found in
# the closest stretch of any title. Lets "интерстелар" find "Интерстеллар".
TRIGRAM_WEIGHT = 1.0
# ln(1 + popularity) / ln(1 + POPULARITY_SCALE), capped at 1. Among similar matches
# the well-known title or person wins ("матр" -> "Матрица" (1999) before sequels).
POPULARITY_WEIGHT = 0.8
# Popularity that already earns the full POPULARITY_WEIGHT. TMDB popularity of
# titles: median 2.6, 99th percentile 50, the top titles 1000+.
POPULARITY_SCALE = 1000.0
# The same for people and studios, whose popularity is the sum over all their
# titles (services/search_index.py), so their numbers run far higher than one
# title's: 99th percentile of people is about 2100.
CREDITS_POPULARITY_SCALE = 300000.0
# The normalized query equals one whole title or name ("1+1", "Амели"), or a title
# followed by the release year ("маска 1994").
EXACT_MATCH_WEIGHT = 0.6
# Added by result type.
# - People and studios: 125 thousand names, so a typo query matches some namesake
#   by trigrams; a small penalty keeps a weak name match below the titles.
# - Playlists have no popularity at all; without a bonus any title outranks them.
# - Reviews: long texts that match anything; they go below the cards.
TYPE_WEIGHTS: dict[type, float] = {
    Movie: 0.0,
    Person: -0.1,
    Studio: -0.1,
    Playlist: 0.5,
    User: 0.0,
    Review: -0.5,
}
# Multiplier for matches of the query converted from the English to the Russian
# layout: below 1 so that a real English match wins over a conversion accident.
LAYOUT_WEIGHT = 0.8
# Minimum word_similarity for a trigram candidate (pg_trgm.word_similarity_threshold).
# Lower finds more typos but lets in more noise; "матрца" -> "матрица" scores 0.71.
TRIGRAM_THRESHOLD = 0.5
# Queries with fewer letters and digits than this are matched by prefix only:
# trigrams of one or two characters match almost every title.
TRIGRAM_MIN_QUERY_LENGTH = 3
# The unfinished last word of a multi-word query is a prefix only from this many
# characters: "spider m" -> "m:*" matched every word starting with m (slow and
# noisy). A one-word query keeps its prefix at any length ("b", "ма").
LAST_WORD_PREFIX_MIN_LENGTH = 2

# Full-text configurations the index is built with; "simple" holds the Ukrainian
# and Kazakh titles and every name of people and studios, without stemming.
TEXT_SEARCH_CONFIGS = ("english", "russian", "spanish", "german", "simple")
_YEAR = re.compile(r"(18|19|20)\d\d")


@dataclass(frozen=True)
class QueryVariant:
    """One spelling of the query: as typed, or converted from the other keyboard layout."""

    normalized: str
    words: tuple[str, ...]
    use_trigrams: bool
    # "маска 1994" -> title "маска" + year "1994" for the exact-match bonus.
    title_without_year: str | None
    year: str | None


def parse_query_variant(text: str) -> QueryVariant | None:
    normalized = normalize_search_text(text)
    words = tuple(normalized.split())
    if not words:
        return None
    letters_and_digits = sum(len(word) for word in words)
    title_without_year = year = None
    if len(words) > 1 and _YEAR.fullmatch(words[-1]):
        title_without_year, year = " ".join(words[:-1]), words[-1]
    return QueryVariant(
        normalized=normalized,
        words=words,
        use_trigrams=letters_and_digits >= TRIGRAM_MIN_QUERY_LENGTH,
        title_without_year=title_without_year,
        year=year,
    )


def parse_query(raw_query: str) -> list[tuple[QueryVariant, float]]:
    """The query as typed (weight 1) and, if Latin-only, its Russian-layout twin."""
    variants: list[tuple[QueryVariant, float]] = []
    typed = parse_query_variant(raw_query)
    if typed is None:
        return variants
    variants.append((typed, 1.0))
    converted_text = convert_keyboard_layout(raw_query)
    if converted_text is not None:
        converted = parse_query_variant(converted_text)
        if converted is not None and converted.normalized != typed.normalized:
            variants.append((converted, LAYOUT_WEIGHT))
    return variants


def build_text_query(words: tuple[str, ...]) -> SearchQuery:
    """Every word must match; only the last one may be unfinished.

    Full words are stemmed by each language config ("мстителей" -> "мстител").
    The last word also matches as a raw prefix in "simple" ("ходяч" -> "ходячие"),
    so it is not stemmed first: a stemmed prefix ("пилы" -> "пил:*") would match
    "Пилигрим". A one-letter last word after other words gets no prefix at all
    (LAST_WORD_PREFIX_MIN_LENGTH). Words hold only letters and digits
    (normalize_search_text), so they are safe inside a raw tsquery.
    """
    *head, last = words
    use_prefix = not head or len(last) >= LAST_WORD_PREFIX_MIN_LENGTH
    last_prefix = SearchQuery(f"{last}:*", config="simple", search_type="raw")
    combined = None
    for config in TEXT_SEARCH_CONFIGS:
        last_term = SearchQuery(last, config=config, search_type="raw")
        if use_prefix:
            last_term |= last_prefix
        if head:
            per_config = SearchQuery(" & ".join(head), config=config, search_type="raw") & last_term
        else:
            per_config = last_term
        combined = per_config if combined is None else combined | per_config
    return combined


def _title_line(text: str) -> Value:
    return Value(f"{SEARCH_TITLE_SEPARATOR}{text}{SEARCH_TITLE_SEPARATOR}")


def _exact_match(variant: QueryVariant) -> Case:
    padded_title = Concat(
        Value(SEARCH_TITLE_SEPARATOR),
        Coalesce(F("search_title"), Value(""), output_field=TextField()),
        Value(SEARCH_TITLE_SEPARATOR),
        output_field=TextField(),
    )
    whens = [When(GreaterThan(StrIndex(padded_title, _title_line(variant.normalized)), 0), then=Value(1.0))]
    if variant.title_without_year:
        whens.append(When(
            GreaterThan(StrIndex(padded_title, _title_line(variant.title_without_year)), 0),
            search_vector=SearchQuery(variant.year, config="simple", search_type="raw"),
            then=Value(1.0),
        ))
    return Case(*whens, default=Value(0.0), output_field=FloatField())


def _variant_parts(variant: QueryVariant) -> tuple[Q, Combinable, Combinable, Combinable]:
    """(candidate filter, full-text rank, trigram similarity, exact match) of one variant."""
    text_query = build_text_query(variant.words)
    candidates = Q(search_vector=text_query)
    if variant.use_trigrams:
        candidates |= Q(search_title__trigram_word_similar=variant.normalized)
        similarity = Coalesce(
            TrigramWordSimilarity(Value(variant.normalized), "search_title"), Value(0.0),
            output_field=FloatField(),
        )
    else:
        similarity = Value(0.0)
    rank = SearchRank(F("search_vector"), text_query)
    text_rank = rank / (rank + Value(1.0))
    return candidates, text_rank, similarity, _exact_match(variant)


def _best_of(values: list[Combinable]) -> Combinable:
    return values[0] if len(values) == 1 else Greatest(*values, output_field=FloatField())


def _popularity_score() -> Combinable:
    credits_types = ContentType.objects.get_for_models(Person, Studio).values()
    scale = Case(
        When(content_type_id__in=[content_type.pk for content_type in credits_types],
             then=Value(math.log1p(CREDITS_POPULARITY_SCALE))),
        default=Value(math.log1p(POPULARITY_SCALE)),
        output_field=FloatField(),
    )
    scaled = Ln(Greatest(F("tmdb_popularity"), Value(0.0)) + Value(1.0)) / scale
    return Least(scaled, Value(1.0), output_field=FloatField())


def _type_score() -> Case:
    content_types = ContentType.objects.get_for_models(*TYPE_WEIGHTS)
    return Case(
        *(When(content_type_id=content_types[model].pk, then=Value(weight)) for model, weight in TYPE_WEIGHTS.items()),
        default=Value(0.0),
        output_field=FloatField(),
    )


def search_documents(raw_query: str) -> QuerySet[GlobalSearchIndex]:
    """Matching index rows annotated with ``rank`` (the combined score), best first."""
    variants = parse_query(raw_query)
    if not variants:
        return GlobalSearchIndex.objects.none()

    candidates = Q()
    text_ranks: list[Combinable] = []
    similarities: list[Combinable] = []
    exact_matches: list[Combinable] = []
    for variant, weight in variants:
        variant_candidates, text_rank, similarity, exact = _variant_parts(variant)
        candidates |= variant_candidates
        factor = Value(weight)
        text_ranks.append(text_rank if weight == 1.0 else text_rank * factor)
        similarities.append(similarity if weight == 1.0 else similarity * factor)
        exact_matches.append(exact if weight == 1.0 else exact * factor)

    score = (
        Value(FTS_WEIGHT) * _best_of(text_ranks)
        + Value(TRIGRAM_WEIGHT) * _best_of(similarities)
        + Value(POPULARITY_WEIGHT) * _popularity_score()
        + Value(EXACT_MATCH_WEIGHT) * _best_of(exact_matches)
        + _type_score()
    )
    return (
        GlobalSearchIndex.objects.filter(candidates)
        .annotate(rank=score)
        .order_by("-rank", "-tmdb_popularity", "pk")
    )


def uses_trigrams(raw_query: str) -> bool:
    return any(variant.use_trigrams for variant, _weight in parse_query(raw_query))


@contextmanager
def trigram_threshold() -> Iterator[None]:
    """Run the search queries with TRIGRAM_THRESHOLD as the pg_trgm cut-off.

    The trigram index filters by the pg_trgm.word_similarity_threshold setting, not
    by a value in the query. SET LOCAL keeps the change inside this transaction,
    so other queries on the same connection keep the default.
    """
    if connection.vendor != "postgresql":
        yield
        return
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('pg_trgm.word_similarity_threshold', %s, true)",
                [str(TRIGRAM_THRESHOLD)],
            )
        yield
