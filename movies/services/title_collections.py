"""Title series for the "Other parts" block.

Decisions of feat/title-collections:
- TMDB collections are the main source (films only). /collection/{id} is always requested fresh.
- A Wikidata series (P179) adds what TMDB lacks: shorts, TV films, series. When most of its titles
  already form a TMDB collection, it is merged into that collection: only its QID and the numbers
  (P1545) are kept, the TMDB list of parts wins.
- Media franchises (P8345) are never used for series: they mix books, games and characters.
  Our titles of one franchise form a universe instead (title_universes, kind=universe).
- Order: release date, then P1545 for parts released on the same date, unless staff locked the order.
- Parts we do not have are stored with titles in all site languages and shown inactive;
  undated ones and film projects are dropped.

This module is imported lazily by import_one (import_popular_movies), so it may import the commands.
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from django.db import transaction
from django.db.models import Case, Count, IntegerField, OuterRef, Q, Subquery, Value, When
from django.utils import timezone

from movies.management.commands.import_popular_movies import REGIONS, TMDB, fill_translations
from movies.models import Collection, CollectionKind, CollectionPart, CollectionSource, Movie, TmdbType

logger = logging.getLogger(__name__)

SITE_LANGUAGES = tuple(REGIONS)  # en, ru, uk, kk, es, de
POSTER_PATH = re.compile(r"/[A-Za-z0-9_.-]+\.(?:jpg|png|webp)", re.I)  # As title_import.POSTER_PATH.

# P31 of the series item itself. Anything else (a franchise, a TV programme block,
# "list of Pixar films") is not a line of works to watch one after another.
SERIES_TYPES = {
    "Q24856",      # film series
    "Q56884562",   # animated film series
    "Q29982285",   # anime film series
    "Q110940888",  # television film series
    "Q113791292",  # animated short film series
    "Q149010",     # trilogy
    "Q1443637",    # tetralogy
    "Q130371093",  # film franchise (Alien uses it for the film series itself)
    "Q7725310",    # series of creative works (parts still pass PART_TYPES below)
}
# A list article is rejected even when it is also typed as a film series ("list of Barbie films").
LIST_TYPES = {"Q13406463"}  # Wikimedia list article

# P31 of a part we do not have. The same screen formats as the catalogue; no books,
# games, albums, characters or episodes. The companies-as-people bug came from skipping this check.
PART_TYPES = {
    "Q11424",      # film
    "Q24869",      # feature film
    "Q202866",     # animated film
    "Q29168811",   # animated feature film
    "Q20650540",   # anime film
    "Q24862",      # short film
    "Q17517379",   # animated short film
    "Q117209498",  # anime short film
    "Q226730",     # silent film
    "Q506240",     # television film
    "Q98807719",   # animated television film
    "Q1261214",    # television special
    "Q104775758",  # anime television special
    "Q123126551",  # animated television special
    "Q220898",     # original video animation
    "Q5398426",    # television series
    "Q1259759",    # miniseries
    "Q3297186",    # limited series
    "Q526877",     # web series
    "Q63952888",   # anime television series
    "Q117467246",  # animated television series
    "Q581714",     # animated series
    "Q113671041",  # original net animation series
    "Q117467240",  # animated web series
}
PROJECT_TYPES = {"Q18011172", "Q18011171"}  # film project, unfinished film project: never shown

# A Wikidata-only series with more of our titles starts hidden: Merrie Melodies (461),
# "DreamWorks Animation feature films" (46) are catalogues, not "other parts".
CATALOGUE_THRESHOLD = 25
# Share of a Wikidata series' titles that must sit in one TMDB collection to merge into it.
MERGE_SHARE = 0.5


@dataclass
class PartData:
    """One part as a source describes it; movie_id is set when the work is a RAFS title."""

    movie_id: int | None = None
    tmdb_id: int | None = None
    wikidata_id: str = ""
    release_date: date | None = None
    ordinal: str = ""
    titles: dict[str, str] = field(default_factory=dict)
    poster_path: str = ""


@dataclass
class CollectionData:
    source: str
    names: dict[str, str]
    parts: list[PartData]
    tmdb_collection_id: int | None = None
    wikidata_id: str | None = None
    hidden: bool = False  # Applied only when the collection is created: staff decisions stay.
    skipped_undated: int = 0


# ---------------------------------------------------------------- parsing


def parse_date(value: Any) -> date | None:
    """TMDB "2005-10-28", SPARQL "2005-10-28T00:00:00Z", Wikidata "+2005-00-00T00:00:00Z" (year precision)."""
    if not isinstance(value, str):
        return None
    match = re.match(r"^\+?(\d{4})-(\d{2})-(\d{2})", value.strip())
    if not match:
        return None
    year, month, day = (int(group) for group in match.groups())
    try:
        return date(year, month or 1, day or 1)
    except ValueError:
        return None


def ordinal_number(ordinal: str) -> float:
    """Leading number of P1545 ("3", "3a", "III" → inf): parts without one go after numbered ones."""
    match = re.match(r"\s*(\d+)", ordinal or "")
    return int(match[1]) if match else math.inf


def valid_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < 2**31


def tmdb_translated_names(payload: Mapping[str, Any]) -> dict[str, str]:
    """Collection name per site language from append_to_response=translations; the region of REGIONS wins."""
    names = {"en": str(payload.get("name") or "").strip()}
    rows = (payload.get("translations") or {}).get("translations") or []
    for language in SITE_LANGUAGES[1:]:
        candidates = [row for row in rows if isinstance(row, dict) and row.get("iso_639_1") == language]
        candidates.sort(key=lambda row: row.get("iso_3166_1") != REGIONS[language])
        for row in candidates:
            data = row.get("data") or {}
            name = str(data.get("title") or data.get("name") or "").strip()
            if name:
                names[language] = name
                break
    return {language: name for language, name in names.items() if name}


def tmdb_collection_data(
    payload: Mapping[str, Any], localized: Mapping[str, Mapping[str, Any] | None], ours: Mapping[int, int],
) -> CollectionData:
    """CollectionData from /collection/{id} (en + translations) and the same list in other languages.

    ours maps a TMDB film ID to a Movie pk. Parts we do not have need a release date.
    """
    titles_by_language: dict[str, dict[int, str]] = {}
    for language, localized_payload in localized.items():
        titles_by_language[language] = {
            part["id"]: str(part.get("title") or "").strip()
            for part in (localized_payload or {}).get("parts") or []
            if isinstance(part, dict) and valid_id(part.get("id"))
        }
    parts, skipped = [], 0
    for part in payload.get("parts") or []:
        if not isinstance(part, dict) or not valid_id(part.get("id")) or part.get("media_type", "movie") != "movie":
            continue
        tmdb_id = part["id"]
        movie_id = ours.get(tmdb_id)
        released = parse_date(part.get("release_date"))
        if movie_id is None and released is None:
            skipped += 1  # "Untitled Saw Film": announced, no date yet.
            continue
        data = PartData(movie_id=movie_id, tmdb_id=tmdb_id, release_date=released)
        if movie_id is None:
            data.titles = {"en": str(part.get("title") or part.get("original_title") or "").strip()}
            for language, titles in titles_by_language.items():
                # Without a translation TMDB answers with the English title: no need to store a copy.
                if titles.get(tmdb_id) and titles[tmdb_id] != data.titles["en"]:
                    data.titles[language] = titles[tmdb_id]
            data.titles = {language: title for language, title in data.titles.items() if title}
            path = str(part.get("poster_path") or "")
            data.poster_path = path if POSTER_PATH.fullmatch(path) else ""
        parts.append(data)
    return CollectionData(
        source=CollectionSource.TMDB, names=tmdb_translated_names(payload), parts=parts,
        tmdb_collection_id=payload.get("id"), skipped_undated=skipped,
    )


def has_missing_parts(payload: Mapping[str, Any], ours: Mapping[int, int]) -> bool:
    """Other languages are requested only when some dated part is not a RAFS title."""
    return any(
        isinstance(part, dict) and valid_id(part.get("id")) and part["id"] not in ours
        and parse_date(part.get("release_date"))
        for part in payload.get("parts") or []
    )


def fetch_tmdb_collection(api: Any, collection_id: int, ours_lookup: Callable[[list[int]], Mapping[int, int]]) -> CollectionData | None:
    """1 request, plus 5 (other site languages) when the collection has parts we do not have.

    api is the importers' client (API/WebAPI): its pauses and retries apply. None for a removed collection.
    """
    payload = api.get(f"{TMDB}/collection/{collection_id}", {"language": "en-US", "append_to_response": "translations"})
    if not isinstance(payload, dict) or payload.get("id") != collection_id:
        return None
    ids = [part["id"] for part in payload.get("parts") or [] if isinstance(part, dict) and valid_id(part.get("id"))]
    ours = ours_lookup(ids)
    localized: dict[str, Mapping[str, Any] | None] = {}
    if has_missing_parts(payload, ours):
        for language in SITE_LANGUAGES[1:]:
            localized[language] = api.get(
                f"{TMDB}/collection/{collection_id}", {"language": f"{language}-{REGIONS[language]}"},
            )
    return tmdb_collection_data(payload, localized, ours)


def database_films(tmdb_ids: Iterable[int]) -> dict[int, int]:
    """TMDB film ID → Movie pk, for the staff import (the command keeps this map in memory)."""
    return dict(Movie.objects.filter(tmdb_type=TmdbType.MOVIE, tmdb_id__in=list(tmdb_ids)).values_list("tmdb_id", "pk"))


# ---------------------------------------------------------------- saving


def sort_key(release_date: date | None, ordinal: str, pk: int | None) -> tuple:
    return (release_date or date.max, ordinal_number(ordinal), ordinal, pk or 0)


def reorder(collection: Collection, parts: list[CollectionPart] | None = None) -> list[CollectionPart]:
    """Positions 1..n by date → P1545 → pk; with order_locked only parts without a position go to the end.

    Our titles without a part date sort by the 1 January of their year.
    Returns the parts whose position changed (not saved).
    """
    if parts is None:
        parts = list(collection.parts.select_related("movie").only("pk", "position", "release_date", "ordinal", "movie__year"))
    years = {part.movie_id: part.movie.year for part in parts if part.movie_id and part.movie.year}

    def key(part: CollectionPart) -> tuple:
        released = part.release_date or (date(years[part.movie_id], 1, 1) if part.movie_id in years else None)
        return sort_key(released, part.ordinal, part.pk)

    changed = []
    if collection.order_locked:
        placed = [part for part in parts if part.position]
        last = max((part.position for part in placed), default=0)
        for offset, part in enumerate(sorted((part for part in parts if not part.position), key=key), start=1):
            part.position = last + offset
            changed.append(part)
        return changed
    for position, part in enumerate(sorted(parts, key=key), start=1):
        if part.position != position:
            part.position = position
            changed.append(part)
    return changed


def save_collection(data: CollectionData) -> str:
    """Create or update one collection and its parts in one transaction: "created", "updated" or "unchanged".

    Names and visibility are fill-only, so staff edits survive the next run. Missing parts that the
    source no longer lists are removed; parts that are RAFS titles are never removed automatically.
    """
    with transaction.atomic():
        lookup = {"tmdb_collection_id": data.tmdb_collection_id} if data.tmdb_collection_id else {"wikidata_id": data.wikidata_id}
        series = Collection.objects.filter(kind=CollectionKind.SERIES)  # Universes belong to fill_universes.
        collection = series.select_for_update().filter(**lookup).first()
        created = collection is None
        changed = created
        # A merged QID may already belong to a separate Wikidata series from an earlier run: keep that one.
        free_qid = data.wikidata_id if data.wikidata_id and not series.filter(wikidata_id=data.wikidata_id).exists() else None
        if created:
            collection = Collection.objects.create(
                source=data.source, tmdb_collection_id=data.tmdb_collection_id,
                wikidata_id=data.wikidata_id if data.source == CollectionSource.WIKIDATA else free_qid,
                is_visible=not data.hidden,
            )
        elif free_qid and not collection.wikidata_id:
            collection.wikidata_id = free_qid
            changed = True
        changed = bool(fill_translations(collection, {language: {"name": name} for language, name in data.names.items()})) or changed

        existing = list(collection.parts.select_related("movie").only(
            "pk", "collection_id", "movie_id", "movie__year", "position", "release_date", "ordinal",
            "tmdb_id", "wikidata_id", "titles", "poster_path",
        ))
        by_movie = {part.movie_id: part for part in existing if part.movie_id}
        by_tmdb = {part.tmdb_id: part for part in existing if part.tmdb_id}
        by_wikidata = {part.wikidata_id: part for part in existing if part.wikidata_id}
        matched: set[int] = set()
        seen: set[int] = set()  # id() of parts already described by an earlier source row
        to_create: list[CollectionPart] = []
        to_update: dict[int, CollectionPart] = {}
        for source in data.parts:
            part = (by_movie.get(source.movie_id) if source.movie_id else None) \
                or (by_tmdb.get(source.tmdb_id) if source.tmdb_id else None) \
                or (by_wikidata.get(source.wikidata_id) if source.wikidata_id else None)
            if part is not None and id(part) in seen:
                continue  # Two source rows for one part (e.g. the same film by TMDB ID and by QID).
            if part is None:
                part = CollectionPart(collection=collection)
                to_create.append(part)
            else:
                matched.add(part.pk)
            seen.add(id(part))
            # New parts are found by the next rows too, so a duplicate row cannot create a second one.
            if source.movie_id:
                by_movie.setdefault(source.movie_id, part)
            if source.tmdb_id:
                by_tmdb.setdefault(source.tmdb_id, part)
            if source.wikidata_id:
                by_wikidata.setdefault(source.wikidata_id, part)
            values = {
                "movie_id": source.movie_id or part.movie_id,
                "tmdb_id": source.tmdb_id or part.tmdb_id,
                "wikidata_id": source.wikidata_id or part.wikidata_id,
                "release_date": source.release_date or part.release_date,
                "ordinal": source.ordinal or part.ordinal,
            }
            # Titles and posters belong to missing parts only: a RAFS title has its own.
            values["titles"] = {} if values["movie_id"] else (source.titles or part.titles)
            values["poster_path"] = "" if values["movie_id"] else (source.poster_path or part.poster_path)
            if any(getattr(part, name) != value for name, value in values.items()):
                for name, value in values.items():
                    setattr(part, name, value)
                if part.pk:
                    to_update[part.pk] = part
        stale = [part.pk for part in existing if part.pk not in matched and part.movie_id is None]
        if stale:
            CollectionPart.objects.filter(pk__in=stale).delete()
        kept = [part for part in existing if part.pk not in stale]
        if to_create:
            CollectionPart.objects.bulk_create(to_create)
        moved = reorder(collection, kept + to_create)
        for part in moved:
            to_update[part.pk] = part
        if to_update:
            CollectionPart.objects.bulk_update(
                list(to_update.values()),
                ["movie", "tmdb_id", "wikidata_id", "release_date", "ordinal", "titles", "poster_path", "position"],
            )
        collection.fetched_at = timezone.now()
        collection.save(update_fields=["wikidata_id", "fetched_at", "updated_at"])
        changed = changed or bool(to_create or to_update or stale)
    return "created" if created else "updated" if changed else "unchanged"


# ---------------------------------------------------------------- imports


def record_import(movie: Movie, media_type: str, item: Mapping[str, Any]) -> Collection | None:
    """Called by import_one inside the import transaction; database only, no network.

    1. A part we did not have becomes this title (matched by QID, or by TMDB film ID).
    2. belongs_to_collection of a TMDB film adds the title to its collection. An unknown collection
       is created with its English name only (fetched_at NULL); fill_collections or the staff
       import loads the full list. Returns that collection.
    A failure is logged and never undoes the import (savepoint).
    """
    try:
        with transaction.atomic():
            link_missing_parts(movie)
            if media_type == TmdbType.MOVIE:
                return attach_tmdb_collection(movie, item)
    except Exception:
        logger.exception("Collection update failed after the import of movie %s", movie.pk)
    return None


def link_missing_parts(movie: Movie) -> int:
    match = Q(wikidata_id=movie.wikidata_id) if movie.wikidata_id else Q(pk__in=[])
    if movie.tmdb_id and movie.tmdb_type == TmdbType.MOVIE:
        match |= Q(tmdb_id=movie.tmdb_id)
    linked = 0
    for part in CollectionPart.objects.select_for_update().filter(match, movie__isnull=True):
        if CollectionPart.objects.filter(collection_id=part.collection_id, movie=movie).exists():
            part.delete()  # The title is already in this series: the placeholder is a duplicate.
            continue
        part.movie = movie
        part.titles, part.poster_path = {}, ""
        part.save(update_fields=["movie", "titles", "poster_path"])
        linked += 1
    return linked


def attach_tmdb_collection(movie: Movie, item: Mapping[str, Any]) -> Collection | None:
    belongs = item.get("belongs_to_collection")
    if not isinstance(belongs, dict) or not valid_id(belongs.get("id")):
        return None
    collection = Collection.objects.select_for_update().filter(tmdb_collection_id=belongs["id"]).first()
    if collection is None:
        collection = Collection.objects.create(source=CollectionSource.TMDB, tmdb_collection_id=belongs["id"])
        name = str(belongs.get("name") or "").strip()
        if name:
            fill_translations(collection, {"en": {"name": name}})
    if not collection.parts.filter(movie=movie).exists():
        tmdb_id = item.get("id") if valid_id(item.get("id")) else None
        placeholder = collection.parts.filter(tmdb_id=tmdb_id, movie__isnull=True).first() if tmdb_id else None
        if placeholder:
            placeholder.movie, placeholder.titles, placeholder.poster_path = movie, {}, ""
            placeholder.save(update_fields=["movie", "titles", "poster_path"])
        else:
            CollectionPart.objects.create(
                collection=collection, movie=movie, tmdb_id=tmdb_id, release_date=parse_date(item.get("release_date")),
            )
            moved = reorder(collection)
            CollectionPart.objects.bulk_update(moved, ["position"])
    return collection


def load_collection_after_import(collection: Collection | None, api: Any) -> None:
    """Staff import, after commit: a collection created by record_import gets its full list now."""
    if collection is None or collection.fetched_at is not None:
        return
    try:
        data = fetch_tmdb_collection(api, collection.tmdb_collection_id, database_films)
        if data is not None:
            save_collection(data)
    except Exception:
        logger.exception("Loading TMDB collection %s after a staff import failed", collection.tmdb_collection_id)


# ---------------------------------------------------------------- title page


@dataclass
class CollectionBlock:
    collection: Collection
    name: str
    parts: list[CollectionPart]


def visible_parts() -> Q:
    # A part we do not have is shown only with a date: an undated announcement says nothing.
    return Q(movie__isnull=False) | Q(release_date__isnull=False)


def collection_block(movie: Movie, language: str) -> CollectionBlock | None:
    """The one series shown on the title page: a TMDB collection first, else the smallest visible
    Wikidata series (the Avengers, not the whole MCU). None unless another part exists.
    Universes (kind=universe) never compete here: they have their own block (title_universes).

    Four queries whatever the size: the choice, the parts, their translations, the series name.
    """
    size = (
        CollectionPart.objects.filter(visible_parts(), collection=OuterRef("collection_id"))
        .order_by().values("collection_id").annotate(total=Count("pk")).values("total")
    )
    membership = (
        CollectionPart.objects.filter(movie=movie, collection__is_visible=True, collection__kind=CollectionKind.SERIES)
        .annotate(
            size=Subquery(size, output_field=IntegerField()),
            from_tmdb=Case(When(collection__tmdb_collection_id__isnull=False, then=Value(0)), default=Value(1)),
        )
        .filter(size__gte=2)
        .select_related("collection")
        .order_by("from_tmdb", "size", "collection_id")
        .first()
    )
    if membership is None:
        return None
    collection = membership.collection
    parts = list(
        collection.parts.filter(visible_parts())
        .select_related("movie")
        .prefetch_related("movie__translations")
        .order_by("position", "pk")
    )
    for part in parts:
        part.is_current = part.movie_id == movie.pk
        if part.movie_id:
            part.display_title = part.movie.safe_translation_getter(
                "wikidata_name", language_code=language, any_language=True,
            ) or part.movie.name
            part.display_year = part.movie.year or (part.release_date.year if part.release_date else None)
        else:
            part.display_title = part.title_in(language)
            part.display_year = part.release_date.year
    name = collection.safe_translation_getter("name", language_code=language, any_language=True) or ""
    return CollectionBlock(collection=collection, name=name, parts=parts)
