"""Fill the universes ("From the same universe", Collection.kind = universe) for the whole catalogue.

    python manage.py fill_universes --dry-run     # everything except database writes
    python manage.py fill_universes

Rules: movies.services.title_universes. Stages:

1. Wikidata (SPARQL, cached like fill_collections and in the same state directory): P155/P156,
   P144/P4969 and P8345 of our titles.
2. Franchises of 2..40 of our titles: P31 and names (SPARQL).
3. Groups, in memory; countries come from our database.
4. Writes, only now and under the importers' database lock: each universe in its own
   transaction, then the universes this command made earlier and no longer finds are deleted.
   Series (kind = series) are never read or written; universes staff made (source Manual)
   or hid are never changed.

Ctrl+C is safe at any moment: network answers stay in the cache, every universe is written
in its own transaction, and a rerun finishes the job without repeating requests.
"""
from __future__ import annotations

import json
import math
import time
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from movies.management.commands.fill_collections import (
    LABELS, MIN_DELAYS, CollectionState, chunks, label_patterns, qid_of,
)
from movies.management.commands.import_popular_movies import (
    API, QID, SPARQL, database_lock, interrupted_error, run_lock, stopping_signals,
)
from movies.models import Movie
from movies.services.title_collections import SITE_LANGUAGES
from movies.services.title_universes import (
    UNIVERSE_LIMIT, Relations, UniverseData, build_universes, delete_stale, match_stored, save_universe,
    stored_universes,
)

PAIR_PROPERTIES = {"P155": "chain", "P156": "chain", "P144": "adaptation", "P4969": "adaptation"}
PROPERTIES = (*PAIR_PROPERTIES, "P8345")
# Deleting more than this share of the universes the command made is a sign of a broken answer.
DELETE_SHARE_GUARD = 0.2


class Command(BaseCommand):
    help = "Fill the universes of titles from Wikidata P155/P156, P144/P4969 and P8345 (see the module docstring)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="No database writes; network answers are cached.")
        parser.add_argument("--state-dir", default=str(Path(settings.BASE_DIR) / ".rafs_import" / "collections"),
                            help="The cache of fill_collections; both commands share it and its lock.")
        parser.add_argument("--sparql-batch", type=int, default=250, help="QIDs per SPARQL query.")
        parser.add_argument("--max-age-days", type=float, default=7.0, help="Cached answers older than this are requested again.")
        parser.add_argument("--sparql-delay", type=float, default=MIN_DELAYS["sparql"])
        parser.add_argument("--allow-mass-delete", action="store_true",
                            help=f"Delete stale universes even when they are more than {DELETE_SHARE_GUARD:.0%}% of the stored ones.")

    def handle(self, *args, **options):
        if not math.isfinite(options["sparql_delay"]) or options["sparql_delay"] < MIN_DELAYS["sparql"]:
            raise CommandError("Минимальная пауза SPARQL – 5 с.")
        if not 1 <= options["sparql_batch"] <= 400 or options["max_age_days"] < 0:
            raise CommandError("--sparql-batch 1..400, --max-age-days ≥ 0.")
        directory = Path(options["state_dir"]).expanduser().resolve()
        self.options = options
        self.dry_run = options["dry_run"]
        self.stats = Counter()
        self.started = time.monotonic()
        self.stdout.write(f"State/cache: {directory}. Ctrl+C и SIGTERM безопасны: повтори ту же команду.")
        self.status = "failed"
        with run_lock(directory), ExitStack() as stack:
            stopped = stack.enter_context(stopping_signals())
            state = CollectionState(directory, options["max_age_days"])
            stack.callback(state.db.close)
            delays = {**MIN_DELAYS, "sparql": options["sparql_delay"]}
            self.api = API(state, "", "", list(SITE_LANGUAGES), self.stdout.write, delays)  # SPARQL only.
            stack.callback(self.api.session.close)
            try:
                self.run()
                self.status = "done"
            except KeyboardInterrupt:
                self.status = "interrupted"
                raise interrupted_error(
                    stopped,
                    "Остановлено. Повтори ту же команду: ответы Wikidata сохранены в кэше, "
                    "записанные вселенные не пропадут, повторная запись их не задвоит.",
                ) from None
            finally:
                self.report(state)

    def stage(self, name: str) -> None:
        self.stdout.write(f"[{(time.monotonic() - self.started) / 60:.1f} мин] {name}")

    def progress(self, label: str, done: int, total: int, started: float, every: int) -> None:
        if done % every and done != total:
            return
        elapsed = time.monotonic() - started
        rest = elapsed / done * (total - done) if done else 0
        self.stdout.write(f"  {label}: {done}/{total}, прошло {elapsed / 60:.1f} мин, осталось ≈ {rest / 60:.1f} мин")

    # ------------------------------------------------------------ run

    def run(self) -> None:
        titles = list(Movie.objects.exclude(wikidata_id__isnull=True).exclude(wikidata_id="")
                      .values_list("pk", "wikidata_id", "name", "tmdb_popularity"))
        self.by_qid = {qid: pk for pk, qid, _name, _popularity in titles}
        self.stats["titles"] = len(self.by_qid)

        self.stage(f"1/4 Wikidata: {', '.join(PROPERTIES)} для {len(self.by_qid)} тайтлов")
        relations = self.relations(sorted(self.by_qid))
        self.stats["links_chain"] = len(relations.chain)
        self.stats["links_adaptation"] = len(relations.adaptation)

        candidates = sorted(qid for qid, members in relations.franchises.items() if 2 <= len(members) <= UNIVERSE_LIMIT)
        self.stage(f"2/4 Wikidata: P31 и названия {len(candidates)} франшиз")
        franchise_info = self.franchise_info(candidates)

        self.stage("3/4 Группы")
        countries: dict[int, set[int]] = defaultdict(set)
        for movie_id, country_id in Movie.countries.through.objects.values_list("movie_id", "country_id"):
            countries[movie_id].add(country_id)
        universes, stats = build_universes(relations, countries, franchise_info)
        self.stats.update(stats)
        self.name_linked_titles(universes, titles)
        self.stats["universes"] = len(universes)
        self.stats["titles_in_universes"] = len({pk for data in universes for pk in data.movie_ids})

        stored = stored_universes()
        matched = match_stored(universes, stored)
        matched_pks = {universe.pk for universe in matched.values()}
        stale = [universe.pk for universe in stored if not universe.protected and universe.pk not in matched_pks]
        own = sum(1 for universe in stored if not universe.protected)
        guard = not self.options["allow_mass_delete"] and own >= 50 and len(stale) > own * DELETE_SHARE_GUARD

        self.stage("4/4 Запись" + (" (dry-run: пропущена)" if self.dry_run else ""))
        if self.dry_run:
            for index, data in enumerate(universes):
                universe = matched.get(index)
                if universe is None:
                    self.stats["would_create"] += 1
                elif universe.protected:
                    self.stats["universes_protected"] += 1
                elif universe.movie_ids != data.movie_ids or (data.wikidata_id and not universe.wikidata_id):
                    self.stats["would_update"] += 1
            self.stats["would_delete"] = 0 if guard else len(stale)
            self.warn_guard(guard, stale, own)
            return
        with database_lock():
            started = time.monotonic()
            for index, data in enumerate(universes):
                universe = matched.get(index)
                if universe is not None and universe.protected:
                    self.stats["universes_protected"] += 1
                    continue
                try:
                    self.stats[f"universes_{save_universe(data, universe.pk if universe else None)}"] += 1
                except DatabaseError as error:
                    self.stats["universe_write_errors"] += 1
                    self.stdout.write(f"  Вселенная №{index} ({data.wikidata_id or sorted(data.movie_ids)[:3]}) "
                                      f"не записана ({type(error).__name__}); повтори команду.")
                self.progress("вселенные записаны", index + 1, len(universes), started, every=500)
            if guard:
                self.warn_guard(guard, stale, own)
            elif self.stats["universe_write_errors"]:
                self.stdout.write("  Устаревшие вселенные не удалены: были ошибки записи; повтори команду.")
            else:
                self.stats["universes_deleted"] = delete_stale(stale)

    def warn_guard(self, guard: bool, stale: list[int], own: int) -> None:
        if guard:
            self.stats["deletes_held_back"] = len(stale)
            self.stdout.write(f"  Не удаляю {len(stale)} из {own} вселенных команды: больше {DELETE_SHARE_GUARD:.0%}. "
                              "Проверь ответы Wikidata; если всё верно – повтори с --allow-mass-delete.")

    # ------------------------------------------------------------ Wikidata

    def sparql(self, query: str) -> list[dict]:
        payload = self.api.get(SPARQL, {"query": query, "format": "json"})
        if not isinstance(payload, dict) or "results" not in payload:
            raise CommandError("SPARQL не вернул results; повтори позже, прогресс сохранён.")
        return [{key: value.get("value", "") for key, value in row.items()} for row in payload["results"]["bindings"]]

    def relations(self, qids: list[str]) -> Relations:
        relations = Relations()
        unions = " UNION ".join(f'{{ ?item wdt:{prop} ?target . BIND("{prop}" AS ?prop) }}' for prop in PROPERTIES)
        batches = list(chunks([qid for qid in qids if QID.fullmatch(qid)], self.options["sparql_batch"]))
        started = time.monotonic()
        for number, batch in enumerate(batches, start=1):
            values = " ".join(f"wd:{qid}" for qid in batch)
            rows = self.sparql(f"""#rafs:universe
SELECT ?item ?prop ?target WHERE {{
  VALUES ?item {{ {values} }}
  {unions}
}}""")
            for row in rows:
                pk = self.by_qid.get(qid_of(row.get("item", "")))
                target = qid_of(row.get("target", ""))
                prop = row.get("prop")
                if pk is None or not QID.fullmatch(target):
                    continue
                if prop == "P8345":
                    relations.franchises[target].add(pk)
                elif prop in PAIR_PROPERTIES and target in self.by_qid and self.by_qid[target] != pk:
                    getattr(relations, PAIR_PROPERTIES[prop]).add(frozenset((pk, self.by_qid[target])))
            self.progress("SPARQL пачки тайтлов", number, len(batches), started, every=20)
        return relations

    def franchise_info(self, franchises: list[str]) -> dict[str, dict]:
        info: dict[str, dict] = {}
        for batch in chunks(franchises, 200):
            values = " ".join(f"wd:{qid}" for qid in batch)
            rows = self.sparql(f"""#rafs:franchises
SELECT ?franchise (GROUP_CONCAT(DISTINCT STR(?type); separator=" ") AS ?types) {LABELS} WHERE {{
  VALUES ?franchise {{ {values} }}
  OPTIONAL {{ ?franchise wdt:P31 ?type }}
  {label_patterns("franchise")}
}} GROUP BY ?franchise {LABELS}""")
            for row in rows:
                info[qid_of(row["franchise"])] = {
                    "types": {qid_of(uri) for uri in row.get("types", "").split()},
                    "names": {language: row[language] for language in SITE_LANGUAGES if row.get(language)},
                }
        return info

    def name_linked_titles(self, universes: list[UniverseData], titles: list[tuple]) -> None:
        """Linked titles have no Wikidata item of their own: the admin shows the most popular title's name."""
        popularity = {pk: (popularity or 0, -pk) for pk, _qid, _name, popularity in titles}
        names = {pk: name for pk, _qid, name, _popularity in titles}
        anchors = {id(data): max(data.movie_ids, key=lambda pk: popularity.get(pk, (0, -pk)))
                   for data in universes if not data.names}
        translated: dict[int, dict[str, str]] = defaultdict(dict)
        rows = Movie._parler_meta.root_model.objects.filter(master_id__in=set(anchors.values()), language_code__in=SITE_LANGUAGES)
        for master_id, language, name in rows.values_list("master_id", "language_code", "wikidata_name"):
            if name:
                translated[master_id][language] = name
        for data in universes:
            if id(data) in anchors:
                pk = anchors[id(data)]
                data.names = {"en": names.get(pk) or str(pk), **translated[pk]}

    # ------------------------------------------------------------ report

    def report(self, state: CollectionState) -> None:
        keys = [
            ("titles", "тайтлов с QID"),
            ("links_chain", "связей P155/P156 между нашими тайтлами"),
            ("links_adaptation", "связей P144/P4969 между нашими тайтлами"),
            ("edges_dropped_countries", "  из них отброшено фильтром стран (нет общей страны)"),
            ("components_trimmed", f"компонент > {UNIVERSE_LIMIT} урезано до соседей P155/P156"),
            ("franchises_over_limit", f"франшиз отброшено по лимиту {UNIVERSE_LIMIT}"),
            ("franchises_rejected_p31", "франшиз отброшено проверкой P31"),
            ("groups_inside_others", "групп целиком внутри других (не записываются)"),
            ("universes", "вселенных найдено"),
            ("titles_in_universes", "тайтлов во вселенных"),
            ("universes_created", "вселенных создано"),
            ("universes_updated", "вселенных обновлено"),
            ("universes_unchanged", "вселенных без изменений"),
            ("universes_deleted", "устаревших вселенных удалено"),
            ("universes_protected", "вселенных не тронуто (ручные или скрытые)"),
            ("would_create", "вселенных было бы создано"),
            ("would_update", "вселенных было бы обновлено"),
            ("would_delete", "вселенных было бы удалено"),
            ("deletes_held_back", "удалений отложено (защита от массового удаления)"),
            ("universe_write_errors", "вселенных не записано из-за ошибок"),
        ]
        always = {"edges_dropped_countries", "components_trimmed", "franchises_over_limit", "franchises_rejected_p31", "universes"}
        self.stdout.write(("DRY RUN — база не менялась. " if self.dry_run else "") + "Итог:")
        for key, label in keys:
            if key in self.stats or key in always:
                self.stdout.write(f"  {label}: {self.stats[key]}")
        minutes = round((time.monotonic() - self.started) / 60, 1)
        self.stdout.write(f"  ответов из кэша / запросов в сеть: {state.hits} / {state.misses}; "
                          f"время: {minutes} мин")
        # The last line, for a scheduler's log: the same numbers as above, machine-readable.
        self.stdout.write(json.dumps({
            "status": self.status, "dry_run": self.dry_run, **self.stats,
            "cache_hits": state.hits, "network_requests": state.misses, "minutes": minutes,
        }))
