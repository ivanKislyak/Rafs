"""Suggest a TMDB record for titles that still have no tmdb_id and, with --apply, write the clear ones.

    python manage.py link_legacy_tmdb           # report only, no database writes
    python manage.py link_legacy_tmdb --apply   # also write tmdb_id/tmdb_type where the answer is clear

Each source gives a set of TMDB records (type, id):
- wikidata:  P4947 (film) / P4983 (series) of the title's QID;
- imdb:      TMDB /find by the title's IMDb ID;
- manifests: the importers' manifests, read-only. For a title an importer saved: its record, checked
             as fill_collections does (Snapshot of backfill_tmdb_popularity); manifests that contradict
             each other send the title to manual review. For an old title without IDs: the records an
             importer skipped because of this title's name and year (find_existing's DUPLICATE_GUARD);
- search:    only for a title without QID and IMDb: TMDB /search/movie and /search/tv, exact name and year.

A record is written only when every source that applies to the title names that one record and no
other title holds it. Everything else is listed for manual editing in the admin (legacy_tmdb.csv).
"""
from __future__ import annotations

import csv
import math
import os
import re
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterable
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse

from movies.management.commands.backfill_tmdb_popularity import Snapshot, SourceProblem
from movies.management.commands.fill_collections import MIN_DELAYS, CollectionState, ImporterCaches
from movies.management.commands.import_popular_movies import (
    API, DUPLICATE_GUARD, IMDB, MEDIA_FIELDS, QID, TMDB, claim_values, clean, database_lock, run_lock,
)
from movies.models import Movie, TmdbType
from movies.services.title_collections import SITE_LANGUAGES, valid_id

Pair = tuple[str, int]

TMDB_PROPERTIES = {"P4947": TmdbType.MOVIE.value, "P4983": TmdbType.TV.value}
SEARCH_YEAR = {"movie": "primary_release_year", "tv": "first_air_date_year"}
ORIGINAL_TITLE = {"movie": "original_title", "tv": "original_name"}
SAVED = ("created", "updated", "existing")
MANIFESTS_DISAGREE = "манифесты импортёров противоречат друг другу"


def year_of(value: object) -> int | None:
    match = re.match(r"^([1-9]\d{3})-\d{2}-\d{2}$", clean(value))
    return int(match[1]) if match else None


def tmdb_titles(item: dict, media: str) -> set[str]:
    """Every title of a TMDB record, case-folded: its own, the original and the translated ones."""
    title_field = MEDIA_FIELDS[media][0]
    names = {item.get(title_field), item.get(ORIGINAL_TITLE[media])}
    for row in (item.get("translations") or {}).get("translations") or []:
        if isinstance(row, dict):
            names.add((row.get("data") or {}).get(title_field))
    return {clean(name).casefold() for name in names if clean(name)}


def label(item: dict, media: str) -> tuple[str, int | None]:
    return clean(item.get(MEDIA_FIELDS[media][0])), year_of(item.get(MEDIA_FIELDS[media][1]))


@dataclass
class Row:
    movie: Movie
    names: set[str]  # Case-folded: Movie.name and its translated names.
    sources: dict[str, set[Pair]] = field(default_factory=dict)  # Only the sources that apply to this title.
    problem: str = ""  # Found while collecting evidence; sends the title to manual review whatever the sources say.
    pair: Pair | None = None
    verdict: str = "manual"
    reason: str = ""


class Manifests:
    """The importers' manifests, opened read-only; never written."""

    def __init__(self, paths: Iterable[Path]) -> None:
        self.sources: list[tuple[sqlite3.Connection, bool]] = []
        self.paths: list[Path] = []  # Only real manifests: fill_collections' cache lives under .rafs_import too.
        for path in paths:
            db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            db.execute("PRAGMA query_only=ON")
            columns = {row[1] for row in db.execute("PRAGMA table_info(manifest)")}
            if {"tmdb_id", "status", "movie_pk", "reason"} <= columns:
                self.sources.append((db, "media_type" in columns))
                self.paths.append(path)
            else:
                db.close()

    def checked(self, rows: list[Row], saved: dict[int, set[Pair]]) -> None:
        """The record of each title with IDs, as fill_collections reads it: QID/IMDb of the cached details must agree."""
        with tempfile.TemporaryDirectory(prefix="rafs-legacy-tmdb-") as temporary, \
                closing(sqlite3.connect(Path(temporary) / "links.sqlite3")) as db:
            snapshot = Snapshot(db)
            for path in self.paths:
                snapshot.import_state(path)
            for row in rows:
                try:
                    pair, _reason = snapshot.local_pair(row.movie)
                except SourceProblem:
                    row.sources["manifests"], row.problem = saved[row.movie.pk], MANIFESTS_DISAGREE
                    continue
                row.sources["manifests"] = {pair} if pair else set()

    def saved(self, pks: list[int]) -> dict[int, set[Pair]]:
        """Movie pk → the TMDB records an importer saved into that title."""
        result: dict[int, set[Pair]] = {pk: set() for pk in pks}
        marks = ",".join("?" * len(pks))
        for db, has_media in self.sources:
            media = "media_type" if has_media else "'movie'"
            query = (f"SELECT movie_pk,{media},tmdb_id FROM manifest "
                     f"WHERE status IN ({','.join('?' * len(SAVED))}) AND movie_pk IN ({marks})")
            for pk, kind, tmdb_id in db.execute(query, [*SAVED, *pks]):
                if kind in MEDIA_FIELDS and valid_id(tmdb_id):
                    result[pk].add((kind, tmdb_id))
        return result

    def guard_skips(self) -> set[Pair]:
        """The TMDB records an importer skipped because a title with the same name and year had no IDs."""
        result = set()
        for db, has_media in self.sources:
            media = "media_type" if has_media else "'movie'"
            for kind, tmdb_id in db.execute(f"SELECT {media},tmdb_id FROM manifest WHERE status='skipped' AND reason=?",
                                            (DUPLICATE_GUARD,)):
                if kind in MEDIA_FIELDS and valid_id(tmdb_id):
                    result.add((kind, tmdb_id))
        return result

    def close(self) -> None:
        for db, _has_media in self.sources:
            db.close()


class Command(BaseCommand):
    help = "Suggest TMDB records for titles without tmdb_id; --apply writes the unambiguous ones (see the module docstring)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write tmdb_id/tmdb_type where every source agrees. Default: report only.")
        parser.add_argument("--state-dir", default=str(Path(settings.BASE_DIR) / ".rafs_import" / "legacy-tmdb"))
        parser.add_argument("--import-state", action="append", default=None,
                            help="Importer state.sqlite3 to read (repeatable). Default: every manifest under .rafs_import.")
        parser.add_argument("--max-age-days", type=float, default=7.0, help="Cached answers older than this are requested again.")
        parser.add_argument("--tmdb-delay", type=float, default=MIN_DELAYS["tmdb"])
        parser.add_argument("--wikidata-delay", type=float, default=MIN_DELAYS["wikidata"])

    def handle(self, *args, **options):
        delays = {"tmdb": options["tmdb_delay"], "wikidata": options["wikidata_delay"], "sparql": MIN_DELAYS["sparql"]}
        if any(not math.isfinite(value) or value < MIN_DELAYS[family] for family, value in delays.items()):
            raise CommandError("Минимальные паузы: TMDB 0.6 с, Wikidata 1 с.")
        if options["max_age_days"] < 0:
            raise CommandError("--max-age-days ≥ 0.")
        token = clean(os.getenv("TMDB_READ_TOKEN") or getattr(settings, "TMDB_READ_TOKEN", ""))
        api_key = clean(os.getenv("TMDB_API_KEY") or getattr(settings, "TMDB_API_KEY", ""))
        if not token and not api_key:
            raise CommandError("Нужен TMDB_READ_TOKEN или TMDB_API_KEY в .env.")
        directory = Path(options["state_dir"]).expanduser().resolve()
        paths = self.import_states(options["import_state"])
        self.labels: dict[Pair, tuple[str, int | None]] = {}
        self.stats: Counter = Counter()
        with run_lock(directory), ExitStack() as stack:
            # Not state.sqlite3: fill_collections reads every state.sqlite3 under .rafs_import as a manifest.
            state = CollectionState(directory, options["max_age_days"], filename="cache.sqlite3")
            stack.callback(state.db.close)
            self.api = API(state, token, api_key, list(SITE_LANGUAGES), self.stdout.write, delays)
            stack.callback(self.api.session.close)
            self.caches = ImporterCaches(paths)
            stack.callback(self.caches.close)
            manifests = Manifests(paths)
            stack.callback(manifests.close)
            rows = self.collect(manifests)
            self.decide(rows)
            if options["apply"]:
                with database_lock():
                    self.write(rows)
            self.report(rows, directory, options["apply"])

    def import_states(self, given: list[str] | None) -> list[Path]:
        if given is not None:
            paths = [Path(path).expanduser().resolve() for path in given]
        else:
            root = Path(settings.BASE_DIR) / ".rafs_import"
            paths = sorted(path.resolve() for path in root.rglob("state.sqlite3")) if root.is_dir() else []
        missing = [str(path) for path in paths if not path.is_file()]
        if missing:
            raise CommandError(f"Нет файла состояния импортёра: {', '.join(missing)}")
        return paths

    # ------------------------------------------------------------ evidence

    def collect(self, manifests: Manifests) -> list[Row]:
        movies = list(Movie.objects.filter(tmdb_id__isnull=True).order_by("pk")
                      .prefetch_related("translations").only("pk", "name", "year", "wikidata_id", "imdb_id"))
        rows = []
        for movie in movies:
            names = {clean(movie.name).casefold()}
            names.update(clean(t.wikidata_name).casefold() for t in movie.translations.all() if clean(t.wikidata_name))
            rows.append(Row(movie, {name for name in names if name}))
        self.stats["titles"] = len(rows)
        if not rows:
            return rows
        saved = manifests.saved([row.movie.pk for row in rows])
        qids = [row.movie.wikidata_id for row in rows if QID.fullmatch(clean(row.movie.wikidata_id))]
        entities = self.api.entities(qids, claims=True) if qids else {}
        legacy = [row for row in rows if not self.has_ids(row.movie)]
        guard = self.guard_candidates(manifests, legacy)
        for row in rows:
            movie = row.movie
            if QID.fullmatch(clean(movie.wikidata_id)):
                row.sources["wikidata"] = self.wikidata_pairs(entities.get(movie.wikidata_id) or {})
            if IMDB.fullmatch(clean(movie.imdb_id)):
                row.sources["imdb"] = self.find(movie.imdb_id)
            if not self.has_ids(movie):
                row.sources["manifests"] = guard.get(movie.pk, set())
                row.sources["search"] = self.search(row)
        manifests.checked([row for row in rows if self.has_ids(row.movie)], saved)
        return rows

    @staticmethod
    def has_ids(movie: Movie) -> bool:
        return bool(QID.fullmatch(clean(movie.wikidata_id)) or IMDB.fullmatch(clean(movie.imdb_id)))

    def guard_candidates(self, manifests: Manifests, legacy: list[Row]) -> dict[int, set[Pair]]:
        """Old title pk → the skipped records whose TMDB title and year are this title's (as the guard compared)."""
        result: dict[int, set[Pair]] = {}
        for pair in sorted(manifests.guard_skips()):
            item = self.caches.details(*pair)
            if item is None:
                continue
            self.labels[pair] = label(item, pair[0])
            titles, year = tmdb_titles(item, pair[0]), year_of(item.get(MEDIA_FIELDS[pair[0]][1]))
            for row in legacy:
                if row.names & titles and (row.movie.year is None or year is None or row.movie.year == year):
                    result.setdefault(row.movie.pk, set()).add(pair)
        return result

    @staticmethod
    def wikidata_pairs(entity: dict) -> set[Pair]:
        pairs = set()
        for prop, media in TMDB_PROPERTIES.items():
            for value in claim_values(entity, prop):
                number = int(value) if isinstance(value, str) and value.isdigit() else None
                if valid_id(number):
                    pairs.add((media, number))
        return pairs

    def find(self, imdb: str) -> set[Pair]:
        payload = self.api.get(f"{TMDB}/find/{imdb}", {"external_source": "imdb_id", "language": "en-US"}) or {}
        pairs = set()
        for media in MEDIA_FIELDS:
            for item in payload.get(f"{media}_results") or []:
                if isinstance(item, dict) and valid_id(item.get("id")):
                    pairs.add((media, item["id"]))
                    self.labels[(media, item["id"])] = label(item, media)
        return pairs

    def search(self, row: Row) -> set[Pair]:
        """Exact name and year only; without a year the search is too loose to count."""
        movie = row.movie
        if not movie.year or not clean(movie.name):
            return set()
        pairs = set()
        for media in MEDIA_FIELDS:
            payload = self.api.get(f"{TMDB}/search/{media}", {
                "query": clean(movie.name), SEARCH_YEAR[media]: movie.year,
                "include_adult": "false", "language": "en-US", "page": 1,
            }) or {}
            for item in payload.get("results") or []:
                if not isinstance(item, dict) or not valid_id(item.get("id")):
                    continue
                title, year = label(item, media)
                if year == movie.year and row.names & tmdb_titles(item, media):
                    pairs.add((media, item["id"]))
                    self.labels[(media, item["id"])] = (title, year)
        return pairs

    # ------------------------------------------------------------ decision

    def decide(self, rows: list[Row]) -> None:
        for row in rows:
            empty = [source for source, pairs in row.sources.items() if not pairs]
            found = set().union(*row.sources.values())
            if row.problem:
                row.reason = row.problem
            elif not found:
                row.reason = "ни один источник не дал кандидата"
            elif empty:
                row.reason = f"нет ответа: {', '.join(empty)}"
            elif len(found) > 1:
                row.reason = "источники расходятся" if all(len(p) == 1 for p in row.sources.values()) else "несколько кандидатов"
            else:
                row.pair = next(iter(found))
        # One TMDB record, one title: a record claimed twice, or already held by another title, is for a human.
        decided = [row for row in rows if row.pair]
        claims = Counter(row.pair for row in decided)
        held = Q(pk__in=[])
        for pair in claims:
            held |= Q(tmdb_type=pair[0], tmdb_id=pair[1])
        owners = {(kind, number): pk for pk, kind, number in Movie.objects.filter(held).values_list("pk", "tmdb_type", "tmdb_id")}
        for row in decided:
            if claims[row.pair] > 1:
                others = [other.movie.pk for other in decided if other.pair == row.pair and other is not row]
                row.reason = f"та же запись TMDB предложена тайтлам {others}"
            elif row.pair in owners:
                row.reason = f"запись TMDB уже у тайтла #{owners[row.pair]}"
            else:
                row.verdict = "would_apply"
                continue
            row.pair = None

    def write(self, rows: list[Row]) -> None:
        """One UPDATE per title, so a record taken meanwhile fails alone. No save(): signals stay out, as in fill_collections."""
        for row in rows:
            if row.verdict != "would_apply":
                continue
            try:
                with transaction.atomic():
                    written = Movie.objects.filter(pk=row.movie.pk, tmdb_id__isnull=True).update(
                        tmdb_type=row.pair[0], tmdb_id=row.pair[1])
            except IntegrityError:
                row.verdict, row.reason = "manual", "запись TMDB заняли во время записи"
                continue
            if written:
                row.verdict = "applied"
            else:
                row.verdict, row.reason = "manual", "tmdb_id заполнили во время работы команды"

    # ------------------------------------------------------------ report

    def describe(self, pairs: set[Pair]) -> str:
        parts = []
        for pair in sorted(pairs):
            if pair not in self.labels:
                item = self.caches.details(*pair) or self.api.get(f"{TMDB}/{pair[0]}/{pair[1]}", {"language": "en-US"})
                self.labels[pair] = label(item, pair[0]) if isinstance(item, dict) else ("нет в TMDB", None)
            title, year = self.labels[pair]
            parts.append(f"{pair[0]} {pair[1]} «{title}» {year or '?'}")
        return "; ".join(parts)

    def report(self, rows: list[Row], directory: Path, applied: bool) -> None:
        path = directory / "legacy_tmdb.csv"
        columns = ["wikidata", "imdb", "manifests", "search"]
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["movie_pk", "name", "year", "verdict", "tmdb", "reason", *columns, "admin"])
            for row in rows:
                movie = row.movie
                cells = [self.describe(row.sources[source]) if source in row.sources else "—" for source in columns]
                tmdb = f"{row.pair[0]}:{row.pair[1]}" if row.pair else ""
                admin = reverse("admin:movies_movie_change", args=[movie.pk])
                writer.writerow([movie.pk, movie.name, movie.year or "", row.verdict, tmdb, row.reason, *cells, admin])
                self.stats[row.verdict] += 1
                line = f"#{movie.pk} {movie.name} ({movie.year or '?'}): "
                line += f"{row.verdict} {tmdb}" if row.pair else f"вручную – {row.reason}"
                self.stdout.write(line)
                for source in columns:
                    if source in row.sources:
                        self.stdout.write(f"    {source}: {self.describe(row.sources[source]) or '—'}")
        self.stdout.write(("" if applied else "Только отчёт, база не менялась (запиши с --apply). ") + f"Отчёт: {path}")
        self.stdout.write(f"Тайтлов без tmdb_id: {self.stats['titles']}; записано: {self.stats['applied']}; "
                          f"можно записать: {self.stats['would_apply']}; вручную: {self.stats['manual']}.")
