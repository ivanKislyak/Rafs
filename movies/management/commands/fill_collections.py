"""Fill Movie.tmdb_id/tmdb_type and the title series ("Other parts") for the whole catalogue.

    python manage.py fill_collections --dry-run     # everything except database writes
    python manage.py fill_collections

Stages; every network answer goes to the state cache first, so a rerun after Ctrl+C or a
failure repeats no request (answers older than --max-age-days are requested again):

1. TMDB identity. Evidence: the importers' manifests (read-only, validated as in
   backfill_tmdb_popularity) and Wikidata P4947/P4983 (SPARQL). When they disagree the title
   keeps an empty tmdb_id and is listed in conflicts.csv. Titles without any link: TMDB /find.
2. TMDB collections. belongs_to_collection comes from the importers' cached /movie details
   (TMDB /movie/{id} only when a film has none); /collection/{id} is always requested by this
   command, so new parts appear even when the importers' cache is old.
3. Wikidata series (P179) of our titles: the series must be a film series by P31; parts we do not
   have must be screen works (PART_TYPES) with a date. A series whose titles mostly form one TMDB
   collection is merged into it.
4. Writes, only now and under the importers' database lock: tmdb_id by bulk_update (no save(),
   so no signal fires), then each series in its own transaction.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, IntegrityError, transaction

from movies.management.commands.backfill_tmdb_popularity import Snapshot, SourceProblem, http_key
from movies.management.commands.import_popular_movies import (
    API, IMDB, QID, SPARQL, TMDB, clean, database_lock, run_lock,
)
from movies.models import Collection, CollectionKind, CollectionSource, Movie, TmdbType
from movies.services.title_collections import (
    CATALOGUE_THRESHOLD, LIST_TYPES, MERGE_SHARE, PART_TYPES, PROJECT_TYPES, SERIES_TYPES, SITE_LANGUAGES,
    CollectionData, PartData, fetch_tmdb_collection, parse_date, save_collection, valid_id,
)

MIN_DELAYS = {"tmdb": 0.6, "wikidata": 1.0, "sparql": 5.0}  # The importers' limits.
DETAIL_APPENDS = ("external_ids,translations", "external_ids,translations,keywords")  # Both importer layouts.
LABELS = " ".join(f"?{language}" for language in SITE_LANGUAGES)
LABEL_PATTERNS = " ".join(
    f'OPTIONAL {{ ?{{subject}} rdfs:label ?{language} FILTER(LANG(?{language}) = "{language}") }}'
    for language in SITE_LANGUAGES
)


def label_patterns(subject: str) -> str:
    return LABEL_PATTERNS.replace("{subject}", subject)


def qid_of(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def chunks(values: list, size: int) -> Iterator[list]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


class CollectionState:
    """This command's cache (the API client's state): one table, answers expire after max_age days."""

    def __init__(self, directory: Path, max_age_days: float, filename: str = "state.sqlite3") -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.db = sqlite3.connect(directory / filename)
        self.db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, fetched REAL NOT NULL)")
        self.db.commit()
        self.cutoff = time.time() - max_age_days * 86400
        self.hits = self.misses = 0

    def cached(self, key: str) -> tuple[bool, Any]:
        row = self.db.execute("SELECT value FROM cache WHERE key=? AND fetched>=?", (key, self.cutoff)).fetchone()
        if row:
            self.hits += 1
            return True, json.loads(row[0])
        self.misses += 1
        return False, None

    def put(self, key: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, json.dumps(value, ensure_ascii=False), time.time()))
        self.db.commit()

    def clear(self) -> None:
        self.db.execute("DELETE FROM cache")
        self.db.commit()


class ImporterCaches:
    """Cached TMDB /movie details of the importers, opened read-only; never written."""

    def __init__(self, paths: Iterable[Path]) -> None:
        self.sources = []
        for path in paths:
            source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            source.execute("PRAGMA query_only=ON")
            self.sources.append(source)

    def details(self, media: str, tmdb_id: int) -> dict | None:
        for source in self.sources:
            for append in DETAIL_APPENDS:
                key = http_key(f"{TMDB}/{media}/{tmdb_id}", {"language": "en-US", "append_to_response": append})
                row = source.execute("SELECT value FROM cache WHERE key=?", (key,)).fetchone()
                if row:
                    try:
                        item = json.loads(row[0])
                    except ValueError:
                        continue
                    if isinstance(item, dict) and item.get("id") == tmdb_id:
                        return item
        return None

    def close(self) -> None:
        for source in self.sources:
            source.close()


@dataclass
class TitleFacts:
    """What Wikidata says about one of our titles."""

    tmdb: set[tuple[str, int]] = field(default_factory=set)
    series: dict[str, str] = field(default_factory=dict)  # series QID → P1545 ("" without a number)


@dataclass
class Conflict:
    pk: int
    title: str
    reason: str
    candidates: str


class Command(BaseCommand):
    help = "Fill Movie.tmdb_id and title series from TMDB collections and Wikidata P179 (see the module docstring)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="No database writes; network answers are cached.")
        parser.add_argument("--state-dir", default=str(Path(settings.BASE_DIR) / ".rafs_import" / "collections"))
        parser.add_argument("--import-state", action="append", default=None,
                            help="Importer state.sqlite3 to read (repeatable). Default: every one under .rafs_import.")
        parser.add_argument("--limit", type=int, default=0, help="Only the first N titles by pk (a trial run); 0 = all.")
        parser.add_argument("--sparql-batch", type=int, default=250, help="QIDs per SPARQL query.")
        parser.add_argument("--write-batch", type=int, default=500, help="Titles per tmdb_id transaction.")
        parser.add_argument("--max-age-days", type=float, default=7.0, help="Cached answers older than this are requested again.")
        parser.add_argument("--refresh", action="store_true", help="Forget all cached answers of this command.")
        parser.add_argument("--tmdb-delay", type=float, default=MIN_DELAYS["tmdb"])
        parser.add_argument("--wikidata-delay", type=float, default=MIN_DELAYS["wikidata"])
        parser.add_argument("--sparql-delay", type=float, default=MIN_DELAYS["sparql"])

    # ------------------------------------------------------------ setup

    def handle(self, *args, **options):
        delays = {"tmdb": options["tmdb_delay"], "wikidata": options["wikidata_delay"], "sparql": options["sparql_delay"]}
        if any(not math.isfinite(value) or value < MIN_DELAYS[family] for family, value in delays.items()):
            raise CommandError("Минимальные паузы: TMDB 0.6 с, Wikidata 1 с, SPARQL 5 с.")
        if options["limit"] < 0 or not 1 <= options["sparql_batch"] <= 400 or options["write_batch"] < 1 or options["max_age_days"] < 0:
            raise CommandError("--limit ≥ 0, --sparql-batch 1..400, --write-batch ≥ 1, --max-age-days ≥ 0.")
        token = clean(os.getenv("TMDB_READ_TOKEN") or getattr(settings, "TMDB_READ_TOKEN", ""))
        api_key = clean(os.getenv("TMDB_API_KEY") or getattr(settings, "TMDB_API_KEY", ""))
        if not token and not api_key:
            raise CommandError("Нужен TMDB_READ_TOKEN или TMDB_API_KEY в .env.")
        directory = Path(options["state_dir"]).expanduser().resolve()
        import_states = self.import_states(options["import_state"], directory)
        self.options = options
        self.dry_run = options["dry_run"]
        self.stats = Counter()
        self.conflicts: list[Conflict] = []
        self.started = time.monotonic()
        self.stdout.write(f"State/cache: {directory}. Importer states: {len(import_states)}. Ctrl+C безопасен: повтори ту же команду.")
        with run_lock(directory), ExitStack() as stack:
            state = CollectionState(directory, options["max_age_days"])
            stack.callback(state.db.close)
            if options["refresh"]:
                state.clear()
            self.api = API(state, token, api_key, list(SITE_LANGUAGES), self.stdout.write, delays)
            stack.callback(self.api.session.close)
            caches = ImporterCaches(import_states)
            stack.callback(caches.close)
            try:
                self.run(state, caches, import_states)
            except KeyboardInterrupt:
                raise CommandError(
                    "Остановлено. Повтори ту же команду: ответы сайтов сохранены в кэше, "
                    "записанные серии и tmdb_id не пропадут, повторная запись их не задвоит."
                ) from None
            finally:
                self.report(state, directory)

    def import_states(self, given: list[str] | None, own: Path) -> list[Path]:
        if given is not None:
            paths = [Path(path).expanduser().resolve() for path in given]
        else:
            root = Path(settings.BASE_DIR) / ".rafs_import"
            paths = sorted(path.resolve() for path in root.rglob("state.sqlite3")) if root.is_dir() else []
        paths = [path for path in paths if own not in path.parents]
        missing = [str(path) for path in paths if not path.is_file()]
        if missing:
            raise CommandError(f"Нет файла состояния импортёра: {', '.join(missing)}")
        return paths

    def stage(self, name: str) -> None:
        self.stdout.write(f"[{(time.monotonic() - self.started) / 60:.1f} мин] {name}")

    def progress(self, label: str, done: int, total: int, started: float, every: int = 50) -> None:
        if done % every and done != total:
            return
        elapsed = time.monotonic() - started
        rest = elapsed / done * (total - done) if done else 0
        self.stdout.write(f"  {label}: {done}/{total}, прошло {elapsed / 60:.1f} мин, осталось ≈ {rest / 60:.1f} мин")

    # ------------------------------------------------------------ run

    def run(self, state: CollectionState, caches: ImporterCaches, import_states: list[Path]) -> None:
        movies = Movie.objects.order_by("pk").only("pk", "name", "year", "wikidata_id", "imdb_id", "tmdb_id", "tmdb_type")
        if self.options["limit"]:
            movies = movies[:self.options["limit"]]
        movies = list(movies)
        self.stats["titles"] = len(movies)
        self.by_qid = {movie.wikidata_id: movie.pk for movie in movies if movie.wikidata_id}

        self.stage(f"1/4 Wikidata: P4947/P4983/P179 для {len(self.by_qid)} тайтлов")
        facts = self.title_facts(list(self.by_qid))
        self.stage("1/4 Связь с TMDB: манифесты импортёров и Wikidata")
        links = self.tmdb_links(movies, facts, import_states)

        films = {tmdb_id: pk for pk, (media, tmdb_id) in links.items() if media == TmdbType.MOVIE}
        self.stage(f"2/4 TMDB: коллекции {len(films)} фильмов")
        tmdb_collections = self.tmdb_collections(films, caches)

        self.stage("3/4 Wikidata: серии P179")
        wikidata_collections = self.wikidata_collections(movies, facts, tmdb_collections)

        collections = tmdb_collections + wikidata_collections
        self.stats["collections"] = len(collections)
        self.stats["missing_parts"] = sum(1 for data in collections for part in data.parts if not part.movie_id)
        self.stats["titles_in_collections"] = len({part.movie_id for data in collections for part in data.parts if part.movie_id})
        self.stats["hidden_catalogues"] = sum(1 for data in collections if data.hidden)
        self.stats["skipped_undated"] += sum(data.skipped_undated for data in collections)

        self.stage("4/4 Запись" + (" (dry-run: пропущена)" if self.dry_run else ""))
        if self.dry_run:
            existing = set(Collection.objects.filter(tmdb_collection_id__in=[d.tmdb_collection_id for d in tmdb_collections])
                           .values_list("tmdb_collection_id", flat=True))
            existing |= set(Collection.objects.filter(kind=CollectionKind.SERIES, wikidata_id__in=[d.wikidata_id for d in wikidata_collections])
                            .values_list("wikidata_id", flat=True))
            for data in collections:
                self.stats["would_create" if (data.tmdb_collection_id or data.wikidata_id) not in existing else "would_update"] += 1
            return
        with database_lock():
            self.write_links(links, movies)
            started = time.monotonic()
            for number, data in enumerate(collections, start=1):
                try:
                    self.stats[f"collections_{save_collection(data)}"] += 1
                except DatabaseError as error:
                    self.stats["collection_write_errors"] += 1
                    self.stdout.write(f"  Серия {data.tmdb_collection_id or data.wikidata_id} не записана ({type(error).__name__}); повтори команду.")
                self.progress("серии записаны", number, len(collections), started, every=200)

    # ------------------------------------------------------------ stage 1

    def sparql(self, query: str) -> list[dict]:
        payload = self.api.get(SPARQL, {"query": query, "format": "json"})
        if not isinstance(payload, dict) or "results" not in payload:
            raise CommandError("SPARQL не вернул results; повтори позже, прогресс сохранён.")
        return [{key: value.get("value", "") for key, value in row.items()} for row in payload["results"]["bindings"]]

    def title_facts(self, qids: list[str]) -> dict[str, TitleFacts]:
        facts: dict[str, TitleFacts] = defaultdict(TitleFacts)
        batches = list(chunks(sorted(q for q in qids if QID.fullmatch(q)), self.options["sparql_batch"]))
        started = time.monotonic()
        for number, batch in enumerate(batches, start=1):
            values = " ".join(f"wd:{qid}" for qid in batch)
            rows = self.sparql(f"""#rafs:titles
SELECT ?item ?tmdbMovie ?tmdbTv ?series ?ordinal WHERE {{
  VALUES ?item {{ {values} }}
  OPTIONAL {{ ?item wdt:P4947 ?tmdbMovie }}
  OPTIONAL {{ ?item wdt:P4983 ?tmdbTv }}
  OPTIONAL {{
    ?item p:P179 ?statement . ?statement ps:P179 ?series .
    FILTER NOT EXISTS {{ ?statement wikibase:rank wikibase:DeprecatedRank }}
    OPTIONAL {{ ?statement pq:P1545 ?ordinal }}
  }}
}}""")
            for row in rows:
                item = facts[qid_of(row["item"])]
                for media, key in ((TmdbType.MOVIE, "tmdbMovie"), (TmdbType.TV, "tmdbTv")):
                    value = row.get(key, "")
                    if value.isdigit() and valid_id(int(value)):
                        item.tmdb.add((media, int(value)))
                if row.get("series"):
                    series = qid_of(row["series"])
                    # Two statements for one series: keep the number if any has one.
                    item.series[series] = item.series.get(series) or clean(row.get("ordinal"))
            self.progress("SPARQL пачки тайтлов", number, len(batches), started, every=20)
        return facts

    def tmdb_links(self, movies: list[Movie], facts: dict[str, TitleFacts], import_states: list[Path]) -> dict[int, tuple[str, int]]:
        """Movie pk → (media, TMDB ID). An existing tmdb_id is kept; a disagreement only goes to the conflicts."""
        decided: dict[int, tuple[str, int]] = {}
        with tempfile.TemporaryDirectory(prefix="rafs-collections-") as temporary, \
                closing(sqlite3.connect(Path(temporary) / "links.sqlite3")) as db:
            snapshot = Snapshot(db)  # Manifest checks of backfill_tmdb_popularity, in a throwaway SQLite.
            for path in import_states:
                snapshot.import_state(path)
            unresolved = []
            for movie in movies:
                wikidata = facts.get(movie.wikidata_id, TitleFacts()).tmdb if movie.wikidata_id else set()
                try:
                    manifest, _reason = snapshot.local_pair(movie)
                except SourceProblem:
                    confirmed = self.redirect_confirmed(snapshot, movie, wikidata)
                    if confirmed:
                        decided[movie.pk] = confirmed
                        self.stats["tmdb_by_redirect"] += 1
                    else:
                        self.conflict(movie, "манифесты импортёров противоречат друг другу", wikidata)
                    continue
                if manifest and wikidata and manifest not in wikidata:
                    self.conflict(movie, "манифест и Wikidata указывают на разные записи TMDB", {manifest, *wikidata})
                elif manifest:
                    decided[movie.pk] = manifest
                    self.stats["tmdb_by_manifest"] += 1
                elif len(wikidata) == 1:
                    decided[movie.pk] = next(iter(wikidata))
                    self.stats["tmdb_by_wikidata"] += 1
                elif wikidata:
                    self.conflict(movie, "в Wikidata несколько записей TMDB", wikidata)
                elif movie.tmdb_id is None:
                    unresolved.append(movie)
        if unresolved:
            self.stdout.write(f"  TMDB /find для {len(unresolved)} тайтлов без связи")
        for movie in unresolved:
            pair = self.find(movie)
            if pair:
                decided[movie.pk] = pair
                self.stats["tmdb_by_find"] += 1

        # One TMDB record, one title: a pair claimed twice is a conflict for every claimant.
        existing = {(movie.tmdb_type, movie.tmdb_id): movie.pk for movie in movies if movie.tmdb_id}
        existing.update({(media, tmdb_id): pk for pk, media, tmdb_id in Movie.objects.filter(tmdb_id__isnull=False)
                         .values_list("pk", "tmdb_type", "tmdb_id")})
        claims = Counter(decided.values())
        by_pk = {movie.pk: movie for movie in movies}
        links: dict[int, tuple[str, int]] = {}
        for movie in movies:
            if movie.tmdb_id:
                own = (movie.tmdb_type, movie.tmdb_id)
                links[movie.pk] = own
                self.stats["tmdb_already_set"] += 1
                if movie.pk in decided and decided[movie.pk] != own:
                    self.conflict(movie, "в базе уже другой tmdb_id (оставлен)", {own, decided[movie.pk]})
                continue
            pair = decided.get(movie.pk)
            if pair is None:
                continue
            owner = existing.get(pair)
            if claims[pair] > 1 or (owner is not None and owner != movie.pk):
                others = sorted(pk for pk, other in decided.items() if other == pair and pk != movie.pk)
                self.conflict(by_pk[movie.pk], f"та же запись TMDB у тайтлов {others or [owner]}", {pair})
                continue
            links[movie.pk] = pair
            self.stats["tmdb_new_links"] += 1
        self.stats["tmdb_unlinked"] = sum(1 for movie in movies if movie.pk not in links)
        return links

    @staticmethod
    def redirect_confirmed(snapshot: Snapshot, movie: Movie, wikidata: set[tuple[str, int]]) -> tuple[str, int] | None:
        """The manifest check fails when TMDB still names an old, merged QID (a Wikidata redirect).

        Not a guess when the manifests hold exactly one record for this title, nobody else claims
        it, the IMDb ID agrees, and our own QID's P4947/P4983 names that same record.
        """
        rows = snapshot.db.execute("SELECT DISTINCT media, id, imdb FROM links WHERE movie_pk=?", (movie.pk,)).fetchall()
        pairs = {(media, tmdb_id) for media, tmdb_id, _imdb in rows}
        if len(pairs) != 1 or wikidata != pairs:
            return None
        pair = next(iter(pairs))
        if any(movie.imdb_id and imdb and imdb != movie.imdb_id for _m, _i, imdb in rows):
            return None
        if snapshot.db.execute("SELECT 1 FROM links WHERE media=? AND id=? AND movie_pk!=? LIMIT 1", (*pair, movie.pk)).fetchone():
            return None
        return pair

    def find(self, movie: Movie) -> tuple[str, int] | None:
        candidates = set()
        for value, source, pattern in ((clean(movie.imdb_id), "imdb_id", IMDB), (clean(movie.wikidata_id), "wikidata_id", QID)):
            if not pattern.fullmatch(value):
                continue
            payload = self.api.get(f"{TMDB}/find/{value}", {"external_source": source, "language": "en-US"})
            for media in (TmdbType.MOVIE, TmdbType.TV):
                for row in (payload or {}).get(f"{media}_results") or []:
                    if isinstance(row, dict) and valid_id(row.get("id")):
                        candidates.add((str(media), row["id"]))
        if len(candidates) > 1:
            self.conflict(movie, "TMDB /find нашёл несколько записей", candidates)
            return None
        return next(iter(candidates), None)

    def conflict(self, movie: Movie, reason: str, candidates: Iterable[tuple[str, int]]) -> None:
        self.stats["tmdb_conflicts"] += 1
        self.conflicts.append(Conflict(
            movie.pk, movie.name, reason, ", ".join(f"{media}:{tmdb_id}" for media, tmdb_id in sorted(candidates)),
        ))

    # ------------------------------------------------------------ stage 2

    def tmdb_collections(self, films: dict[int, int], caches: ImporterCaches) -> list[CollectionData]:
        collection_ids: set[int] = set()
        fetched = 0
        started = time.monotonic()
        for number, tmdb_id in enumerate(sorted(films), start=1):
            item = caches.details(TmdbType.MOVIE, tmdb_id)
            if item is None:
                fetched += 1
                item = self.api.get(f"{TMDB}/movie/{tmdb_id}", {"language": "en-US"})
            belongs = (item or {}).get("belongs_to_collection")
            if isinstance(belongs, dict) and valid_id(belongs.get("id")):
                collection_ids.add(belongs["id"])
            self.progress("belongs_to_collection", number, len(films), started, every=5000)
        self.stats["films_without_importer_cache"] = fetched
        self.stdout.write(f"  Коллекций TMDB: {len(collection_ids)}; /movie запрошено для {fetched} фильмов")

        ours = lambda ids: {tmdb_id: films[tmdb_id] for tmdb_id in ids if tmdb_id in films}  # noqa: E731
        result = []
        started = time.monotonic()
        for number, collection_id in enumerate(sorted(collection_ids), start=1):
            data = fetch_tmdb_collection(self.api, collection_id, ours)
            if data is None:
                self.stats["tmdb_collections_gone"] += 1
            else:
                result.append(data)
            self.progress("/collection", number, len(collection_ids), started)
        return result

    # ------------------------------------------------------------ stage 3

    def wikidata_collections(self, movies: list[Movie], facts: dict[str, TitleFacts], tmdb: list[CollectionData]) -> list[CollectionData]:
        members: dict[str, dict[int, str]] = defaultdict(dict)  # series → our movie pk → P1545
        for qid, item in facts.items():
            pk = self.by_qid.get(qid)
            for series, ordinal in item.series.items():
                if pk is not None:
                    members[series][pk] = ordinal
        if not members:
            return []
        info = self.series_info(sorted(members))
        accepted = []
        for series in sorted(members):
            types = info.get(series, {}).get("types", set())
            if types & LIST_TYPES or not types & SERIES_TYPES:
                self.stats["series_rejected_p31"] += 1
            else:
                accepted.append(series)
        self.stdout.write(f"  Серий P179: {len(members)}, прошли проверку P31: {len(accepted)}")

        # Merge: most of the series' titles sit in one TMDB collection → that collection keeps the QID and numbers.
        owner: dict[int, CollectionData] = {}
        for data in tmdb:
            for part in data.parts:
                if part.movie_id:
                    owner.setdefault(part.movie_id, data)
        separate = []
        for series in accepted:
            ours = members[series]
            hits = Counter(id(owner[pk]) for pk in ours if pk in owner)
            best = max(hits.items(), key=lambda pair: pair[1], default=(None, 0))
            if best[0] is not None and best[1] / len(ours) >= MERGE_SHARE:
                target = next(data for data in tmdb if id(data) == best[0])
                if target.wikidata_id is None:
                    target.wikidata_id = series
                for part in target.parts:
                    if part.movie_id in ours and not part.ordinal:
                        part.ordinal = ours[part.movie_id]
                self.stats["series_merged_into_tmdb"] += 1
            else:
                separate.append(series)

        result = []
        found = self.series_members(separate)
        for series in separate:
            names = info.get(series, {}).get("names", {})
            parts = []
            skipped = 0
            for item in found.get(series, []):
                pk = self.by_qid.get(item["qid"])
                if pk is not None:
                    parts.append(PartData(movie_id=pk, wikidata_id=item["qid"], ordinal=item["ordinal"], release_date=item["date"]))
                elif item["types"] & PROJECT_TYPES:
                    self.stats["rejected_projects"] += 1
                elif not item["types"] & PART_TYPES:
                    self.stats["rejected_p31"] += 1
                elif item["date"] is None:
                    skipped += 1
                else:
                    parts.append(PartData(wikidata_id=item["qid"], tmdb_id=item["tmdb"], ordinal=item["ordinal"],
                                          release_date=item["date"], titles=item["titles"]))
            # Our titles the members query did not return (e.g. a QID redirect) still belong to the series.
            listed = {part.movie_id for part in parts}
            for pk, ordinal in members[series].items():
                if pk not in listed:
                    parts.append(PartData(movie_id=pk, ordinal=ordinal))
            ours_count = sum(1 for part in parts if part.movie_id)
            result.append(CollectionData(
                source=CollectionSource.WIKIDATA, names=names, parts=parts, wikidata_id=series,
                hidden=ours_count > CATALOGUE_THRESHOLD, skipped_undated=skipped,
            ))
        return result

    def series_info(self, series: list[str]) -> dict[str, dict]:
        info: dict[str, dict] = {}
        for batch in chunks(series, 200):
            values = " ".join(f"wd:{qid}" for qid in batch)
            rows = self.sparql(f"""#rafs:series
SELECT ?series (GROUP_CONCAT(DISTINCT STR(?type); separator=" ") AS ?types) {LABELS} WHERE {{
  VALUES ?series {{ {values} }}
  OPTIONAL {{ ?series wdt:P31 ?type }}
  {label_patterns("series")}
}} GROUP BY ?series {LABELS}""")
            for row in rows:
                info[qid_of(row["series"])] = {
                    "types": {qid_of(uri) for uri in row.get("types", "").split()},
                    "names": {language: row[language] for language in SITE_LANGUAGES if row.get(language)},
                }
        return info

    def series_members(self, series: list[str]) -> dict[str, list[dict]]:
        found: dict[str, list[dict]] = defaultdict(list)
        seen: set[tuple[str, str]] = set()
        batches = list(chunks(series, 25))
        started = time.monotonic()
        for number, batch in enumerate(batches, start=1):
            values = " ".join(f"wd:{qid}" for qid in batch)
            samples = " ".join(f"(SAMPLE(?{language}) AS ?l_{language})" for language in SITE_LANGUAGES)
            rows = self.sparql(f"""#rafs:members
SELECT ?series ?item (SAMPLE(?ordinal) AS ?number) (GROUP_CONCAT(DISTINCT STR(?type); separator=" ") AS ?types)
       (MIN(?date) AS ?released) (SAMPLE(?tmdb) AS ?tmdbMovie) {samples} WHERE {{
  VALUES ?series {{ {values} }}
  ?item p:P179 ?statement . ?statement ps:P179 ?series .
  FILTER NOT EXISTS {{ ?statement wikibase:rank wikibase:DeprecatedRank }}
  OPTIONAL {{ ?statement pq:P1545 ?ordinal }}
  OPTIONAL {{ ?item wdt:P31 ?type }}
  OPTIONAL {{ ?item wdt:P577 ?date }}
  OPTIONAL {{ ?item wdt:P4947 ?tmdb }}
  {label_patterns("item")}
}} GROUP BY ?series ?item""")
            for row in rows:
                key = (qid_of(row["series"]), qid_of(row["item"]))
                if key in seen or not QID.fullmatch(key[1]):
                    continue
                seen.add(key)
                tmdb = row.get("tmdbMovie", "")
                found[key[0]].append({
                    "qid": key[1],
                    "ordinal": clean(row.get("number")),
                    "types": {qid_of(uri) for uri in row.get("types", "").split()},
                    "date": parse_date(row.get("released")),
                    "tmdb": int(tmdb) if tmdb.isdigit() and valid_id(int(tmdb)) else None,
                    "titles": {language: row[f"l_{language}"] for language in SITE_LANGUAGES if row.get(f"l_{language}")},
                })
            self.progress("SPARQL пачки серий", number, len(batches), started, every=10)
        return found

    # ------------------------------------------------------------ stage 4

    def write_links(self, links: dict[int, tuple[str, int]], movies: list[Movie]) -> None:
        """QuerySet.bulk_update: no Movie.save(), so post_save (cache reset) and parler never run."""
        new = [movie for movie in movies if movie.tmdb_id is None and movie.pk in links]
        for batch in chunks(new, self.options["write_batch"]):
            pairs = {movie.pk: links[movie.pk] for movie in batch}
            try:
                with transaction.atomic():
                    self.update_links(pairs)
            except IntegrityError:
                # Someone (a staff import) took one of these records meanwhile: one by one, losers become conflicts.
                for pk, pair in pairs.items():
                    try:
                        with transaction.atomic():
                            self.update_links({pk: pair})
                    except IntegrityError:
                        self.conflict(next(movie for movie in batch if movie.pk == pk), "запись TMDB занята во время записи", {pair})

    def update_links(self, pairs: dict[int, tuple[str, int]]) -> None:
        rows = list(Movie.objects.select_for_update().filter(pk__in=pairs, tmdb_id__isnull=True).only("pk", "tmdb_id", "tmdb_type"))
        for movie in rows:
            movie.tmdb_type, movie.tmdb_id = pairs[movie.pk]
        Movie.objects.bulk_update(rows, ["tmdb_type", "tmdb_id"])
        self.stats["tmdb_written"] += len(rows)

    # ------------------------------------------------------------ report

    def report(self, state: CollectionState, directory: Path) -> None:
        if self.conflicts:
            path = directory / "conflicts.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["movie_pk", "name", "reason", "tmdb_candidates"])
                writer.writerows((c.pk, c.title, c.reason, c.candidates) for c in self.conflicts)
            self.stdout.write(f"Конфликты tmdb_id ({len(self.conflicts)}), tmdb_id оставлен пустым: {path}")
            for conflict in self.conflicts[:30]:
                self.stdout.write(f"  pk={conflict.pk} {conflict.title!r}: {conflict.reason} [{conflict.candidates}]")
        keys = [
            ("titles", "тайтлов просмотрено"),
            ("tmdb_already_set", "tmdb_id уже был"),
            ("tmdb_new_links", "новых связей с TMDB"),
            ("tmdb_written", "tmdb_id записано"),
            ("tmdb_by_manifest", "  из них по манифестам"),
            ("tmdb_by_wikidata", "  только по Wikidata"),
            ("tmdb_by_find", "  через TMDB /find"),
            ("tmdb_by_redirect", "  манифест + Wikidata, в TMDB старый QID (редирект)"),
            ("tmdb_conflicts", "конфликтов tmdb_id"),
            ("tmdb_unlinked", "без связи с TMDB"),
            ("collections", "серий найдено"),
            ("collections_created", "серий создано"),
            ("collections_updated", "серий обновлено"),
            ("collections_unchanged", "серий без изменений"),
            ("would_create", "серий было бы создано"),
            ("would_update", "серий было бы обновлено"),
            ("collection_write_errors", "серий не записано из-за ошибок"),
            ("titles_in_collections", "наших тайтлов в сериях"),
            ("missing_parts", "отсутствующих частей"),
            ("skipped_undated", "частей без даты отброшено"),
            ("rejected_p31", "частей отброшено проверкой P31"),
            ("rejected_projects", "film project отброшено"),
            ("series_rejected_p31", "серий Wikidata отброшено проверкой P31"),
            ("series_merged_into_tmdb", "серий Wikidata слито с коллекциями TMDB"),
            ("hidden_catalogues", f"серий скрыто как каталоги (> {CATALOGUE_THRESHOLD} наших тайтлов)"),
            ("tmdb_collections_gone", "коллекций TMDB больше нет (404)"),
            ("films_without_importer_cache", "фильмов без кэша импортёров (/movie запрошен)"),
        ]
        self.stdout.write(("DRY RUN — база не менялась. " if self.dry_run else "") + "Итог:")
        for key, label in keys:
            if key in self.stats or key in {"tmdb_conflicts", "rejected_p31", "collections"}:
                self.stdout.write(f"  {label}: {self.stats[key]}")
        self.stdout.write(f"  ответов из кэша / запросов в сеть: {state.hits} / {state.misses}; "
                          f"время: {(time.monotonic() - self.started) / 60:.1f} мин")
