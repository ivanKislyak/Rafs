"""People pages (/people/<id>/) and the cast and crew block of a title page.

Every function here runs a fixed number of queries whatever the size of a filmography or a cast:
the through tables of the five Movie↔Person relations are read with subqueries and one UNION,
names come from prefetched translations.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.models import Avg, Count, Exists, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils.functional import Promise
from django.utils.translation import get_language, gettext_lazy as _

from core.images import tmdb_poster
from movies.models import GlobalSearchIndex, Movie
from movies.movie_models import Person

# Titles per page of a filmography; the catalogue grid shows 5 a row on wide screens.
TITLES_PER_PAGE = 25
# Cast members shown before "Show all" on a title page.
CAST_PREVIEW = 12
# A person page is indexed with at least this many titles, or one fewer and a photo.
INDEX_MIN_TITLES = 3
PHOTO_SIZE = "w185"
# The hover card on a title page: the smallest TMDB rendition (the card asks w154 for 2x screens).
CARD_PHOTO_SIZE = "w92"


@dataclass(frozen=True)
class Role:
    key: str  # ?role= value and template key
    movie_field: str  # Movie.<field>, the ManyToManyField to Person
    credit_label: Promise  # heading on a title page: gender-neutral, the people are not known to us
    work_label: Promise  # tab on a person page

    @property
    def through(self) -> type:
        return Movie._meta.get_field(self.movie_field).remote_field.through


# The order of the rows on a title page.
ROLES: tuple[Role, ...] = (
    Role("director", "director", _("Directed by"), _("Directing")),
    Role("screenwriter", "screenwriter", _("Written by"), _("Writing")),
    Role("composer", "composer", _("Music by"), _("Music")),
    Role("producer", "producer", _("Produced by"), _("Producing")),
    Role("actor", "actors", _("Cast"), _("Acting")),
)
ROLES_BY_KEY = {role.key: role for role in ROLES}


def person_name(person: Person, language: str | None = None) -> str:
    """The name in the site language, then English, then Russian, then any; the QID last.

    Reads person.translations.all(): prefetch "translations" to keep it query-free.
    """
    names = {item.language_code: item.name.strip() for item in person.translations.all() if item.name.strip()}
    language = (language or get_language() or "en").split("-")[0]
    for code in (language, "en", "ru"):
        if names.get(code):
            return names[code]
    return next(iter(sorted(names.items())), ("", person.wikidata_id))[1]


def with_role_counts(queryset: QuerySet[Person]) -> QuerySet[Person]:
    """Annotate <role>_count for every role: one query for the person and all their counts."""
    counts = {}
    for role in ROLES:
        per_person = (
            role.through.objects.filter(person_id=OuterRef("pk"))
            .values("person_id")
            .annotate(total=Count("pk"))
            .values("total")
        )
        counts[f"{role.key}_count"] = Coalesce(Subquery(per_person, output_field=IntegerField()), Value(0))
    return queryset.annotate(**counts)


def person_roles(person: Person) -> list[tuple[Role, int]]:
    """Roles the person has, largest first; needs with_role_counts()."""
    roles = [(role, getattr(person, f"{role.key}_count")) for role in ROLES]
    return sorted((item for item in roles if item[1]), key=lambda item: -item[1])


def person_titles(person_id: int, role: Role | None = None) -> QuerySet[Movie]:
    """Distinct titles of a person, in every role or in one."""
    condition = Q(pk__in=[])
    for current in (role,) if role else ROLES:
        condition |= Q(pk__in=current.through.objects.filter(person_id=person_id).values("movie_id"))
    return Movie.objects.filter(condition)


def filmography(person_id: int, role: Role | None = None) -> QuerySet[Movie]:
    """A page-ready filmography: best rank_score first, card data and the person's roles annotated."""
    flags = {
        f"as_{current.key}": Exists(current.through.objects.filter(movie_id=OuterRef("pk"), person_id=person_id))
        for current in ROLES
    }
    return (
        person_titles(person_id, role)
        .annotate(review_avg_rating=Avg("reviews__avg_rating"), **flags)
        .prefetch_related("translations")
        .order_by(F("rank_score").desc(nulls_last=True), "-year", "pk")
    )


def has_photo(person: Person) -> bool:
    return bool(person.photo_url or person.photo)


def is_indexable(titles: int, has_photo: bool) -> bool:
    return titles >= INDEX_MIN_TITLES or (titles == INDEX_MIN_TITLES - 1 and has_photo)


def indexable_person_ids() -> list[int]:
    """Primary keys of the person pages worth indexing (see is_indexable), ascending.

    One query: the five through tables are merged with UNION, which removes a title counted twice
    (a director who also acts), and grouped by person.
    """
    pairs = None
    for role in ROLES:
        part = role.through.objects.values_list("person_id", "movie_id")
        pairs = part if pairs is None else pairs.union(part)
    sql, params = pairs.query.sql_with_params()
    table = connection.ops.quote_name(Person._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT credits.person_id FROM ({sql}) AS credits "
            f"JOIN {table} AS person ON person.id = credits.person_id "
            "GROUP BY credits.person_id, person.photo_url, person.photo "
            "HAVING COUNT(*) >= %s OR (COUNT(*) = %s AND (person.photo_url <> '' OR COALESCE(person.photo, '') <> '')) "
            "ORDER BY credits.person_id",
            [*params, INDEX_MIN_TITLES, INDEX_MIN_TITLES - 1],
        )
        return [row[0] for row in cursor.fetchall()]


@dataclass
class CreditRow:
    role: Role
    people: list[Person] = field(default_factory=list)

    @property
    def preview(self) -> list[Person]:
        return self.people[:CAST_PREVIEW] if self.role.key == "actor" else self.people

    @property
    def rest(self) -> list[Person]:
        return self.people[CAST_PREVIEW:] if self.role.key == "actor" else []


def card_photo(person: Person) -> str:
    """The portrait of the hover card: a local upload, else the small TMDB rendition through our proxy.

    No storage lookup here (a title can list a thousand people); a missing file shows the placeholder.
    """
    if person.photo:
        return person.photo.url
    return tmdb_poster(person.photo_url, CARD_PHOTO_SIZE) if person.photo_url else ""


def title_credits(movie: Movie, language: str | None = None) -> list[CreditRow]:
    """The cast and crew of a title, three queries whatever its size.

    The database keeps no billing order (imports add people as a set), so the best known come first:
    the popularity the search index sums over each person's titles, then the name.
    """
    pairs = None
    for role in ROLES:
        part = (role.through.objects.filter(movie_id=movie.pk)
                .annotate(role=Value(role.key)).values_list("person_id", "role"))
        pairs = part if pairs is None else pairs.union(part, all=True)
    by_person: dict[int, list[str]] = {}
    for person_id, role_key in pairs:
        by_person.setdefault(person_id, []).append(role_key)
    if not by_person:
        return []
    popularity = GlobalSearchIndex.objects.filter(
        content_type=ContentType.objects.get_for_model(Person), object_id=OuterRef("pk"),
    ).values("tmdb_popularity")[:1]
    people = list(
        Person.objects.filter(pk__in=by_person)
        .annotate(popularity=Coalesce(Subquery(popularity), Value(0.0)))
        .prefetch_related("translations")
    )
    for person in people:
        person.display_name = person_name(person, language)
        person.card_photo = card_photo(person)
    people.sort(key=lambda person: (-person.popularity, person.display_name.casefold(), person.pk))
    rows = {role.key: CreditRow(role) for role in ROLES}
    for person in people:
        for role_key in by_person[person.pk]:
            rows[role_key].people.append(person)
    return [row for row in rows.values() if row.people]
