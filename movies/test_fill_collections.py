"""fill_collections: TMDB identity, TMDB collections and Wikidata series, without network.

The importers' API client runs unchanged (cache, retries, pauses); only requests.Session is
replaced by FakeSession, and sleeping is skipped.
"""
import json
import re
import sqlite3
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db.models.signals import m2m_changed, post_save, pre_save
from django.test import TestCase

from movies.management.commands.backfill_tmdb_popularity import http_key
from movies.management.commands.import_popular_movies import SPARQL, TMDB
from movies.models import Collection, CollectionPart, Movie

API_MODULE = "movies.management.commands.import_popular_movies"


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload, self.status_code, self.headers = payload, status, {}

    def json(self):
        return json.loads(json.dumps(self.payload))


class FakeSession:
    """Answers TMDB and SPARQL from fixtures; every call is recorded in .calls."""

    def __init__(self, world):
        self.world = world
        self.headers = {}
        self.calls = []
        self.fail_after = None  # raise KeyboardInterrupt on this call number (Ctrl+C)

    def close(self):
        pass

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise KeyboardInterrupt
        params = params or {}
        if url == SPARQL:
            return FakeResponse({"results": {"bindings": self.sparql(params["query"])}})
        path = url[len(TMDB):]
        match = re.fullmatch(r"/collection/(\d+)", path)
        if match:
            language = params.get("language", "en-US")[:2]
            payload = self.world.collections.get(int(match[1]))
            if payload is None:
                return FakeResponse({}, 404)
            if language != "en":
                payload = self.world.localized.get((int(match[1]), language), {"id": payload["id"], "parts": []})
            return FakeResponse(payload)
        match = re.fullmatch(r"/movie/(\d+)", path)
        if match:
            item = self.world.movies.get(int(match[1]))
            return FakeResponse(item) if item else FakeResponse({}, 404)
        match = re.fullmatch(r"/find/(.+)", path)
        if match:
            return FakeResponse(self.world.finds.get(unquote(match[1]), {"movie_results": [], "tv_results": []}))
        raise AssertionError(f"Unexpected URL {url}")

    def sparql(self, query):
        values = re.findall(r"wd:(Q\d+)", query)
        rows = []
        uri = lambda qid: {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}  # noqa: E731
        literal = lambda value: {"type": "literal", "value": str(value)}  # noqa: E731
        if "#rafs:titles" in query:
            for qid in values:
                facts = self.world.titles.get(qid)
                if facts is None:
                    continue
                base = {"item": uri(qid)}
                if facts.get("movie"):
                    base["tmdbMovie"] = literal(facts["movie"])
                if facts.get("tv"):
                    base["tmdbTv"] = literal(facts["tv"])
                for series, ordinal in facts.get("series", []) or [(None, None)]:
                    row = dict(base)
                    if series:
                        row["series"] = uri(series)
                        if ordinal:
                            row["ordinal"] = literal(ordinal)
                    rows.append(row)
        elif "#rafs:series" in query:
            for qid in values:
                info = self.world.series.get(qid)
                if info:
                    row = {"series": uri(qid), "types": literal(" ".join(f"http://www.wikidata.org/entity/{t}" for t in info["types"]))}
                    row.update({language: literal(name) for language, name in info.get("names", {}).items()})
                    rows.append(row)
        elif "#rafs:members" in query:
            for series in values:
                for member in self.world.members.get(series, []):
                    row = {"series": uri(series), "item": uri(member["qid"]),
                           "types": literal(" ".join(f"http://www.wikidata.org/entity/{t}" for t in member.get("types", [])))}
                    if member.get("ordinal"):
                        row["number"] = literal(member["ordinal"])
                    if member.get("date"):
                        row["released"] = literal(member["date"] + "T00:00:00Z")
                    if member.get("tmdb"):
                        row["tmdbMovie"] = literal(member["tmdb"])
                    row.update({f"l_{language}": literal(name) for language, name in member.get("titles", {}).items()})
                    rows.append(row)
        else:
            raise AssertionError("Unknown SPARQL query")
        return rows


class World:
    """Remote data for the tests: a Saw-like TMDB collection, a merged and a separate Wikidata series."""

    def __init__(self):
        self.titles = {}
        self.series = {}
        self.members = {}
        self.collections = {}
        self.localized = {}
        self.movies = {}
        self.finds = {}


def saw_collection():
    return {
        "id": 656, "name": "Saw Collection",
        "translations": {"translations": [
            {"iso_639_1": "ru", "iso_3166_1": "RU", "data": {"title": "Пила (Коллекция)"}},
            {"iso_639_1": "es", "iso_3166_1": "MX", "data": {"title": "Saw (México)"}},
            {"iso_639_1": "es", "iso_3166_1": "ES", "data": {"title": "Saw - Colección"}},
            {"iso_639_1": "de", "iso_3166_1": "DE", "data": {"title": ""}},
        ]},
        "parts": [
            {"id": 176, "title": "Saw", "release_date": "2004-10-01", "poster_path": "/saw.jpg", "media_type": "movie"},
            {"id": 215, "title": "Saw II", "release_date": "2005-10-28", "poster_path": "/saw2.jpg", "media_type": "movie"},
            {"id": 214, "title": "Saw III", "release_date": "2006-10-26", "poster_path": "/saw3.jpg", "media_type": "movie"},
            {"id": 1509671, "title": "Untitled Saw Film", "release_date": "", "media_type": "movie"},
        ],
    }


class FillCollectionsTestCase(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()  # parler keeps translations in the cache (see test_title_import.FreshCacheTestCase)
        self.addCleanup(cache.clear)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.world = World()
        self.session = FakeSession(self.world)
        for target in (patch(f"{API_MODULE}.requests.Session", side_effect=lambda: self.session),
                       patch(f"{API_MODULE}.time.sleep"),
                       patch.dict("os.environ", {"TMDB_READ_TOKEN": "test-token"})):
            target.start()
            self.addCleanup(target.stop)

    def importer_state(self, rows, details):
        """An importer's state.sqlite3: manifest rows (tmdb_id, movie_pk, media) and cached /movie details."""
        path = self.directory / f"importer{len(list(self.directory.glob('importer*')))}.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE manifest (position INTEGER PRIMARY KEY, tmdb_id INTEGER, media_type TEXT, "
                       "status TEXT, movie_pk INTEGER, reason TEXT DEFAULT '')")
            db.execute("CREATE TABLE cache (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.executemany("INSERT INTO manifest (tmdb_id, media_type, status, movie_pk) VALUES (?,?,'created',?)",
                           [(tmdb_id, media, pk) for tmdb_id, pk, media in rows])
            for (media, tmdb_id), item in details.items():
                key = http_key(f"{TMDB}/{media}/{tmdb_id}", {"language": "en-US", "append_to_response": "external_ids,translations"})
                db.execute("INSERT INTO cache VALUES (?,?)", (key, json.dumps(item)))
        return path

    def fill(self, *args, import_states=()):
        out = StringIO()
        state_args = [arg for path in import_states for arg in ("--import-state", str(path))] or ["--import-state", str(self.empty_state())]
        call_command("fill_collections", "--state-dir", str(self.directory / "state"), *state_args, *args, stdout=out)
        return out.getvalue()

    def empty_state(self):
        return self.importer_state([], {})

    def movie(self, name, qid, imdb=None, year=None, **fields):
        return Movie.objects.create(name=name, wikidata_id=qid, imdb_id=imdb, year=year, **fields)


class TmdbIdentityTests(FillCollectionsTestCase):
    def test_links_from_manifest_wikidata_and_find_and_leaves_conflicts_empty(self):
        agree = self.movie("Saw II", "Q2", "tt2", 2005)
        manifest_only = self.movie("Saw III", "Q3", "tt3", 2006)
        wikidata_only = self.movie("Sherlock", "Q4", "tt4", 2010)
        by_find = self.movie("Lost", None, "tt5", 1999)
        conflict = self.movie("The Kingdom", "Q6", "tt6", 1994)
        twin_a = self.movie("Twin A", "Q7", None, 2000)
        twin_b = self.movie("Twin B", "Q8", None, 2000)
        state = self.importer_state(
            [(215, agree.pk, "movie"), (214, manifest_only.pk, "movie"), (4267, conflict.pk, "tv")],
            {("movie", 215): {"id": 215, "external_ids": {"wikidata_id": "Q2", "imdb_id": "tt2"}},
             ("movie", 214): {"id": 214, "external_ids": {"wikidata_id": "Q3", "imdb_id": "tt3"}},
             ("tv", 4267): {"id": 4267, "external_ids": {"wikidata_id": "Q6", "imdb_id": "tt6"}}},
        )
        self.world.titles = {
            "Q2": {"movie": 215}, "Q4": {"tv": 19885}, "Q6": {"movie": 22137},
            "Q7": {"movie": 900}, "Q8": {"movie": 900},
        }
        self.world.finds = {"tt5": {"movie_results": [{"id": 500}], "tv_results": []}}

        out = self.fill(import_states=[state])

        def link(movie):
            movie.refresh_from_db()
            return movie.tmdb_type, movie.tmdb_id
        self.assertEqual(link(agree), ("movie", 215))
        self.assertEqual(link(manifest_only), ("movie", 214))
        self.assertEqual(link(wikidata_only), ("tv", 19885))
        self.assertEqual(link(by_find), ("movie", 500))
        # Sources disagree: no guess, the title is listed.
        for movie in (conflict, twin_a, twin_b):
            self.assertEqual(link(movie), ("", None))
        self.assertIn("конфликтов tmdb_id: 3", out)
        self.assertIn(f"pk={conflict.pk} 'The Kingdom'", out)
        rows = (self.directory / "state" / "conflicts.csv").read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(len(rows), 4)
        self.assertIn("movie:22137, tv:4267", rows[1])

    def test_old_qid_in_tmdb_is_accepted_when_wikidata_names_the_same_record(self):
        """TMDB still lists a merged QID (a redirect): manifest, IMDb and our P4947 agree, so it is no guess."""
        movie = self.movie("Moana", "Q118996994", "tt27419466", 2026)
        disputed = self.movie("Other", "Q50", "tt50", 2000)
        state = self.importer_state(
            [(1108427, movie.pk, "movie"), (300, disputed.pk, "movie")],
            {("movie", 1108427): {"id": 1108427, "external_ids": {"wikidata_id": "Q124471147", "imdb_id": "tt27419466"}},
             ("movie", 300): {"id": 300, "external_ids": {"wikidata_id": "Q51", "imdb_id": "tt50"}}},
        )
        self.world.titles = {"Q118996994": {"movie": 1108427}, "Q50": {"movie": 301}}
        out = self.fill(import_states=[state])
        movie.refresh_from_db()
        disputed.refresh_from_db()
        self.assertEqual((movie.tmdb_type, movie.tmdb_id), ("movie", 1108427))
        self.assertIsNone(disputed.tmdb_id)  # Wikidata names another record: still a conflict.
        self.assertIn("в TMDB старый QID (редирект): 1", out)
        self.assertIn("конфликтов tmdb_id: 1", out)

    def test_existing_tmdb_id_is_kept_and_a_different_claim_is_reported(self):
        movie = self.movie("Saw II", "Q2", year=2005, tmdb_id=215, tmdb_type="movie")
        self.world.titles = {"Q2": {"movie": 999}}
        out = self.fill()
        movie.refresh_from_db()
        self.assertEqual(movie.tmdb_id, 215)
        self.assertIn("в базе уже другой tmdb_id", out)

    def test_writing_tmdb_id_fires_no_movie_signal(self):
        """bulk_update, not save(): the cache reset of movies.cache_signals and parler stay silent."""
        movies = [self.movie(f"Saw {n}", f"Q{n}", year=2000 + n) for n in range(2, 6)]
        self.world.titles = {f"Q{n}": {"movie": 200 + n} for n in range(2, 6)}
        received = []

        def receiver(sender, **kwargs):
            received.append(sender)
        for signal in (pre_save, post_save, m2m_changed):
            signal.connect(receiver, sender=Movie, dispatch_uid=f"fill-test-{signal}")
            self.addCleanup(signal.disconnect, sender=Movie, dispatch_uid=f"fill-test-{signal}")
        with patch("movies.cache_signals.invalidate_movie") as invalidate, \
                patch("movies.services.search_index.refresh_movie_documents") as refresh:
            self.fill("--write-batch", "2")
        self.assertEqual(sorted(Movie.objects.values_list("tmdb_id", flat=True)), [202, 203, 204, 205])
        self.assertEqual(received, [])
        invalidate.assert_not_called()
        refresh.assert_not_called()
        self.assertEqual(len(movies), 4)


class TmdbCollectionTests(FillCollectionsTestCase):
    def setUp(self):
        super().setUp()
        self.saw2 = self.movie("Saw II", "Q2", "tt2", 2005)
        self.saw3 = self.movie("Saw III", "Q3", "tt3", 2006)
        self.state = self.importer_state(
            [(215, self.saw2.pk, "movie"), (214, self.saw3.pk, "movie")],
            {("movie", 215): {"id": 215, "external_ids": {"wikidata_id": "Q2"}, "belongs_to_collection": {"id": 656, "name": "Saw"}},
             ("movie", 214): {"id": 214, "external_ids": {"wikidata_id": "Q3"}, "belongs_to_collection": {"id": 656, "name": "Saw"}}},
        )
        self.world.collections = {656: saw_collection()}
        self.world.localized = {
            (656, "ru"): {"id": 656, "parts": [{"id": 176, "title": "Пила: Игра на выживание"}]},
            (656, "uk"): {"id": 656, "parts": [{"id": 176, "title": ""}]},
        }

    def test_builds_the_collection_with_a_missing_part_in_six_languages(self):
        out = self.fill(import_states=[self.state])
        collection = Collection.objects.get()
        self.assertEqual((collection.source, collection.tmdb_collection_id), ("tmdb", 656))
        self.assertIsNotNone(collection.fetched_at)
        names = dict(collection.translations.values_list("language_code", "name"))
        # Spain wins over Mexico for es; an empty German name is not stored (parler falls back).
        self.assertEqual(names, {"en": "Saw Collection", "ru": "Пила (Коллекция)", "es": "Saw - Colección"})
        parts = list(collection.parts.order_by("position"))
        self.assertEqual([(p.position, p.movie_id, p.tmdb_id) for p in parts],
                         [(1, None, 176), (2, self.saw2.pk, 215), (3, self.saw3.pk, 214)])
        missing = parts[0]
        self.assertEqual(missing.titles, {"en": "Saw", "ru": "Пила: Игра на выживание"})
        self.assertEqual(missing.title_in("uk"), "Saw")  # Empty answer → English.
        self.assertEqual(missing.poster_path, "/saw.jpg")
        self.assertEqual(parts[1].titles, {})  # Our titles keep their own names.
        self.assertIn("отсутствующих частей: 1", out)
        self.assertIn("частей без даты отброшено: 1", out)
        self.assertIn("серий создано: 1", out)
        # belongs_to_collection came from the importer cache: no /movie request.
        self.assertFalse([url for url, _ in self.session.calls if "/movie/" in url])
        # Other languages only because a part is missing: en + 5.
        self.assertEqual(len([url for url, _ in self.session.calls if "/collection/" in url]), 6)

    def test_dry_run_writes_nothing(self):
        out = self.fill("--dry-run", import_states=[self.state])
        self.assertFalse(Collection.objects.exists())
        self.assertFalse(Movie.objects.filter(tmdb_id__isnull=False).exists())
        self.assertIn("DRY RUN", out)
        self.assertIn("серий было бы создано: 1", out)

    def test_rerun_uses_the_cache_and_changes_nothing(self):
        self.fill(import_states=[self.state])
        calls = len(self.session.calls)
        out = self.fill(import_states=[self.state])
        self.assertEqual(len(self.session.calls), calls)
        self.assertIn("серий без изменений: 1", out)
        self.assertEqual(CollectionPart.objects.count(), 3)

    def test_refresh_requests_collections_again_and_adds_new_parts(self):
        self.fill(import_states=[self.state])
        self.world.collections[656]["parts"].append(
            {"id": 951491, "title": "Saw X", "release_date": "2023-09-27", "media_type": "movie"})
        self.fill("--refresh", import_states=[self.state])
        self.assertTrue(CollectionPart.objects.filter(tmdb_id=951491, movie__isnull=True).exists())

    def test_interrupted_run_resumes_without_repeating_requests(self):
        self.session.fail_after = 3
        with self.assertRaisesMessage(CommandError, "Повтори ту же команду"):
            self.fill(import_states=[self.state])
        done = self.session.calls[:3]
        self.session.fail_after = None
        self.session.calls.clear()
        self.fill(import_states=[self.state])
        for call in done:
            self.assertNotIn(call, self.session.calls)
        self.assertEqual(CollectionPart.objects.count(), 3)

    def test_order_locked_by_staff_survives_a_run(self):
        self.fill(import_states=[self.state])
        collection = Collection.objects.get()
        collection.order_locked = True
        collection.save()
        CollectionPart.objects.filter(movie=self.saw3).update(position=1)
        CollectionPart.objects.filter(movie__isnull=True).update(position=3)
        self.world.collections[656]["parts"].append(
            {"id": 951491, "title": "Saw X", "release_date": "2023-09-27", "media_type": "movie"})
        self.fill("--refresh", import_states=[self.state])
        order = list(collection.parts.order_by("position").values_list("tmdb_id", flat=True))
        self.assertEqual(order, [214, 215, 176, 951491])  # Staff order kept, the new part appended.


class WikidataSeriesTests(FillCollectionsTestCase):
    def setUp(self):
        super().setUp()
        # Toy Story: TMDB collection; Wikidata series Q2316015 mostly repeats it → merged.
        self.ts1 = self.movie("Toy Story", "Q171048", year=1995)
        self.ts2 = self.movie("Toy Story 2", "Q187266", year=1999)
        # Toy Story Toons: Wikidata only → a separate series.
        self.toon1 = self.movie("Hawaiian Vacation", "Q2457085", year=2011)
        self.toon3 = self.movie("Partysaurus Rex", "Q2252704", year=2012)
        self.world.titles = {
            "Q171048": {"movie": 862, "series": [("Q2316015", "1"), ("Q2732470", "1")]},
            "Q187266": {"movie": 863, "series": [("Q2316015", "2"), ("Q2732470", "3")]},
            "Q2457085": {"movie": 77887, "series": [("Q15271001", "1")]},
            "Q2252704": {"movie": 130925, "series": [("Q15271001", "3")]},
        }
        self.world.movies = {
            862: {"id": 862, "belongs_to_collection": {"id": 10194, "name": "Toy Story Collection"}},
            863: {"id": 863, "belongs_to_collection": {"id": 10194, "name": "Toy Story Collection"}},
            77887: {"id": 77887, "belongs_to_collection": None},
            130925: {"id": 130925, "belongs_to_collection": None},
        }
        self.world.collections = {10194: {"id": 10194, "name": "Toy Story Collection", "parts": [
            {"id": 863, "title": "Toy Story 2", "release_date": "1999-10-30"},
            {"id": 862, "title": "Toy Story", "release_date": "1995-11-22"},
        ]}}
        self.world.series = {
            "Q2316015": {"types": ["Q56884562", "Q196600"], "names": {"en": "Toy Story"}},
            "Q2732470": {"types": ["Q13406463"], "names": {"en": "list of Pixar films"}},
            "Q15271001": {"types": ["Q56884562"], "names": {"en": "Toy Story Toons", "ru": "Мультфильмы Истории игрушек"}},
        }
        self.world.members = {"Q15271001": [
            {"qid": "Q2457085", "ordinal": "1", "types": ["Q17517379"], "date": "2011-06-24"},
            {"qid": "Q900", "ordinal": "2", "types": ["Q17517379"], "date": "2011-11-23", "tmdb": "83564",
             "titles": {"en": "Small Fry", "ru": "Мелюзга"}},
            {"qid": "Q2252704", "ordinal": "3", "types": ["Q17517379"], "date": "2012-06-14"},
            {"qid": "Q901", "types": ["Q7889"], "date": "2012-01-01", "titles": {"en": "Toy Story Toons: the game"}},
            {"qid": "Q902", "types": ["Q17517379", "Q18011172"], "date": "2027-01-01", "titles": {"en": "Project"}},
            {"qid": "Q903", "types": ["Q17517379"], "titles": {"en": "Someday"}},
        ]}

    def test_merges_repeating_series_and_keeps_a_separate_one_with_type_checks(self):
        out = self.fill()
        toy_story = Collection.objects.get(tmdb_collection_id=10194)
        self.assertEqual(toy_story.wikidata_id, "Q2316015")
        self.assertEqual(list(toy_story.parts.order_by("position").values_list("movie_id", "ordinal")),
                         [(self.ts1.pk, "1"), (self.ts2.pk, "2")])
        toons = Collection.objects.get(wikidata_id="Q15271001")
        self.assertEqual((toons.source, toons.is_visible), ("wikidata", True))
        parts = list(toons.parts.order_by("position"))
        self.assertEqual([(p.movie_id, p.wikidata_id) for p in parts],
                         [(self.toon1.pk, "Q2457085"), (None, "Q900"), (self.toon3.pk, "Q2252704")])
        self.assertEqual((parts[1].tmdb_id, parts[1].titles["ru"]), (83564, "Мелюзга"))
        self.assertFalse(Collection.objects.filter(wikidata_id="Q2732470").exists())  # A list article.
        self.assertIn("частей отброшено проверкой P31: 1", out)  # The game.
        self.assertIn("film project отброшено: 1", out)
        self.assertIn("серий Wikidata отброшено проверкой P31: 1", out)
        self.assertIn("серий Wikidata слито с коллекциями TMDB: 1", out)
        self.assertIn("наших тайтлов в сериях: 4", out)

    def test_large_wikidata_series_starts_hidden(self):
        with patch("movies.management.commands.fill_collections.CATALOGUE_THRESHOLD", 1):
            out = self.fill()
        self.assertFalse(Collection.objects.get(wikidata_id="Q15271001").is_visible)
        self.assertIn("серий скрыто как каталоги (> 1 наших тайтлов): 1", out)


class OptionTests(FillCollectionsTestCase):
    def test_pauses_below_the_importers_minimum_are_refused(self):
        with self.assertRaisesMessage(CommandError, "Минимальные паузы"):
            self.fill("--tmdb-delay", "0.1")

    def test_state_directory_does_not_depend_on_the_working_directory(self):
        from django.conf import settings
        from movies.management.commands.fill_collections import Command
        parser = Command().create_parser("manage.py", "fill_collections")
        default = parser.parse_args([]).state_dir
        self.assertEqual(Path(default), Path(settings.BASE_DIR) / ".rafs_import" / "collections")
