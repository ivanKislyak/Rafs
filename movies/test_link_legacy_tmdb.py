import copy
import csv
import io
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase

from movies.management.commands import link_legacy_tmdb
from movies.management.commands.backfill_tmdb_popularity import http_key
from movies.management.commands.import_popular_movies import DUPLICATE_GUARD, TMDB, find_existing
from movies.models import Movie


class FixtureAPI:
    """Remote answers are fixtures: /find, /search and details by URL, search also by query."""

    answers: dict = {}
    entities_by_qid: dict = {}

    def __init__(self, state, token, api_key, languages, output, delays):
        self.session = Mock()

    def get(self, url: str, params: dict | None = None):
        key = (url, (params or {}).get("query")) if "/search/" in url else url
        return copy.deepcopy(self.answers.get(key))

    def entities(self, qids: list[str], claims: bool = False) -> dict:
        return {qid: copy.deepcopy(self.entities_by_qid.get(qid, {})) for qid in qids}


def film(tmdb_id: int, title: str, date: str) -> dict:
    return {"id": tmdb_id, "title": title, "release_date": date}


def series(tmdb_id: int, name: str, date: str) -> dict:
    return {"id": tmdb_id, "name": name, "first_air_date": date}


def tmdb_claim(prop: str, value: str) -> dict:
    return {"claims": {prop: [{"rank": "normal", "mainsnak": {"snaktype": "value", "datavalue": {"value": value}}}]}}


class LinkLegacyTmdbTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.addCleanup(cache.clear)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manifest = self.root / "importer" / "state.sqlite3"
        self.manifest.parent.mkdir()
        with sqlite3.connect(self.manifest) as db:
            db.execute("CREATE TABLE manifest(position INTEGER PRIMARY KEY, media_type TEXT, tmdb_id INTEGER, "
                       "status TEXT, movie_pk INTEGER, reason TEXT)")
            db.execute("CREATE TABLE cache(key TEXT PRIMARY KEY, value TEXT)")
        FixtureAPI.answers, FixtureAPI.entities_by_qid = {}, {}
        self.saw = Movie.objects.create(name="Saw", year=2004)

    def cache_details(self, db: sqlite3.Connection, media: str, item: dict) -> None:
        key = http_key(f"{TMDB}/{media}/{item['id']}", {"language": "en-US", "append_to_response": "external_ids,translations"})
        db.execute("INSERT INTO cache VALUES (?,?)", (key, json.dumps({"translations": {"translations": []}, **item})))

    def skipped(self, media: str, item: dict) -> None:
        """An importer skipped this TMDB record because of an old title with the same name and year."""
        with sqlite3.connect(self.manifest) as db:
            db.execute("INSERT INTO manifest(media_type,tmdb_id,status,reason) VALUES (?,?,'skipped',?)",
                       (media, item["id"], DUPLICATE_GUARD))
            self.cache_details(db, media, item)

    def saved(self, movie: Movie, media: str, item: dict, qid: str | None = None) -> None:
        """An importer saved this TMDB record into the title; its cached details name the title's QID unless told otherwise."""
        external_ids = {"wikidata_id": qid or movie.wikidata_id, "imdb_id": movie.imdb_id}
        with sqlite3.connect(self.manifest) as db:
            db.execute("INSERT INTO manifest(media_type,tmdb_id,status,movie_pk,reason) VALUES (?,?,'created',?,'')",
                       (media, item["id"], movie.pk))
            self.cache_details(db, media, {**item, "external_ids": external_ids})

    def found_by_search(self, query: str, films: list[dict] = (), shows: list[dict] = ()) -> None:
        FixtureAPI.answers[(f"{TMDB}/search/movie", query)] = {"results": list(films)}
        FixtureAPI.answers[(f"{TMDB}/search/tv", query)] = {"results": list(shows)}

    def run_command(self, *, apply: bool = False) -> list[dict]:
        output = io.StringIO()
        with patch.object(link_legacy_tmdb, "API", FixtureAPI), \
                patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture-token", "TMDB_API_KEY": ""}):
            call_command("link_legacy_tmdb", apply=apply, state_dir=str(self.root / "legacy"),
                         import_state=[str(self.manifest)], stdout=output)
        self.output = output.getvalue()
        with (self.root / "legacy" / "legacy_tmdb.csv").open(encoding="utf-8-sig") as stream:
            return {int(row["movie_pk"]): row for row in csv.DictReader(stream)}

    def tmdb(self, movie: Movie) -> tuple[str, int | None]:
        movie.refresh_from_db()
        return movie.tmdb_type, movie.tmdb_id

    def test_report_only_suggests_and_writes_nothing(self):
        self.skipped("movie", film(176, "Saw", "2004-10-01"))
        self.found_by_search("Saw", films=[film(176, "Saw", "2004-10-01"), film(5, "Saw", "2003-01-01")])

        rows = self.run_command()

        self.assertEqual((rows[self.saw.pk]["verdict"], rows[self.saw.pk]["tmdb"]), ("would_apply", "movie:176"))
        self.assertIn("movie 176 «Saw» 2004", rows[self.saw.pk]["search"])
        self.assertEqual(self.tmdb(self.saw), ("", None))
        self.assertFalse((self.root / "legacy" / "state.sqlite3").exists())  # fill_collections would read it as a manifest.

    def test_apply_writes_and_the_importer_then_finds_the_old_title(self):
        self.skipped("movie", film(176, "Saw", "2004-10-01"))
        self.found_by_search("Saw", films=[film(176, "Saw", "2004-10-01")])

        rows = self.run_command(apply=True)

        self.assertEqual(rows[self.saw.pk]["verdict"], "applied")
        self.assertEqual(self.tmdb(self.saw), ("movie", 176))
        # The skipped record now matches the old title by ID instead of being blocked by it.
        self.assertEqual(find_existing("Q1", "Q1", "", {"Saw"}, 2004, ("movie", 176)), self.saw)
        # Another work with the same name and year is no longer blocked by it either.
        self.assertIsNone(find_existing("Q2", "Q2", "", {"Saw"}, 2004, ("tv", 77)))

    def test_two_skipped_records_for_one_old_title_stay_manual(self):
        death_note = Movie.objects.create(name="Death Note", year=2006)
        self.skipped("movie", film(16007, "Death Note", "2006-06-17"))
        self.skipped("tv", series(13916, "Death Note", "2006-10-04"))
        self.found_by_search("Death Note", films=[film(16007, "Death Note", "2006-06-17")],
                             shows=[series(13916, "Death Note", "2006-10-04")])

        rows = self.run_command(apply=True)

        self.assertEqual((rows[death_note.pk]["verdict"], rows[death_note.pk]["reason"]), ("manual", "несколько кандидатов"))
        self.assertIn("movie 16007 «Death Note» 2006; tv 13916 «Death Note» 2006", rows[death_note.pk]["manifests"])
        self.assertEqual(self.tmdb(death_note), ("", None))

    def test_search_and_manifest_disagree(self):
        self.skipped("movie", film(176, "Saw", "2004-10-01"))
        self.found_by_search("Saw", films=[film(999, "Saw", "2004-01-19")])

        rows = self.run_command(apply=True)

        self.assertEqual((rows[self.saw.pk]["verdict"], rows[self.saw.pk]["reason"]), ("manual", "источники расходятся"))
        self.assertEqual(self.tmdb(self.saw), ("", None))

    def test_old_title_without_skipped_records_of_its_year_is_manual(self):
        self.skipped("movie", film(300, "Saw", "2010-01-01"))  # Same name, another year: not this title's evidence.
        self.found_by_search("Saw", films=[film(176, "Saw", "2004-10-01")])

        rows = self.run_command(apply=True)

        self.assertEqual((rows[self.saw.pk]["verdict"], rows[self.saw.pk]["reason"]), ("manual", "нет ответа: manifests"))

    def test_title_with_ids_needs_wikidata_imdb_and_manifest_to_agree(self):
        agreed = Movie.objects.create(name="Yatterman", year=2008, wikidata_id="Q1", imdb_id="tt0000001")
        disputed = Movie.objects.create(name="Love Story", year=1963, wikidata_id="Q2", imdb_id="tt0000002")
        FixtureAPI.entities_by_qid = {"Q1": tmdb_claim("P4983", "100"), "Q2": tmdb_claim("P4983", "200")}
        FixtureAPI.answers[f"{TMDB}/find/tt0000001"] = {"movie_results": [], "tv_results": [series(100, "Yatterman", "2008-01-14")]}
        FixtureAPI.answers[f"{TMDB}/find/tt0000002"] = {"movie_results": [], "tv_results": [series(200, "Love Story", "1963-01-01")]}
        self.saved(agreed, "tv", series(100, "Yatterman", "2008-01-14"))
        self.saved(disputed, "tv", series(201, "Love Story", "1963-05-01"))  # The importer saved another record into it.

        rows = self.run_command(apply=True)

        self.assertEqual(self.tmdb(agreed), ("tv", 100))
        self.assertEqual((rows[disputed.pk]["verdict"], rows[disputed.pk]["reason"]), ("manual", "источники расходятся"))
        self.assertIn("tv 201 «Love Story» 1963", rows[disputed.pk]["manifests"])
        self.assertEqual(self.tmdb(disputed), ("", None))
        self.assertEqual(rows[self.saw.pk]["wikidata"], "—")  # Sources that do not apply to a title are not asked.

    def test_manifest_naming_another_qid_is_manual(self):
        merged = Movie.objects.create(name="SlideShow", year=2013, wikidata_id="Q1", imdb_id="tt0000001")
        FixtureAPI.entities_by_qid = {"Q1": tmdb_claim("P4983", "100")}
        FixtureAPI.answers[f"{TMDB}/find/tt0000001"] = {"movie_results": [], "tv_results": [series(100, "SlideShow", "2013-01-01")]}
        self.saved(merged, "tv", series(100, "SlideShow", "2013-01-01"), qid="Q99")  # TMDB still names an old QID.

        rows = self.run_command(apply=True)

        self.assertEqual((rows[merged.pk]["verdict"], rows[merged.pk]["reason"]), ("manual", link_legacy_tmdb.MANIFESTS_DISAGREE))
        self.assertIn("tv 100 «SlideShow» 2013", rows[merged.pk]["manifests"])
        self.assertEqual(self.tmdb(merged), ("", None))

    def test_record_held_by_another_title_is_manual(self):
        holder = Movie.objects.create(name="Saw (imported)", year=2004, tmdb_type="movie", tmdb_id=176)
        self.skipped("movie", film(176, "Saw", "2004-10-01"))
        self.found_by_search("Saw", films=[film(176, "Saw", "2004-10-01")])

        rows = self.run_command(apply=True)

        self.assertEqual(rows[self.saw.pk]["reason"], f"запись TMDB уже у тайтла #{holder.pk}")
        self.assertEqual(self.tmdb(self.saw), ("", None))

    def test_one_record_suggested_for_two_titles_is_manual(self):
        twin = Movie.objects.create(name="Saw", year=2004)
        self.skipped("movie", film(176, "Saw", "2004-10-01"))
        self.found_by_search("Saw", films=[film(176, "Saw", "2004-10-01")])

        rows = self.run_command(apply=True)

        self.assertEqual({rows[self.saw.pk]["verdict"], rows[twin.pk]["verdict"]}, {"manual"})
        self.assertEqual(self.tmdb(self.saw), ("", None))
