"""Universes for the "From the same universe" block (Collection.kind = universe).

Decisions of feat/title-universe (variant C′ of the diagnostics):
- Links between our titles: sequels and spin-offs (P155/P156), adaptations (P144 "based on",
  P4969 "derivative work"). An adaptation link between titles without a common country is a
  foreign remake ("The Office" → "Stromberg") and is dropped; a title without countries keeps it.
- Linked titles form a component (union-find). A component of more than UNIVERSE_LIMIT titles
  (Silly Symphonies) is not shown whole: it is split into its P155/P156 pairs, so a title
  shows only its direct neighbours.
- A media franchise (P8345) is a separate group, never merged with others: merging made one
  universe of a thousand titles. Only franchises of 2..UNIVERSE_LIMIT of our titles whose own
  P31 is a franchise or a universe (FRANCHISE_TYPES).
- A shared source alone ("Three Musketeers", fairy tales) and P1434/P179 are not used.
- Only RAFS titles, no missing parts. The page joins every visible universe of the title.
- The command never changes a universe staff made (source Manual) or hid (is_visible off).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from movies.management.commands.import_popular_movies import fill_translations
from movies.models import Collection, CollectionKind, CollectionPart, CollectionSource, Movie, TmdbType
from movies.services.title_collections import reorder

UNIVERSE_LIMIT = 40  # Our titles in one group; Peanuts (61), Gundam (47) are catalogues.
UNIVERSE_SHOWN = 12  # Cards before "Show all".
MATCH_SHARE = 0.5  # Jaccard similarity for "this group is that stored universe" (no QID to compare).

# P31 of the P8345 item. Checked on 329 franchises of the catalogue: only a band failed.
FRANCHISE_TYPES = {
    "Q196600",     # media franchise
    "Q18591554",   # media mix
    "Q130371093",  # film franchise
    "Q100707163",  # television franchise
    "Q559618",     # fictional universe
    "Q3275581",    # shared universe
    "Q24856",      # film series
    "Q56884562",   # animated film series
    "Q29982285",   # anime film series
    "Q7725310",    # series of creative works
}


@dataclass
class Relations:
    """Wikidata links between our titles (Movie pks) and the franchises they belong to."""

    chain: set[frozenset[int]] = field(default_factory=set)  # P155/P156
    adaptation: set[frozenset[int]] = field(default_factory=set)  # P144/P4969
    franchises: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))  # P8345 QID → pks


@dataclass
class UniverseData:
    movie_ids: frozenset[int]
    wikidata_id: str | None = None  # The franchise; None for linked titles.
    names: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StoredUniverse:
    pk: int
    wikidata_id: str | None
    movie_ids: frozenset[int]
    protected: bool


def is_protected(collection: Collection) -> bool:
    return collection.source == CollectionSource.MANUAL or not collection.is_visible


def countries_differ(pair: frozenset[int], countries: Mapping[int, set[int]]) -> bool:
    first, second = (countries.get(pk) for pk in pair)
    return bool(first and second and not first & second)


def components(pairs: Iterable[frozenset[int]]) -> list[set[int]]:
    parent: dict[int, int] = {}

    def find(pk: int) -> int:
        parent.setdefault(pk, pk)
        while parent[pk] != pk:
            parent[pk] = parent[parent[pk]]
            pk = parent[pk]
        return pk

    for pair in pairs:
        first, second = sorted(pair)
        parent[find(first)] = find(second)
    groups: dict[int, set[int]] = defaultdict(set)
    for pk in parent:
        groups[find(pk)].add(pk)
    return [group for group in groups.values() if len(group) > 1]


def build_universes(
    relations: Relations, countries: Mapping[int, set[int]], franchise_info: Mapping[str, Mapping],
) -> tuple[list[UniverseData], Counter]:
    """Groups to store, and the counts for the command's report.

    franchise_info: P8345 QID → {"types": set of P31, "names": {language: label}} for franchises
    of 2..UNIVERSE_LIMIT titles (the others are not looked up).
    """
    stats: Counter = Counter()
    chain = {pair for pair in relations.chain if len(pair) == 2}
    adaptation = set()
    for pair in relations.adaptation - chain:
        if len(pair) != 2:
            continue
        if countries_differ(pair, countries):
            stats["edges_dropped_countries"] += 1
        else:
            adaptation.add(pair)

    groups: list[UniverseData] = []
    for group in components(chain | adaptation):
        if len(group) <= UNIVERSE_LIMIT:
            groups.append(UniverseData(frozenset(group)))
            continue
        stats["components_trimmed"] += 1
        groups.extend(UniverseData(pair) for pair in chain if pair <= group)

    for qid, members in sorted(relations.franchises.items()):
        if len(members) < 2:
            continue
        if len(members) > UNIVERSE_LIMIT:
            stats["franchises_over_limit"] += 1
            continue
        info = franchise_info.get(qid)
        if info is None or not set(info.get("types") or ()) & FRANCHISE_TYPES:
            stats["franchises_rejected_p31"] += 1
            continue
        groups.append(UniverseData(frozenset(members), wikidata_id=qid, names=dict(info.get("names") or {})))

    # A group inside a bigger one adds nothing to any page: every member already sees all of it.
    groups.sort(key=lambda data: (-len(data.movie_ids), data.wikidata_id is None, data.wikidata_id or "", sorted(data.movie_ids)))
    kept: list[UniverseData] = []
    containing: dict[int, list[int]] = defaultdict(list)  # pk → indexes in kept
    for data in groups:
        first = next(iter(data.movie_ids))
        if any(data.movie_ids <= kept[index].movie_ids for index in containing[first]):
            stats["groups_inside_others"] += 1
            continue
        for pk in data.movie_ids:
            containing[pk].append(len(kept))
        kept.append(data)
    return kept, stats


def match_stored(universes: list[UniverseData], stored: list[StoredUniverse]) -> dict[int, StoredUniverse]:
    """Index in universes → the stored universe it updates: the same franchise QID, else the most
    similar stored universe without a QID (Jaccard ≥ MATCH_SHARE). Each stored one is used once."""
    result: dict[int, StoredUniverse] = {}
    by_qid = {universe.wikidata_id: universe for universe in stored if universe.wikidata_id}
    used: set[int] = set()
    for index, data in enumerate(universes):
        if data.wikidata_id and data.wikidata_id in by_qid:
            result[index] = by_qid[data.wikidata_id]
            used.add(result[index].pk)
    by_movie: dict[int, list[StoredUniverse]] = defaultdict(list)
    for universe in stored:
        if not universe.wikidata_id:
            for pk in universe.movie_ids:
                by_movie[pk].append(universe)
    candidates = []
    for index, data in enumerate(universes):
        if index in result:
            continue
        for universe in {universe for pk in data.movie_ids for universe in by_movie[pk]}:
            share = len(data.movie_ids & universe.movie_ids) / len(data.movie_ids | universe.movie_ids)
            if share >= MATCH_SHARE:
                candidates.append((-share, index, universe.pk, universe))
    for _share, index, pk, universe in sorted(candidates, key=lambda row: row[:3]):
        if index not in result and pk not in used:
            result[index] = universe
            used.add(pk)
    return result


def stored_universes() -> list[StoredUniverse]:
    """Every universe with its titles: two queries."""
    members: dict[int, set[int]] = defaultdict(set)
    for collection_id, movie_id in CollectionPart.objects.filter(
        collection__kind=CollectionKind.UNIVERSE, movie__isnull=False,
    ).values_list("collection_id", "movie_id"):
        members[collection_id].add(movie_id)
    return [
        StoredUniverse(pk, wikidata_id, frozenset(members[pk]), source == CollectionSource.MANUAL or not visible)
        for pk, wikidata_id, source, visible in Collection.objects.filter(kind=CollectionKind.UNIVERSE)
        .values_list("pk", "wikidata_id", "source", "is_visible")
    ]


def save_universe(data: UniverseData, pk: int | None) -> str:
    """Create (pk None) or update one universe in one transaction: "created", "updated",
    "unchanged", or "protected" when staff took it over meanwhile. Names are fill-only."""
    with transaction.atomic():
        if pk is None:
            collection = Collection.objects.create(
                kind=CollectionKind.UNIVERSE, source=CollectionSource.WIKIDATA, wikidata_id=data.wikidata_id,
            )
            changed = True
        else:
            collection = Collection.objects.select_for_update().filter(pk=pk, kind=CollectionKind.UNIVERSE).first()
            if collection is None or is_protected(collection):
                return "protected"
            changed = False
            if data.wikidata_id and not collection.wikidata_id:
                collection.wikidata_id = data.wikidata_id
                changed = True
        changed = bool(fill_translations(collection, {language: {"name": name} for language, name in data.names.items()})) or changed
        existing = dict(collection.parts.values_list("pk", "movie_id"))
        stale = [part_pk for part_pk, movie_id in existing.items() if movie_id not in data.movie_ids]
        new = sorted(data.movie_ids - set(existing.values()))
        if stale:
            CollectionPart.objects.filter(pk__in=stale).delete()
        if new:
            CollectionPart.objects.bulk_create([CollectionPart(collection=collection, movie_id=movie_id) for movie_id in new])
        if stale or new:
            CollectionPart.objects.bulk_update(reorder(collection), ["position"])
        collection.fetched_at = timezone.now()
        collection.save(update_fields=["wikidata_id", "fetched_at", "updated_at"])
    return "created" if pk is None else "updated" if changed or stale or new else "unchanged"


def delete_stale(pks: Iterable[int]) -> int:
    """Universes the command made earlier and no longer finds; staff ones are never deleted."""
    _total, rows = Collection.objects.filter(
        pk__in=list(pks), kind=CollectionKind.UNIVERSE, source=CollectionSource.WIKIDATA, is_visible=True,
    ).delete()
    return rows.get(Collection._meta.label, 0)  # Without the parts and translations deleted with them.


# ---------------------------------------------------------------- title page


@dataclass
class UniverseCard:
    """What _title_collection_part_body.html needs, like a CollectionPart of our title."""

    movie: Movie
    display_title: str
    display_year: int | None
    is_series: bool
    is_extra: bool  # Hidden until "Show all".
    is_current: bool = False

    @property
    def movie_id(self) -> int:
        return self.movie.pk


@dataclass
class UniverseBlock:
    cards: list[UniverseCard]

    @property
    def total(self) -> int:
        return len(self.cards)

    @property
    def has_extra(self) -> bool:
        return self.total > UNIVERSE_SHOWN


def universe_block(movie: Movie, language: str, exclude: Iterable[int] = ()) -> UniverseBlock | None:
    """Our titles from every visible universe of the title, by year, without the title itself and
    without exclude (the parts already in "Other parts"). None when nothing is left.

    Two queries whatever the size: the titles (universes in a subquery) and their translations.
    """
    members = CollectionPart.objects.filter(
        collection__kind=CollectionKind.UNIVERSE, collection__is_visible=True, collection__parts__movie=movie,
    ).values("movie_id")
    movies = list(
        Movie.objects.filter(pk__in=members).exclude(pk=movie.pk).exclude(pk__in=list(exclude))
        .prefetch_related("translations")
    )
    if not movies:
        return None
    titles = {
        other.pk: other.safe_translation_getter("wikidata_name", language_code=language, any_language=True) or other.name
        for other in movies
    }
    movies.sort(key=lambda other: (other.year is None, other.year or 0, titles[other.pk].casefold(), other.pk))
    return UniverseBlock(cards=[
        UniverseCard(
            movie=other, display_title=titles[other.pk], display_year=other.year,
            is_series=other.tmdb_type == TmdbType.TV, is_extra=position >= UNIVERSE_SHOWN,
        )
        for position, other in enumerate(movies)
    ])
