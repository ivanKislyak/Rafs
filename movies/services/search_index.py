import logging

from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.search import SearchVector
from django.db import transaction
from django.db.models import FloatField, Model, OuterRef, Prefetch, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from accounts.models import User
from movies.models import GlobalSearchIndex, Movie, Playlist, Review
from movies.movie_models import Country, Genre, Person, Studio, TypeOfWork
from movies.services.search_text import build_search_title


BATCH_SIZE = 1000
ENGLISH_TRANSLATIONS_ATTR = "_search_english_translations"
RUSSIAN_TRANSLATIONS_ATTR = "_search_russian_translations"
SPANISH_TRANSLATION_ATTR = "_search_spanish_translations"
GERMAN_TRANSLATION_ATTR = "_search_german_translations"

prefetch_trans_attr = [
    ENGLISH_TRANSLATIONS_ATTR, RUSSIAN_TRANSLATIONS_ATTR, 
    SPANISH_TRANSLATION_ATTR, GERMAN_TRANSLATION_ATTR]
prefetch_lang_code = ["en", "ru", "es", "de"]
prefetch_languages = ["english", "russian", "spanish", "german"]

# Languages PostgreSQL has no text search config for: their titles go into the
# vector with the "simple" config (no stemming) and into search_title.
UKRAINIAN_TRANSLATION_ATTR = "_search_ukrainian_translations"
KAZAKH_TRANSLATION_ATTR = "_search_kazakh_translations"
simple_trans_attr = [UKRAINIAN_TRANSLATION_ATTR, KAZAKH_TRANSLATION_ATTR]
simple_lang_code = ["uk", "kk"]
# People and studios: every translation at once, for names in all languages.
ALL_TRANSLATIONS_ATTR = "_search_all_translations"
# Roles through which a person's popularity is summed over their titles.
PERSON_ROLE_FIELDS = ("actors", "director", "screenwriter", "producer", "composer")

logger = logging.getLogger(__name__)

# Auxiliary functions
def _clean_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _join_unique(values):
    unique_values = []
    seen = set()

    for value in values:
        text = _clean_text(value)
        key = text.casefold()
        if not text or key in seen:
            continue

        seen.add(key)
        unique_values.append(text)

    return " ".join(unique_values)


def _translation_prefetch(lookup, model, trans_attr: str, lang_code: str):
    translation_model = model._parler_meta.root_model
    translations = translation_model.objects.filter(language_code=lang_code)
    return Prefetch(
        lookup,
        queryset=translations,
        to_attr=trans_attr,
    )


def _lang_value(instance, field_name, trans_attr: str):
    translations = getattr(instance, trans_attr, ())
    if not translations:
        return ""
    return _clean_text(getattr(translations[0], field_name, ""))


def _lang_named_queryset(model, trans_attr: str, lang_code: str):
    return model.objects.only("pk", "wikidata_id").prefetch_related(
        _translation_prefetch("translations", model, trans_attr, lang_code=lang_code)
    )


def _all_translations_prefetch(model: type[Model]) -> Prefetch:
    return Prefetch(
        "translations",
        queryset=model._parler_meta.root_model.objects.order_by("pk"),
        to_attr=ALL_TRANSLATIONS_ATTR,
    )


def _all_names(instance: Model, field_name: str) -> list[str]:
    return [_clean_text(getattr(item, field_name, "")) for item in getattr(instance, ALL_TRANSLATIONS_ATTR, ())]


def _titles_popularity(movie_field: str, target: str) -> Coalesce:
    """Sum of tmdb_popularity of the titles linked to the outer row through one M2M field."""
    through = Movie._meta.get_field(movie_field).remote_field.through
    totals = (
        through.objects.filter(**{f"{target}_id": OuterRef("pk")})
        .values(f"{target}_id")
        .annotate(total=Sum("movie__tmdb_popularity"))
        .values("total")
    )
    return Coalesce(Subquery(totals, output_field=FloatField()), Value(0.0))


def _person_popularity() -> Coalesce:
    # A person in two roles of one title counts it twice: cheap, and only a ranking hint.
    total = None
    for field_name in PERSON_ROLE_FIELDS:
        part = _titles_popularity(field_name, "person")
        total = part if total is None else total + part
    return total


def _lock_sources(model: type[Model], object_ids: list) -> None:
    """Row-lock the source objects of a refresh until its transaction ends.

    Two refreshes of one object (reindex_search and the playlist signal, or a staff
    import) then run one after the other, and the second reads the newest data and
    replaces the first one's document. Without it the second saw the first one's
    fresh row, skipped the object, and a stale document stayed.
    NO KEY: inserting a review or a playlist item that points to the object only
    needs a key-share lock, so it does not wait for the refresh.
    Locks in pk order, so two batches cannot deadlock.
    """
    list(
        model.objects.filter(pk__in=object_ids).order_by("pk")
        .select_for_update(no_key=True).values_list("pk", flat=True)
    )


def _simple_vector(text: str, weight: str = "A") -> SearchVector:
    return SearchVector(Value(text), weight=weight, config="simple")


def _build_search_vector(text_a="", text_b="", text_c="", text_d="", config_lang="english"):
    return (
        SearchVector(Value(text_a), weight="A", config=config_lang)
        + SearchVector(Value(text_b), weight="B", config=config_lang)
        + SearchVector(Value(text_c), weight="C", config=config_lang)
        + SearchVector(Value(text_d), weight="D", config=config_lang)
    )

# Global Prefetch
global_prefetch = []

for attr, lang_code in zip(prefetch_trans_attr, prefetch_lang_code):
    sfx = f"_{lang_code}"

    global_prefetch.extend(
        [
            _translation_prefetch("translations", Movie, attr, lang_code=lang_code),
            _translation_prefetch("type_of_work__translations", TypeOfWork, attr, lang_code=lang_code
            ),
            Prefetch(
                "genres",
                queryset=_lang_named_queryset(Genre, attr, lang_code=lang_code),
                to_attr=f"_search_genres{sfx}",
            ),
            Prefetch(
                "actors",
                queryset=_lang_named_queryset(Person, attr, lang_code=lang_code),
                to_attr=f"_search_actors{sfx}",
            ),
            Prefetch(
                "countries",
                queryset=_lang_named_queryset(Country, attr, lang_code=lang_code),
                to_attr=f"_search_countries{sfx}",
            ),
            Prefetch(
                "studio",
                queryset=_lang_named_queryset(Studio, attr, lang_code=lang_code),
                to_attr=f"_search_studios{sfx}",
            ),
            Prefetch(
                "director",
                queryset=_lang_named_queryset(Person, attr, lang_code=lang_code),
                to_attr=f"_search_directors{sfx}",
            ),
            Prefetch(
                "screenwriter",
                queryset=_lang_named_queryset(Person, attr, lang_code=lang_code),
                to_attr=f"_search_screenwriters{sfx}",
            ),
            Prefetch(
                "producer",
                queryset=_lang_named_queryset(Person, attr, lang_code=lang_code),
                to_attr=f"_search_producers{sfx}",
            ),
            Prefetch(
                "composer",
                queryset=_lang_named_queryset(Person, attr, lang_code=lang_code),
                to_attr=f"_search_composers{sfx}")
        ]
    )

for attr, lang_code in zip(simple_trans_attr, simple_lang_code):
    global_prefetch.append(_translation_prefetch("translations", Movie, attr, lang_code=lang_code))

# Main Functions
def index_new_movies(movie_ids=None):
    content_type = ContentType.objects.get_for_model(Movie)
    indexed_object_ids = GlobalSearchIndex.objects.filter(
        content_type=content_type
    ).values_list("object_id", flat=True)

    movies = (
        Movie.objects.exclude(pk__in=indexed_object_ids)
        .select_related("type_of_work")
        .only(
            "pk",
            "wikidata_id",
            "imdb_id",
            "tmdb_popularity",
            "year",
            "type_of_work_id",
            "name",
            "description",
        )
        .prefetch_related(
            # prefetching on all languages
            *global_prefetch,
            "tags"
        )
    )
    if movie_ids is not None:
        movies = movies.filter(pk__in=movie_ids)

    documents = []
    prepared_count = 0

    for movie in movies.iterator(chunk_size=BATCH_SIZE):
        combined_vector = None
        
        for attr, language, lang_code in zip(prefetch_trans_attr, prefetch_languages, prefetch_lang_code):
            type_of_work_name = ""
            if movie.type_of_work is not None:
                type_of_work_name = _lang_value(movie.type_of_work, "name", trans_attr=attr)

            names = _join_unique(
                [_lang_value(movie, "wikidata_name", trans_attr=attr), movie.name]
            )
            descriptions = _join_unique(
                [_lang_value(movie, "wikidata_description", trans_attr=attr), movie.description]
            )
            related_names = _join_unique(
                [
                    type_of_work_name,
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_genres_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_actors_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_countries_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_studios_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_directors_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr)for item in getattr(movie, f"_search_screenwriters_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_producers_{lang_code}")),
                    *(_lang_value(item, "name", trans_attr=attr) for item in getattr(movie, f"_search_composers_{lang_code}")),
                    *(tag.name for tag in movie.tags.all()),
                ]
            )
            identifiers = _join_unique(
                [movie.year, movie.imdb_id, movie.wikidata_id]
            )

            language_vector = _build_search_vector(
                text_a=names,
                text_b=descriptions,
                text_c=related_names,
                text_d=identifiers,
                config_lang=language
            )

            if combined_vector is None:
                combined_vector = language_vector
            else:
                combined_vector += language_vector

        simple_names = [_lang_value(movie, "wikidata_name", trans_attr=attr) for attr in simple_trans_attr]
        combined_vector += _simple_vector(_join_unique(simple_names))
        all_names = [
            movie.name,
            *(_lang_value(movie, "wikidata_name", trans_attr=attr) for attr in prefetch_trans_attr),
            *simple_names,
        ]

        documents.append(
            GlobalSearchIndex(
                content_type=content_type,
                object_id=movie.pk,
                tmdb_popularity=movie.tmdb_popularity,
                search_vector=combined_vector,
                search_title=build_search_title(all_names),
            )
        )
        prepared_count += 1

        if len(documents) >= BATCH_SIZE:
            GlobalSearchIndex.objects.bulk_create(
                documents,
                batch_size=BATCH_SIZE,
                ignore_conflicts=True,
            )
            documents.clear()

    if documents:
        GlobalSearchIndex.objects.bulk_create(
            documents,
            batch_size=BATCH_SIZE,
            ignore_conflicts=True,
        )

    logger.info(
        "Prepared %s new movie search documents for insertion.",
        prepared_count,
    )


def refresh_movie_documents(movie_ids):
    """Atomically refresh only a bounded batch; preserve the rest of the index."""
    movie_ids = list(movie_ids)
    if not movie_ids:
        return
    with transaction.atomic():
        _lock_sources(Movie, movie_ids)
        content_type = ContentType.objects.get_for_model(Movie)
        GlobalSearchIndex.objects.filter(content_type=content_type, object_id__in=movie_ids).delete()
        index_new_movies(movie_ids=movie_ids)


def index_new_reviews(review_ids=None):
    content_type = ContentType.objects.get_for_model(Review)
    indexed_object_ids = GlobalSearchIndex.objects.filter(
        content_type=content_type
    ).values_list("object_id", flat=True)

    reviews = (
        Review.objects.filter(user__is_deleted=False, user__is_active=True)
        .exclude(pk__in=indexed_object_ids)
        .exclude(text__isnull=True)
        .exclude(text__regex=r"^\s*$")
        .select_related("user", "movie", "movie__type_of_work")
        .only(
            "pk",
            "text",
            "user_id",
            "user__username",
            "movie_id",
            "movie__name",
            "movie__type_of_work_id",
        )
        .prefetch_related(
            _translation_prefetch("movie__translations", Movie, ENGLISH_TRANSLATIONS_ATTR, lang_code="en"),
            _translation_prefetch(
                "movie__type_of_work__translations", TypeOfWork, ENGLISH_TRANSLATIONS_ATTR, lang_code="en"
            ),
            Prefetch(
                "movie__genres",
                queryset=_lang_named_queryset(Genre, ENGLISH_TRANSLATIONS_ATTR, lang_code="en"),
                to_attr="_search_genres",
            ),
        )
    )

    if review_ids is not None:
        reviews = reviews.filter(pk__in=review_ids)

    documents = []
    prepared_count = 0

    for review in reviews.iterator(chunk_size=BATCH_SIZE):
        type_of_work_name = ""
        if review.movie.type_of_work is not None:
            type_of_work_name = _lang_value(
                review.movie.type_of_work,
                "name", trans_attr=ENGLISH_TRANSLATIONS_ATTR
            )

        movie_names = _join_unique(
            [_lang_value(review.movie, "wikidata_name", trans_attr=ENGLISH_TRANSLATIONS_ATTR), review.movie.name]
        )
        review_context = _join_unique(
            [
                review.user.username,
                type_of_work_name,
                *(
                    _lang_value(genre, "name", trans_attr=ENGLISH_TRANSLATIONS_ATTR)
                    for genre in review.movie._search_genres
                ),
            ]
        )

        documents.append(
            GlobalSearchIndex(
                content_type=content_type,
                object_id=review.pk,
                search_vector=_build_search_vector(
                    text_a=_clean_text(review.text),
                    text_b=movie_names,
                    text_c=review_context,
                ),
                # Reviews have no title of their own: typo search would only repeat
                # the movie's card. They are found by full text only.
                search_title="",
            )
        )
        prepared_count += 1

        if len(documents) >= BATCH_SIZE:
            GlobalSearchIndex.objects.bulk_create(
                documents,
                batch_size=BATCH_SIZE,
                ignore_conflicts=True,
            )
            documents.clear()

    if documents:
        GlobalSearchIndex.objects.bulk_create(
            documents,
            batch_size=BATCH_SIZE,
            ignore_conflicts=True,
        )

    logger.info(
        "Prepared %s new review search documents for insertion.",
        prepared_count,
    )


def index_new_users(user_ids=None):
    content_type = ContentType.objects.get_for_model(User)
    indexed_object_ids = GlobalSearchIndex.objects.filter(
        content_type=content_type
    ).values_list("object_id", flat=True)

    users = (
        User.objects.filter(is_deleted=False, is_active=True)
        .exclude(pk__in=indexed_object_ids)
        .only("pk", "username")
    )
    if user_ids is not None:
        users = users.filter(pk__in=user_ids)

    documents = []
    prepared_count = 0

    for user in users.iterator(chunk_size=BATCH_SIZE):
        documents.append(
            GlobalSearchIndex(
                content_type=content_type,
                object_id=user.pk,
                search_vector=_build_search_vector(
                    text_a=_clean_text(user.username)
                ),
                search_title=build_search_title([user.username]),
            )
        )
        prepared_count += 1

        if len(documents) >= BATCH_SIZE:
            GlobalSearchIndex.objects.bulk_create(
                documents,
                batch_size=BATCH_SIZE,
                ignore_conflicts=True,
            )
            documents.clear()

    if documents:
        GlobalSearchIndex.objects.bulk_create(
            documents,
            batch_size=BATCH_SIZE,
            ignore_conflicts=True,
        )

    logger.info(
        "Prepared %s new user search documents for insertion.",
        prepared_count,
    )


def index_new_persons(person_ids=None):
    content_type = ContentType.objects.get_for_model(Person)
    indexed_object_ids = GlobalSearchIndex.objects.filter(
        content_type=content_type
    ).values_list("object_id", flat=True)

    persons = (
        Person.objects.exclude(pk__in=indexed_object_ids)
        .only("pk", "wikidata_id")
        .annotate(search_popularity=_person_popularity())
        .prefetch_related(
            _translation_prefetch("translations", Person, ENGLISH_TRANSLATIONS_ATTR, lang_code="en"),
            _all_translations_prefetch(Person),
        )
    )
    if person_ids is not None:
        persons = persons.filter(pk__in=person_ids)

    documents = []
    prepared_count = 0

    for person in persons.iterator(chunk_size=BATCH_SIZE):
        names = _all_names(person, "name")
        documents.append(
            GlobalSearchIndex(
                content_type=content_type,
                object_id=person.pk,
                tmdb_popularity=person.search_popularity,
                search_vector=_build_search_vector(
                    text_a=_lang_value(person, "name", trans_attr=ENGLISH_TRANSLATIONS_ATTR),
                    text_d=_clean_text(person.wikidata_id),
                ) + _simple_vector(_join_unique(names)),
                search_title=build_search_title(names),
            )
        )
        prepared_count += 1

        if len(documents) >= BATCH_SIZE:
            GlobalSearchIndex.objects.bulk_create(
                documents,
                batch_size=BATCH_SIZE,
                ignore_conflicts=True,
            )
            documents.clear()

    if documents:
        GlobalSearchIndex.objects.bulk_create(
            documents,
            batch_size=BATCH_SIZE,
            ignore_conflicts=True,
        )

    logger.info(
        "Prepared %s new person search documents for insertion.",
        prepared_count,
    )


def index_new_studios(studio_ids=None):
    content_type = ContentType.objects.get_for_model(Studio)
    indexed_object_ids = GlobalSearchIndex.objects.filter(
        content_type=content_type
    ).values_list("object_id", flat=True)

    studios = (
        Studio.objects.exclude(pk__in=indexed_object_ids)
        .only("pk", "wikidata_id")
        .annotate(search_popularity=_titles_popularity("studio", "studio"))
        .prefetch_related(
            _translation_prefetch("translations", Studio, ENGLISH_TRANSLATIONS_ATTR, lang_code="en"),
            _all_translations_prefetch(Studio),
        )
    )
    if studio_ids is not None:
        studios = studios.filter(pk__in=studio_ids)

    documents = []
    prepared_count = 0

    for studio in studios.iterator(chunk_size=BATCH_SIZE):
        names = _all_names(studio, "name")
        documents.append(
            GlobalSearchIndex(
                content_type=content_type,
                object_id=studio.pk,
                tmdb_popularity=studio.search_popularity,
                search_vector=_build_search_vector(
                    text_a=_lang_value(studio, "name", trans_attr=ENGLISH_TRANSLATIONS_ATTR),
                    text_d=_clean_text(studio.wikidata_id),
                ) + _simple_vector(_join_unique(names)),
                search_title=build_search_title(names),
            )
        )
        prepared_count += 1

        if len(documents) >= BATCH_SIZE:
            GlobalSearchIndex.objects.bulk_create(
                documents,
                batch_size=BATCH_SIZE,
                ignore_conflicts=True,
            )
            documents.clear()

    if documents:
        GlobalSearchIndex.objects.bulk_create(
            documents,
            batch_size=BATCH_SIZE,
            ignore_conflicts=True,
        )

    logger.info(
        "Prepared %s new studio search documents for insertion.",
        prepared_count,
    )


# Playlists
def searchable_playlists():
    """Playlists that may appear in search: public and owned by a live account.

    The search API filters by this queryset too, so a stale index row can never
    expose a private playlist.
    """
    return Playlist.objects.filter(
        is_public=True, owner__is_deleted=False, owner__is_active=True,
    )


def _playlist_search_vector(playlist):
    # Names are free text in any language: index them with every search config.
    combined_vector = None
    for language in prefetch_languages:
        language_vector = _build_search_vector(
            text_a=_clean_text(playlist.name),
            text_c=_clean_text(playlist.owner.username),
            config_lang=language,
        )
        combined_vector = language_vector if combined_vector is None else combined_vector + language_vector
    return combined_vector


def index_new_playlists(playlist_ids=None):
    content_type = ContentType.objects.get_for_model(Playlist)
    indexed_object_ids = GlobalSearchIndex.objects.filter(
        content_type=content_type
    ).values_list("object_id", flat=True)

    playlists = (
        searchable_playlists()
        .exclude(pk__in=indexed_object_ids)
        .select_related("owner")
        .only("pk", "name", "owner_id", "owner__username")
    )
    if playlist_ids is not None:
        playlists = playlists.filter(pk__in=playlist_ids)

    documents = []
    prepared_count = 0

    for playlist in playlists.iterator(chunk_size=BATCH_SIZE):
        documents.append(
            GlobalSearchIndex(
                content_type=content_type,
                object_id=playlist.pk,
                search_vector=_playlist_search_vector(playlist),
                search_title=build_search_title([playlist.name]),
            )
        )
        prepared_count += 1

        if len(documents) >= BATCH_SIZE:
            GlobalSearchIndex.objects.bulk_create(
                documents,
                batch_size=BATCH_SIZE,
                ignore_conflicts=True,
            )
            documents.clear()

    if documents:
        GlobalSearchIndex.objects.bulk_create(
            documents,
            batch_size=BATCH_SIZE,
            ignore_conflicts=True,
        )

    logger.info(
        "Prepared %s new playlist search documents for insertion.",
        prepared_count,
    )


def refresh_playlist_document(playlist_id):
    """Drop the playlist's document and re-add it only if it is still searchable."""
    with transaction.atomic():
        _lock_sources(Playlist, [playlist_id])
        content_type = ContentType.objects.get_for_model(Playlist)
        GlobalSearchIndex.objects.filter(content_type=content_type, object_id=playlist_id).delete()
        index_new_playlists(playlist_ids=[playlist_id])


REFRESHABLE_MODELS = {
    Movie: index_new_movies,
    Review: index_new_reviews,
    User: index_new_users,
    Person: index_new_persons,
    Studio: index_new_studios,
    Playlist: index_new_playlists,
}


def refresh_documents(model: type[Model], object_ids) -> None:
    """Atomically rebuild the documents of a bounded batch of one model's objects.

    Readers see either the old or the new documents of the batch, never a gap.
    An object that is no longer searchable (deleted, private, inactive) loses its
    document. Used by the reindex_search command.
    """
    object_ids = list(object_ids)
    if not object_ids:
        return
    index_function = REFRESHABLE_MODELS[model]
    with transaction.atomic():
        _lock_sources(model, object_ids)
        content_type = ContentType.objects.get_for_model(model)
        GlobalSearchIndex.objects.filter(content_type=content_type, object_id__in=object_ids).delete()
        index_function(object_ids)


def remove_playlist_document(playlist_id):
    content_type = ContentType.objects.get_for_model(Playlist)
    GlobalSearchIndex.objects.filter(content_type=content_type, object_id=playlist_id).delete()
