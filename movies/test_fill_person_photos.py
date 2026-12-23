"""fill_person_photos: exact-ID matching, dry run, resumption and no marking on errors."""

import io
import os
import tempfile
from unittest import mock
from urllib.parse import parse_qs

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from movies.movie_models import Person

SPARQL = "https://query.wikidata.org/sparql"
TMDB = "https://api.themoviedb.org/3"


class FakeResponse:
    def __init__(self, status: int = 200, payload=None):
        self.status_code = status
        self.payload = payload
        self.headers = {}

    def json(self):
        return self.payload


class FakeAPI:
    """Wikidata and TMDB answers by QID/ID; records every request."""

    def __init__(self, wikidata: dict, people: dict, find: dict | None = None, fail_tmdb: int | None = None):
        self.wikidata, self.people, self.find = wikidata, people, find or {}
        self.fail_tmdb = fail_tmdb
        self.calls: list[str] = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls.append(url)
        if url == SPARQL:
            qids = [token[3:] for token in params["query"].split() if token.startswith("wd:Q")]
            rows = []
            for qid in qids:
                tmdb, imdb = self.wikidata.get(qid, ([], []))
                for value in tmdb or [None]:
                    for other in imdb or [None]:
                        row = {"item": {"value": f"http://www.wikidata.org/entity/{qid}"}}
                        if value:
                            row["tmdb"] = {"value": value}
                        if other:
                            row["imdb"] = {"value": other}
                        rows.append(row)
            return FakeResponse(payload={"results": {"bindings": rows}})
        if self.fail_tmdb is not None and url.startswith(TMDB):
            return FakeResponse(self.fail_tmdb, {})
        if url.startswith(TMDB + "/person/"):
            person_id = int(url.rsplit("/", 1)[1])
            return FakeResponse(payload=self.people[person_id]) if person_id in self.people else FakeResponse(404)
        if url.startswith(TMDB + "/find/"):
            return FakeResponse(payload={"person_results": self.find.get(url.rsplit("/", 1)[1], [])})
        raise AssertionError(f"unexpected request {url}")


def tmdb(person_id: int, qid: str = "", imdb: str = "", path: str | None = "/face.jpg") -> dict:
    return {"id": person_id, "profile_path": path, "imdb_id": imdb,
            "external_ids": {"wikidata_id": qid, "imdb_id": imdb}}


class FillPersonPhotosTests(TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.state = state.name
        self.enterContext(mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "test-token"}))
        self.enterContext(mock.patch("time.sleep"))
        self.scott = Person.objects.create(wikidata_id="Q56005")
        self.weaver = Person.objects.create(wikidata_id="Q102642")
        self.nobody = Person.objects.create(wikidata_id="Q999")

    def run_command(self, api: FakeAPI, *args: str) -> str:
        out = io.StringIO()
        with mock.patch("requests.Session.get", side_effect=api):
            call_command("fill_person_photos", "--state-dir", self.state, *args, stdout=out)
        return out.getvalue()

    def standard_api(self) -> FakeAPI:
        return FakeAPI(
            wikidata={"Q56005": (["578"], ["nm0000631"]), "Q102642": ([], ["nm0000244"])},
            people={578: tmdb(578, "Q56005", "nm0000631"), 10205: tmdb(10205, "", "nm0000244", None)},
            find={"nm0000244": [{"id": 10205}]},
        )

    def test_dry_run_matches_but_writes_nothing(self):
        output = self.run_command(self.standard_api(), "--dry-run")
        self.assertIn("Dry run", output)
        self.assertIn("photo 1", output)
        for person in Person.objects.all():
            self.assertEqual((person.tmdb_id, person.photo_url, person.photo_checked_at), (None, "", None))

    def test_tmdb_id_and_imdb_fallback_fill_the_link_and_mark_checked(self):
        api = self.standard_api()
        self.run_command(api)
        self.scott.refresh_from_db()
        self.assertEqual(self.scott.tmdb_id, 578)
        self.assertEqual(self.scott.photo_url, "https://image.tmdb.org/t/p/w185/face.jpg")
        self.assertIsNotNone(self.scott.photo_checked_at)
        # Found through /find by the single IMDb ID; TMDB has no portrait: checked, no link.
        self.weaver.refresh_from_db()
        self.assertEqual((self.weaver.tmdb_id, self.weaver.photo_url), (10205, ""))
        self.assertIsNotNone(self.weaver.photo_checked_at)
        # No identifiers: never looked up by name, not marked.
        self.nobody.refresh_from_db()
        self.assertIsNone(self.nobody.photo_checked_at)
        self.assertFalse([call for call in api.calls if "search" in call])

    def test_disagreeing_or_ambiguous_identifiers_are_skipped(self):
        api = FakeAPI(
            wikidata={"Q56005": (["578"], []), "Q102642": ([], ["nm0000244"]), "Q999": (["1", "2"], [])},
            people={578: tmdb(578, "Q1")},  # TMDB says this is another Wikidata item
            find={"nm0000244": [{"id": 3}, {"id": 4}]},
        )
        output = self.run_command(api)
        self.assertIn("wikidata_mismatch 1", output)
        self.assertIn("find_ambiguous 1", output)
        self.assertIn("several_tmdb_ids 1", output)
        self.assertFalse(Person.objects.filter(photo_checked_at__isnull=False).exists())
        self.assertFalse(Person.objects.filter(tmdb_id__isnull=False).exists())

    def test_a_tmdb_id_already_used_by_another_person_is_not_taken(self):
        Person.objects.create(wikidata_id="Q1", tmdb_id=578)
        output = self.run_command(self.standard_api())
        self.assertIn("tmdb_id_taken 1", output)
        self.scott.refresh_from_db()
        self.assertIsNone(self.scott.photo_checked_at)

    def test_429_that_outlasts_the_retries_stops_and_marks_nobody(self):
        api = self.standard_api()
        api.fail_tmdb = 429
        with self.assertRaises(CommandError):
            self.run_command(api)
        # import_popular_movies.API retried the same TMDB request before giving up.
        self.assertEqual(sum(call.startswith(TMDB) for call in api.calls), 6)
        self.assertFalse(Person.objects.filter(photo_checked_at__isnull=False).exists())
        # The next run, with TMDB back, does the work.
        self.run_command(self.standard_api())
        self.assertTrue(Person.objects.filter(pk=self.scott.pk, photo_checked_at__isnull=False).exists())

    def test_network_error_marks_nobody(self):
        import requests

        api = self.standard_api()
        with mock.patch("requests.Session.get", side_effect=[api(SPARQL, {"query": "wd:Q56005 wd:Q102642 wd:Q999"})]
                        + [requests.ConnectionError()] * 10):
            with self.assertRaises(CommandError):
                call_command("fill_person_photos", "--state-dir", self.state, stdout=io.StringIO())
        self.assertFalse(Person.objects.filter(photo_checked_at__isnull=False).exists())

    def test_rerun_continues_without_asking_again_and_limit_is_respected(self):
        first = self.standard_api()
        self.run_command(first, "--limit", "1")
        self.assertEqual(Person.objects.filter(photo_checked_at__isnull=False).count(), 1)
        second = self.standard_api()
        self.run_command(second)
        self.assertEqual(Person.objects.filter(photo_checked_at__isnull=False).count(), 2)
        third = self.standard_api()
        output = self.run_command(third)
        # Everyone is checked or skipped for a reason: nothing left to ask.
        self.assertIn("К обработке: 0 человек.", output)
        self.assertEqual(third.calls, [])

    def test_recheck_days_reads_old_portraits_again(self):
        self.run_command(self.standard_api())
        Person.objects.update(photo_checked_at="2020-01-01T00:00:00Z")
        output = self.run_command(self.standard_api(), "--recheck-days", "180")
        self.assertIn("К обработке: 2 человек.", output)

    def test_request_rates_have_a_floor(self):
        with self.assertRaises(CommandError):
            self.run_command(self.standard_api(), "--tmdb-delay", "0")


class SparqlQueryTests(TestCase):
    def test_one_query_per_batch_with_exact_properties(self):
        captured = []

        def answer(url, params=None, headers=None, timeout=None):
            captured.append(parse_qs(f"q={params['query']}")["q"][0] if url == SPARQL else url)
            return FakeResponse(payload={"results": {"bindings": []}})

        for number in range(5):
            Person.objects.create(wikidata_id=f"Q{10 + number}")
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "t"}), \
                mock.patch("time.sleep"), mock.patch("requests.Session.get", side_effect=answer):
            call_command("fill_person_photos", "--state-dir", state, "--batch", "2", stdout=io.StringIO())
        self.assertEqual(len(captured), 3)
        self.assertIn("wdt:P4985", captured[0])
        self.assertIn("wdt:P345", captured[0])
        self.assertNotIn("rdfs:label", captured[0])


class ImporterLockTests(TestCase):
    def test_refuses_to_run_while_another_importer_holds_the_lock(self):
        from django.db import connection, connections

        if connection.vendor != "postgresql":
            self.skipTest("the importers' lock is a PostgreSQL advisory lock")
        other = connections.create_connection("default")
        try:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [704913204817])
            with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "t"}), \
                    mock.patch("requests.Session.get", side_effect=AssertionError("no request under a held lock")):
                with self.assertRaisesMessage(CommandError, "Другой импорт RAFS уже работает"):
                    call_command("fill_person_photos", "--state-dir", state, stdout=io.StringIO())
        finally:
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [704913204817])
            other.close()
