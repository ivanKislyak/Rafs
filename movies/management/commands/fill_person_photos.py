"""Fill Person.photo_url and Person.tmdb_id from TMDB, matched by exact identifiers only.

1. Wikidata, one SPARQL query per --batch people: the TMDB person ID (P4985) and the IMDb ID (P345).
2. TMDB /person/{id} (with external_ids) gives the portrait. A person whose item has no TMDB ID but
   exactly one IMDb ID is looked up with /find/{nm…}?external_source=imdb_id, which must return
   exactly one person, then read the same way.
3. The answer is accepted only when TMDB's own Wikidata/IMDb IDs, if it has them, agree with ours.
   Never by name.

Only the link is stored (https://image.tmdb.org/t/p/w185/…); pages show it through /tmdb-media/.

Progress. Person.photo_checked_at is set only after TMDB answered for the person (with or without a
portrait). A network error, 429 or 5xx that outlasts the retries of import_popular_movies.API stops
the run and marks nobody. People that cannot be matched (no IDs, several IDs, IDs that disagree, a
TMDB ID already taken) are recorded in --state-dir and skipped by later runs (--retry-skipped asks
again). The state also caches API answers for 30 days, so a rerun does not repeat requests; TMDB
allows keeping its data at most six months, and --recheck-days re-reads older portraits.

Serialized with the other importers by their PostgreSQL advisory lock and with itself by the
state-dir lock.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from django.db.models import F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from core.sitemaps import PeopleSitemap
from movies.management.commands.import_popular_movies import (
    API, QID, SPARQL, TMDB, batches, clean, database_lock, interrupted_error, run_lock, stopping_signals,
)
from movies.models import GlobalSearchIndex
from movies.movie_models import Person

PHOTO_BASE = "https://image.tmdb.org/t/p/w185"
IMDB_PERSON = re.compile(r"nm\d{7,}\Z")
TMDB_ID = re.compile(r"[1-9]\d{0,9}\Z")
# What the /tmdb-media/ proxy accepts (nginx location); anything else is not stored.
PROFILE_PATH = re.compile(r"/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|webp)\Z")
CACHE_DAYS = 30


class PhotoState:
    """--state-dir/state.sqlite3: API answers with their age, and people skipped for a reason."""

    def __init__(self, directory: Path):
        self.db = sqlite3.connect(directory / "state.sqlite3")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, stored REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS skipped (person_pk INTEGER PRIMARY KEY, reason TEXT NOT NULL);
        """)
        self.db.commit()

    def meta(self, key: str):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_meta(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value)))
        self.db.commit()

    def cached(self, key: str, max_age: float | None = None) -> tuple[bool, object]:
        row = self.db.execute("SELECT value, stored FROM cache WHERE key=?", (key,)).fetchone()
        if row is None or time.time() - row[1] > min(max_age or CACHE_DAYS * 86400, CACHE_DAYS * 86400):
            return False, None
        return True, json.loads(row[0])

    def put(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, json.dumps(value), time.time()))
        self.db.commit()

    def skipped(self) -> set[int]:
        return {row[0] for row in self.db.execute("SELECT person_pk FROM skipped")}

    def skip(self, pk: int, reason: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO skipped VALUES (?,?)", (pk, reason))
        self.db.commit()

    def forget_skipped(self) -> None:
        self.db.execute("DELETE FROM skipped")
        self.db.commit()


@dataclass
class Outcome:
    status: str  # "photo", "no_photo" (TMDB answered) or a skip reason
    tmdb_id: int | None = None
    photo_url: str = ""

    @property
    def answered(self) -> bool:
        return self.status in {"photo", "no_photo"}


def wikidata_ids(api: API, qids: list[str]) -> dict[str, tuple[set[str], set[str]]]:
    """QID -> (TMDB person IDs, IMDb person IDs) for one batch, one SPARQL query."""
    values = " ".join(f"wd:{qid}" for qid in qids)
    query = (
        "PREFIX wd: <http://www.wikidata.org/entity/> PREFIX wdt: <http://www.wikidata.org/prop/direct/> "
        f"SELECT ?item ?tmdb ?imdb WHERE {{ VALUES ?item {{ {values} }} "
        "OPTIONAL { ?item wdt:P4985 ?tmdb } OPTIONAL { ?item wdt:P345 ?imdb } }"
    )
    data = api.get(SPARQL, {"query": query, "format": "json"})
    if not data or "results" not in data:
        raise CommandError("SPARQL не вернул results; прогресс сохранён, повтори позже.")
    found: dict[str, tuple[set[str], set[str]]] = {qid: (set(), set()) for qid in qids}
    for row in data["results"]["bindings"]:
        qid = row["item"]["value"].rsplit("/", 1)[-1]
        if qid not in found:
            continue
        tmdb = clean(row.get("tmdb", {}).get("value"))
        imdb = clean(row.get("imdb", {}).get("value"))
        if TMDB_ID.fullmatch(tmdb):
            found[qid][0].add(tmdb)
        if IMDB_PERSON.fullmatch(imdb):
            found[qid][1].add(imdb)
    return found


def tmdb_person(api: API, tmdb_id: int, qid: str, imdb_ids: set[str]) -> Outcome:
    data = api.get(f"{TMDB}/person/{tmdb_id}", {"append_to_response": "external_ids"})
    if not data or data.get("id") != tmdb_id:
        return Outcome("tmdb_not_found")
    external = data.get("external_ids") or {}
    their_qid = clean(external.get("wikidata_id"))
    if their_qid and their_qid != qid:
        return Outcome("wikidata_mismatch")
    their_imdb = clean(data.get("imdb_id") or external.get("imdb_id"))
    if their_imdb and imdb_ids and their_imdb not in imdb_ids:
        return Outcome("imdb_mismatch")
    path = clean(data.get("profile_path"))
    if PROFILE_PATH.fullmatch(path):
        return Outcome("photo", tmdb_id, PHOTO_BASE + path)
    return Outcome("no_photo", tmdb_id)


def match(api: API, qid: str, tmdb_ids: set[str], imdb_ids: set[str]) -> Outcome:
    if len(tmdb_ids) > 1:
        return Outcome("several_tmdb_ids")
    if tmdb_ids:
        return tmdb_person(api, int(next(iter(tmdb_ids))), qid, imdb_ids)
    if len(imdb_ids) > 1:
        return Outcome("several_imdb_ids")
    if not imdb_ids:
        return Outcome("no_ids")
    imdb = next(iter(imdb_ids))
    data = api.get(f"{TMDB}/find/{imdb}", {"external_source": "imdb_id"})
    people = (data or {}).get("person_results") or []
    if len(people) != 1 or not isinstance(people[0].get("id"), int):
        return Outcome("find_ambiguous" if people else "find_none")
    return tmdb_person(api, people[0]["id"], qid, imdb_ids)


class Command(BaseCommand):
    help = "Fill people's TMDB portraits by exact IDs (Wikidata P4985/P345). Dry run with --dry-run."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true",
                            help="Не менять Django БД; кэш API и список пропущенных сохраняются.")
        parser.add_argument("--limit", type=int, default=0, help="Сколько людей обработать за запуск; 0 = всех.")
        parser.add_argument("--batch", type=int, default=200, help="QID в одном SPARQL-запросе (до 400).")
        parser.add_argument("--state-dir", default=str(Path(settings.BASE_DIR) / ".rafs_person_photos"))
        parser.add_argument("--retry-skipped", action="store_true",
                            help="Снова спросить людей, пропущенных раньше (нет ID, несовпадения).")
        parser.add_argument("--recheck-days", type=int, default=0,
                            help="Перепроверить людей, проверенных раньше N дней назад; 0 = только непроверенных.")
        parser.add_argument("--tmdb-delay", type=float, default=0.25)
        parser.add_argument("--sparql-delay", type=float, default=5.0)
        parser.add_argument("--maxlag-wait", type=int, default=1800)

    def handle(self, *args, **options) -> None:
        if options["limit"] < 0 or not 1 <= options["batch"] <= 400 or options["recheck_days"] < 0:
            raise CommandError("--limit ≥ 0, 1 ≤ --batch ≤ 400, --recheck-days ≥ 0.")
        if options["tmdb_delay"] < 0.1 or options["sparql_delay"] < 1:
            raise CommandError("Не чаще 10 запросов в секунду к TMDB и одного в секунду к SPARQL.")
        token = clean(os.getenv("TMDB_READ_TOKEN") or getattr(settings, "TMDB_READ_TOKEN", ""))
        api_key = clean(os.getenv("TMDB_API_KEY") or getattr(settings, "TMDB_API_KEY", ""))
        if not token and not api_key:
            raise CommandError("Добавь TMDB_READ_TOKEN (API Read Access Token) или TMDB_API_KEY в .env и запусти снова.")
        directory = Path(options["state_dir"]).expanduser().resolve()
        dry_run = options["dry_run"]
        self.stdout.write(f"State: {directory}. {'Dry run: Django БД не меняется. ' if dry_run else ''}"
                          "Ctrl+C и SIGTERM останавливают безопасно.")
        with run_lock(directory), database_lock(), stopping_signals() as stopped:
            state = PhotoState(directory)
            database = settings.DATABASES["default"]
            owner = [connection.vendor, str(database["NAME"]), database.get("HOST", ""), database.get("PORT", "")]
            if state.meta("database") not in (None, owner):
                raise CommandError("Этот state-dir принадлежит другой БД. Укажи другой --state-dir.")
            state.set_meta("database", owner)
            if options["retry_skipped"]:
                state.forget_skipped()
            api = API(state, token, api_key, ["en"], self.stdout.write, {
                "tmdb": options["tmdb_delay"], "sparql": options["sparql_delay"], "wikidata": 1.0,
            }, maxlag_wait=options["maxlag_wait"])
            try:
                self.run(api, state, options, dry_run)
            except KeyboardInterrupt:
                raise interrupted_error(stopped, "Остановлено. Уже проверенные люди сохранены; запусти ту же команду, чтобы продолжить.")
            finally:
                state.db.close()

    def queue(self, options: dict, skipped: set[int]) -> list[tuple[int, str]]:
        """People to ask, the best known first: their pages are the ones people open and search finds."""
        due = Q(photo_checked_at__isnull=True)
        if options["recheck_days"]:
            due |= Q(photo_checked_at__lt=timezone.now() - timedelta(days=options["recheck_days"]))
        popularity = GlobalSearchIndex.objects.filter(
            content_type=ContentType.objects.get_for_model(Person), object_id=OuterRef("pk"),
        ).values("tmdb_popularity")[:1]
        rows = (
            Person.objects.filter(due)
            .annotate(popularity=Coalesce(Subquery(popularity), Value(0.0)))
            .order_by(F("popularity").desc(), "pk")
            .values_list("pk", "wikidata_id")
        )
        queue = [(pk, qid) for pk, qid in rows.iterator(chunk_size=5000) if pk not in skipped and QID.fullmatch(qid)]
        return queue[:options["limit"]] if options["limit"] else queue

    def run(self, api: API, state: PhotoState, options: dict, dry_run: bool) -> None:
        queue = self.queue(options, state.skipped())
        self.stdout.write(f"К обработке: {len(queue)} человек.")
        counts: Counter[str] = Counter()
        started = time.monotonic()
        done = 0
        for group in batches(queue, options["batch"]):
            identifiers = wikidata_ids(api, [qid for _, qid in group])
            for pk, qid in group:
                outcome = match(api, qid, *identifiers[qid])
                if outcome.answered and outcome.tmdb_id is not None and Person.objects.filter(
                        tmdb_id=outcome.tmdb_id).exclude(pk=pk).exists():
                    outcome = Outcome("tmdb_id_taken")
                counts[outcome.status] += 1
                if not outcome.answered:
                    state.skip(pk, outcome.status)
                elif not dry_run:
                    # One small UPDATE per person: a stop loses nothing that TMDB already answered.
                    Person.objects.filter(pk=pk).update(
                        tmdb_id=outcome.tmdb_id, photo_url=outcome.photo_url, photo_checked_at=timezone.now(),
                    )
                done += 1
            elapsed = time.monotonic() - started
            left = (len(queue) - done) * elapsed / done if done else 0
            self.stdout.write(f"{done}/{len(queue)}: с фото {counts['photo']}, без фото {counts['no_photo']}, "
                              f"пропущено {done - counts['photo'] - counts['no_photo']}; осталось ≈ {left / 3600:.1f} ч")
        if counts:
            self.stdout.write("Итог: " + ", ".join(f"{status} {number}" for status, number in counts.most_common()))
        if not dry_run and counts["photo"]:
            cache.delete(PeopleSitemap.CACHE_KEY)  # two titles and a new photo: the page joins the sitemap
        self.stdout.write(self.style.SUCCESS("Dry run: ничего не записано." if dry_run else "Готово."))
