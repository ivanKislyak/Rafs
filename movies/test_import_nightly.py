"""Nightly import readiness: search documents, popularity, stop signals, the recent window.

Fixture HTTP and isolated test databases only; never TMDB, Wikidata or production data.
"""
import copy
import io
import json
import signal
import sqlite3
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase

from movies.management.commands import import_animation as animation
from movies.management.commands import import_anime as anime
from movies.management.commands import import_popular_movies as popular
from movies.models import GlobalSearchIndex, Movie
from movies.movie_models import Person, Studio
from movies.services import animation_state
from movies.services.animation_state import AnimationState
from movies.services.search import search_documents
from movies.test_import_animation import FixtureAPI, ImportFixtures as AnimationFixtures, detail
from movies.test_import_anime import FixtureAPI as AnimeFixtureAPI, entity
from movies.test_import_catalogue import FixtureAPI as CatalogueAPI, ImportFixtures as CatalogueFixtures


def found(query: str, obj) -> bool:
    content_type = ContentType.objects.get_for_model(type(obj))
    return search_documents(query).filter(content_type=content_type, object_id=obj.pk).exists()


def retitle(item: dict, title: str) -> dict:
    """Every translation of a TMDB detail fixture gets one searchable title."""
    item = copy.deepcopy(item)
    for row in item["translations"]["translations"]:
        for field in ("title", "name"):
            if field in row["data"]:
                row["data"][field] = title
    return item


class LegacyAPI(FixtureAPI):
    """import_popular_movies' API on top of the animation fixtures (movie details only)."""

    def details(self, tmdb_id):
        return super().details("movie", tmdb_id)

    def get(self, url, params=None):
        if url.endswith("/discover/movie"):
            ids = sorted(number for kind, number in self.items if kind == "movie")
            return {"results": [{"id": number} for number in ids], "total_pages": 1}
        return super().get(url, params)


class TitledAnimeAPI(AnimeFixtureAPI):
    title = "quasaranime"
    documents = {
        **AnimeFixtureAPI.documents,
        "Q101": entity("Q101", P31=["Q20650540"], P4947=["42"], P345=["tt101"], P136=["Q900"],
                       P161=["Q950"], P272=["Q960"]),
        "Q950": entity("Q950"), "Q960": entity("Q960"),
    }

    def get(self, url, params=None):
        result = super().get(url, params)
        return retitle(result, self.title) if url.endswith(("/movie/42", "/tv/42")) else result


class OldCommandFixtures(AnimationFixtures):
    def run_popular(self, **options):
        with patch.object(popular, "API", LegacyAPI), patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture"}):
            call_command("import_popular_movies", limit=options.pop("limit", 20), skip_backfill=True, without_genres="",
                         state_dir=str(Path(self.temp.name) / "popular"), stdout=self.output, **options)

    def run_anime(self, **options):
        with patch.object(anime, "AnimeAPI", TitledAnimeAPI), \
                patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture-token"}), \
                patch.object(anime.settings, "BASE_DIR", Path(self.temp.name)):
            call_command("import_anime", state_dir=str(Path(self.temp.name) / "anime"), stdout=self.output,
                         limit=20, **options)


@skipUnless(connection.vendor == "postgresql", "Search documents exist only on PostgreSQL")
class OldCommandSearchTests(OldCommandFixtures, TestCase):
    def test_popular_card_is_searchable_right_after_the_import(self):
        FixtureAPI.items[("movie", 1)] = retitle(FixtureAPI.items[("movie", 1)], "quasarpopular")
        self.run_popular()
        movie = Movie.objects.get(wikidata_id="Q1001")
        self.assertTrue(found("quasarpopular", movie))

    def test_popular_filled_card_gets_a_fresh_document(self):
        movie = Movie.objects.create(name="Old name", wikidata_id="Q1001", imdb_id="tt1001")
        popular.refresh_movie_documents([movie.pk])
        self.assertFalse(found("quasarfilled", movie))
        FixtureAPI.items[("movie", 1)] = retitle(FixtureAPI.items[("movie", 1)], "quasarfilled")
        self.run_popular()
        self.assertEqual(Movie.objects.get().pk, movie.pk)
        self.assertTrue(found("quasarfilled", movie))  # A new Russian/German... title of the same card.

    def test_anime_cards_are_searchable_right_after_the_import(self):
        self.run_anime()
        self.assertEqual(Movie.objects.count(), 2)
        for movie in Movie.objects.all():
            with self.subTest(movie=movie.wikidata_id):
                self.assertTrue(found("quasaranime", movie))

    def test_dry_run_writes_no_documents(self):
        self.run_popular(dry_run=True)
        self.run_anime(dry_run=True)
        self.assertFalse(GlobalSearchIndex.objects.exists())


@skipUnless(connection.vendor == "postgresql", "Animation campaigns require PostgreSQL")
class CampaignBatchIndexTests(AnimationFixtures, TestCase):
    def test_a_batch_stopped_halfway_still_indexes_what_it_committed(self):
        self.add_movie(2)
        original = popular.relation_data
        calls = 0

        def stop_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt
            return original(*args)

        with patch.object(popular, "relation_data", stop_second), self.assertRaises(CommandError) as stopped:
            self.run_import(media_type="movie")
        self.assertEqual(stopped.exception.returncode, 130)
        movie = Movie.objects.get()
        self.assertTrue(GlobalSearchIndex.objects.filter(
            content_type=ContentType.objects.get_for_model(Movie), object_id=movie.pk).exists())


def has_document(obj) -> bool:
    return GlobalSearchIndex.objects.filter(
        content_type=ContentType.objects.get_for_model(type(obj)), object_id=obj.pk).exists()


class RelationDocumentsMixin:
    def assert_new_relations_indexed(self, people: set[str], studios: set[str]) -> None:
        self.assertEqual(set(Person.objects.values_list("wikidata_id", flat=True)), people)
        self.assertEqual(set(Studio.objects.values_list("wikidata_id", flat=True)), studios)
        for obj in [*Person.objects.all(), *Studio.objects.all()]:
            with self.subTest(obj=obj.wikidata_id):
                self.assertTrue(has_document(obj))
                self.assertTrue(found(f"en {obj.wikidata_id}", obj))


@skipUnless(connection.vendor == "postgresql", "Search documents exist only on PostgreSQL")
class NewPeopleAndStudiosTests(RelationDocumentsMixin, OldCommandFixtures, TestCase):
    def setUp(self):
        super().setUp()
        FixtureAPI.documents["Q1001"] = entity("Q1001", P31=["Q20650540"], P4947=["1"], P345=["tt1001"],
                                               P725=["Q900"], P272=["Q960"])
        FixtureAPI.documents["Q960"] = entity("Q960")

    def test_popular_movies(self):
        self.run_popular()
        self.assert_new_relations_indexed({"Q900"}, {"Q960"})

    def test_anime(self):
        self.run_anime()
        self.assert_new_relations_indexed({"Q950"}, {"Q960"})

    def test_animation(self):
        self.run_import()
        self.assert_new_relations_indexed({"Q900"}, {"Q960"})

    def test_an_existing_person_keeps_its_document_untouched(self):
        person = Person.objects.create(wikidata_id="Q900")
        self.run_import()
        self.assertFalse(has_document(person))  # Not created by the import: reindex_search's business.
        self.assertTrue(has_document(Studio.objects.get()))


@skipUnless(connection.vendor == "postgresql", "Search documents exist only on PostgreSQL")
class CatalogueRelationDocumentsTests(RelationDocumentsMixin, CatalogueFixtures, TestCase):
    def setUp(self):
        super().setUp()
        CatalogueAPI.documents.update({
            "Q2001": entity("Q2001", P31=["Q5398426"], P4983=["1"], P345=["tt2001"], P161=["Q950"], P272=["Q960"]),
            "Q1001": entity("Q1001", P31=["Q24862"], P4947=["1"], P345=["tt1001"], P495=["Q159"],
                            P57=["Q951"], P272=["Q961"]),
            "Q950": entity("Q950"), "Q951": entity("Q951"), "Q960": entity("Q960"), "Q961": entity("Q961"),
        })

    def test_series(self):
        self.run_import()
        self.assert_new_relations_indexed({"Q950"}, {"Q960"})

    def test_country_movies(self):
        self.run_import("import_country_movies")
        self.assert_new_relations_indexed({"Q951"}, {"Q961"})


class PopularityTests(OldCommandFixtures, TestCase):
    """tmdb_popularity is filled on creation from TMDB details and never replaces a known value."""

    def setUp(self):
        super().setUp()
        for key in list(FixtureAPI.items):
            FixtureAPI.items[key]["popularity"] = 88.5

    def test_popular_movies_new_card(self):
        self.run_popular()
        self.assertEqual(Movie.objects.get().tmdb_popularity, 88.5)

    def test_anime_new_cards(self):
        with patch.object(TitledAnimeAPI, "get", lambda api, url, params=None: (
                {**AnimeFixtureAPI.get(api, url, params), "popularity": 12.25}
                if url.endswith(("/movie/42", "/tv/42")) else AnimeFixtureAPI.get(api, url, params))):
            self.run_anime()
        self.assertEqual(sorted(Movie.objects.values_list("tmdb_popularity", flat=True)), [12.25, 12.25])

    def test_known_value_is_kept_and_zero_counts_as_unknown(self):
        known = Movie.objects.create(name="Known", wikidata_id="Q1001", imdb_id="tt1001", tmdb_popularity=3.5)
        self.run_popular()
        known.refresh_from_db()
        self.assertEqual(known.tmdb_popularity, 3.5)
        Movie.objects.filter(pk=known.pk).update(tmdb_popularity=0)
        self.run_popular(reprocess=True)
        known.refresh_from_db()
        self.assertEqual(known.tmdb_popularity, 88.5)

    def test_invalid_values_leave_the_default(self):
        for value in (-1, float("nan"), True, "7"):
            with self.subTest(value=value):
                self.assertIsNone(popular.tmdb_popularity({"popularity": value}))
        FixtureAPI.items[("movie", 1)]["popularity"] = -1
        self.run_popular()
        self.assertEqual(Movie.objects.get().tmdb_popularity, 0)


@skipUnless(connection.vendor == "postgresql", "Animation campaigns require PostgreSQL")
class CampaignPopularityTests(AnimationFixtures, TestCase):
    def test_animation_new_card_and_its_document(self):
        FixtureAPI.items[("movie", 1)]["popularity"] = 42.5
        self.run_import(media_type="movie")
        movie = Movie.objects.get()
        self.assertEqual(movie.tmdb_popularity, 42.5)
        document = GlobalSearchIndex.objects.get(content_type=ContentType.objects.get_for_model(Movie), object_id=movie.pk)
        self.assertEqual(document.tmdb_popularity, 42.5)
        self.assertEqual(self.summary()["run"], {"examined": 1, "created": 1, "processed": 1})


class StopSignalTests(OldCommandFixtures, TestCase):
    """The old commands stop on SIGTERM like on Ctrl+C, and an interrupted run never exits with 0."""

    def stop_second_title(self, number: int):
        original = popular.relation_data
        calls = 0

        def stop(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                signal.raise_signal(number)
            return original(*args)

        return patch.object(popular, "relation_data", stop)

    def test_popular_sigterm_rolls_back_the_current_card_and_resumes(self):
        self.add_movie(2)
        before = signal.getsignal(signal.SIGTERM)
        with self.stop_second_title(signal.SIGTERM), self.assertRaises(CommandError) as stopped:
            self.run_popular()
        self.assertEqual(stopped.exception.returncode, 143)
        self.assertEqual(Movie.objects.count(), 1)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)  # Handlers are restored.
        self.run_popular()
        self.assertEqual(Movie.objects.count(), 2)

    def test_anime_sigint_exit_code(self):
        before = signal.getsignal(signal.SIGINT)
        with self.stop_second_title(signal.SIGINT), self.assertRaises(CommandError) as stopped:
            self.run_anime()
        self.assertEqual(stopped.exception.returncode, 130)
        self.assertEqual(Movie.objects.count(), 1)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_signals_outside_the_main_thread_are_left_alone(self):
        result = {}

        def run():
            with popular.stopping_signals() as stopped:
                result["stopped"] = stopped

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        self.assertEqual(result["stopped"], {"signal": None})


# ---------------------------------------------------------------- the nightly window (--recent-days)

TODAY = date(2026, 12, 11)


def dated(item: dict, media: str, day: str) -> dict:
    item[popular.MEDIA_FIELDS[media][1]] = day
    return item


def discover_page(items: dict, url: str, params: dict, overflow=frozenset()) -> dict:
    """A TMDB discover answer: filtered by date range, origin country and genre, 20 per page."""
    media = url.rsplit("/", 1)[-1]
    field = "primary_release_date" if media == "movie" else "first_air_date"
    lower, upper = params.get(field + ".gte"), params.get(field + ".lte")
    released = popular.MEDIA_FIELDS[media][1]
    ids = sorted(
        number for (kind, number), item in items.items()
        if kind == media
        and (lower is None or lower <= item.get(released, "") <= upper)
        and (not params.get("with_origin_country") or params["with_origin_country"] in item.get("origin_country", []))
        and (not params.get("with_genres") or int(params["with_genres"]) in {g["id"] for g in item.get("genres", [])})
    )
    if (lower, upper) in overflow and params["page"] == 1:
        return {"results": [{"id": number} for number in ids[:20]], "total_pages": 600, "total_results": 12000}
    offset = (params["page"] - 1) * 20
    return {"results": [{"id": number} for number in ids[offset:offset + 20]],
            "total_pages": (len(ids) + 19) // 20, "total_results": len(ids)}


class WindowAPI(CatalogueAPI):
    """The catalogue fixtures with a date-aware discover."""

    overflow: set = set()  # (lower, upper) ranges that answer with more than 500 pages.

    def get(self, url, params=None):
        params = params or {}
        if "/discover/" not in url:
            return super().get(url, params)
        type(self).requests.append((url, dict(params)))
        return discover_page(self.items, url, params, self.overflow)


class AnimationWindowAPI(FixtureAPI):
    """The animation fixtures with a date-aware discover (Animation genre only)."""

    def get(self, url, params=None):
        params = params or {}
        if "/discover/" not in url:
            return super().get(url, params)
        assert params["with_genres"] == "16"
        type(self).requests.append((url, dict(params)))
        return discover_page(self.items, url, params)


def discover_requests() -> list[tuple[str, dict]]:
    return [(url, params) for url, params in WindowAPI.requests if "/discover/" in url]


def date_range(params: dict) -> tuple[str | None, str | None]:
    for field in ("primary_release_date", "first_air_date"):
        if field + ".gte" in params:
            return params[field + ".gte"], params[field + ".lte"]
    return None, None


class WindowFixtures(CatalogueFixtures):
    def setUp(self):
        super().setUp()
        WindowAPI.overflow = set()
        for media in ("tv", "movie"):
            dated(CatalogueAPI.items[(media, 1)], media, "2026-12-08")  # Inside [today-7, today+30].
        self.night = TODAY

    def run_window(self, command="import_series", **kwargs):
        kwargs.setdefault("recent_days", 7)
        with patch.object(animation, "AnimeAPI", WindowAPI), patch.object(animation_state, "today", lambda: self.night), \
                patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture-token", "TMDB_API_KEY": ""}):
            output = io.StringIO()
            try:
                call_command(command, state_dir=str(kwargs.pop("directory", self.root / command)), stdout=output, **kwargs)
            finally:
                self.output.write(output.getvalue())  # Kept when the command fails, too.
            return output.getvalue()

    def add(self, media: str, number: int, day: str, qid: str | None = None, **changes) -> None:
        item = dated(detail(media, number), media, day)
        item.update(changes)
        qid = qid or f"Q{(2000 if media == 'tv' else 1000) + number}"
        item["external_ids"] = {"wikidata_id": qid, "imdb_id": f"tt{qid[1:]}"}
        CatalogueAPI.items[(media, number)] = item
        prop = "P4983" if media == "tv" else "P4947"
        kind = "Q5398426" if media == "tv" else "Q24862"
        CatalogueAPI.documents[qid] = entity(qid, P31=[kind], **{prop: [str(number)]}, P345=[f"tt{qid[1:]}"])

    def partitions(self, command="import_series"):
        with sqlite3.connect(self.root / command / "state.sqlite3") as db:
            return db.execute("SELECT media_type,mode,lower_date,upper_date,status FROM partitions ORDER BY id").fetchall()

    def manifest(self, command="import_series"):
        with sqlite3.connect(self.root / command / "state.sqlite3") as db:
            db.row_factory = sqlite3.Row
            return {row["tmdb_id"]: dict(row) for row in db.execute("SELECT * FROM manifest")}


@skipUnless(connection.vendor == "postgresql", "Campaigns require PostgreSQL")
class RecentWindowTests(WindowFixtures, TestCase):
    def test_only_the_window_is_requested_without_an_undated_pass(self):
        self.add("tv", 2, "2026-11-01")  # Before the window: never seen.
        self.add("tv", 3, "2027-01-05")  # Announced, inside today+30.
        self.add("tv", 4, "2027-02-01")  # Too far ahead.
        self.run_window()
        requests = discover_requests()
        self.assertTrue(requests)
        self.assertEqual({date_range(params) for _url, params in requests}, {("2026-12-04", "2027-01-10")})
        self.assertEqual(set(self.manifest()), {1, 3})
        self.assertEqual(set(Movie.objects.values_list("wikidata_id", flat=True)), {"Q2001", "Q2003"})
        self.assertEqual(self.report()["window"]["from"], "2026-12-04")
        self.assertIsNone(self.report()["target_new"])

    def test_a_rerun_rescans_the_window_and_the_next_night_moves_it(self):
        self.run_window()
        first = len(discover_requests())
        self.add("tv", 2, "2026-12-10")  # Appeared on TMDB after the first run, same day.
        self.run_window()
        self.assertEqual(len(discover_requests()), 2 * first)
        self.assertIn(2, self.manifest())
        self.night = TODAY + timedelta(days=1)
        WindowAPI.requests.clear()
        self.run_window()
        self.assertEqual({date_range(params) for _url, params in discover_requests()}, {("2026-12-05", "2027-01-11")})
        statuses = [row[-1] for row in self.partitions()]
        self.assertEqual(statuses, ["retired", "done"])  # Yesterday's window is kept but never scanned again.
        self.assertEqual(Movie.objects.count(), 2)  # Titles of the manifest are not imported twice.

    def test_a_split_window_reopens_its_halves_on_the_next_run(self):
        WindowAPI.overflow = {("2026-12-04", "2027-01-10")}
        self.run_window()
        halves = {("2026-12-04", "2026-12-22"), ("2026-12-23", "2027-01-10")}
        self.assertTrue(halves <= {date_range(params) for _url, params in discover_requests()})
        WindowAPI.requests.clear()
        self.run_window()
        self.assertTrue(halves <= {date_range(params) for _url, params in discover_requests()})
        self.assertEqual(self.report()["campaign_state"]["pending_partitions"], 0)

    def test_country_passes_carry_the_window_dates(self):
        CatalogueAPI.items[("movie", 1)]["release_date"] = "2026-12-09"
        self.run_window("import_country_movies")
        requests = discover_requests()
        self.assertEqual({params.get("with_origin_country") for _url, params in requests}, {"RU", "UA", "KZ", None})
        self.assertEqual({date_range(params) for _url, params in requests}, {("2026-12-04", "2027-01-10")})
        self.assertEqual(Movie.objects.get().wikidata_id, "Q1001")

    def test_dates_are_not_part_of_the_selection_but_the_window_is(self):
        self.run_window()
        self.night = TODAY + timedelta(days=3)
        self.run_window(recent_days=14, lookahead_days=0)  # Another window size: the same state-dir.
        self.assertEqual(self.report()["window"], {"from": "2026-11-30", "to": "2026-12-14", "requeued_skips": 0,
                                                    "expired_cache_rows": 0})
        with self.assertRaisesMessage(CommandError, "--recent-days window"):
            self.run_import()  # A frozen campaign in the window's directory.
        with self.assertRaisesMessage(CommandError, "sliding window"):
            self.run_window(date_from="2020-01-01")
        with self.assertRaisesMessage(CommandError, "--target-new 0"):
            self.run_window(target_new=5)
        with self.assertRaisesMessage(CommandError, "State-dir belongs"):
            self.run_window(min_votes=10)  # The selection itself still has to match.

    def test_default_state_directories_never_mix_with_frozen_campaigns(self):
        with patch.object(settings, "BASE_DIR", self.root):
            self.run_window(directory="")
            self.run_window("import_all_movies", directory="")
        self.assertTrue((self.root / ".rafs_import" / "series-recent" / "state.sqlite3").exists())
        self.assertTrue((self.root / ".rafs_import" / "all_movies-recent" / "state.sqlite3").exists())


@skipUnless(connection.vendor == "postgresql", "Campaigns require PostgreSQL")
class FreshSkipRetryTests(WindowFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.add("tv", 2, "2026-12-10", qid="Q2002")
        CatalogueAPI.items[("tv", 2)]["external_ids"] = {"wikidata_id": "", "imdb_id": ""}  # No item yet.
        del CatalogueAPI.documents["Q2002"]

    def test_a_title_whose_wikidata_item_comes_later_is_imported_on_a_later_night(self):
        self.run_window()
        self.assertEqual(self.manifest()[2]["reason_code"], "no_wikidata_match")
        self.run_window()  # Same day: not due yet.
        self.assertEqual(self.report()["window"]["requeued_skips"], 0)
        self.assertEqual(self.manifest()[2]["attempts"], 1)
        self.add("tv", 2, "2026-12-10", qid="Q2002")  # The item appears in Wikidata, TMDB links it.
        self.night = TODAY + timedelta(days=1)
        self.run_window()
        self.assertEqual(self.report()["window"]["requeued_skips"], 1)
        self.assertEqual(self.manifest()[2]["status"], "created")
        self.assertTrue(Movie.objects.filter(wikidata_id="Q2002").exists())

    def test_retries_are_spaced_and_bounded(self):
        checks = []
        for offset in range(0, 40):
            self.night = TODAY + timedelta(days=offset)
            self.run_window(auto_retries=3)
            checks.append(self.manifest()[2]["attempts"])
        days = [offset for offset in range(1, 40) if checks[offset] != checks[offset - 1]]
        self.assertEqual(days, [1, 3, 7])  # Then never again: 1 check + 3 retries.
        self.assertEqual(self.manifest()[2]["status"], "skipped")

    def test_other_skips_and_dry_runs_are_left_alone(self):
        self.add("tv", 3, "2026-12-10")
        self.run_window()
        with sqlite3.connect(self.root / "import_series" / "state.sqlite3") as db:
            db.execute("UPDATE manifest SET status='skipped',reason_code='identity_conflict' WHERE tmdb_id=3")
        self.night = TODAY + timedelta(days=1)
        self.run_window(dry_run=True)
        self.assertEqual(self.manifest()[2]["status"], "skipped")  # A dry run changes no status.
        self.run_window(auto_retries=0)
        self.assertEqual(self.report()["window"]["requeued_skips"], 0)
        self.run_window()
        self.assertEqual(self.report()["window"]["requeued_skips"], 1)  # Only the no_wikidata_match row.
        self.assertEqual(self.manifest()[3]["status"], "skipped")


@skipUnless(connection.vendor == "postgresql", "Campaigns require PostgreSQL")
class AnimationWindowTests(AnimationFixtures, TestCase):
    def run_window(self, **options):
        with patch.object(animation, "AnimeAPI", AnimationWindowAPI), patch.object(animation_state, "today", lambda: TODAY), \
                patch.dict("os.environ", {"TMDB_READ_TOKEN": "fixture-secret", "TMDB_API_KEY": ""}):
            call_command("import_animation", state_dir=str(self.directory), stdout=self.output, recent_days=7, **options)

    def test_target_zero_scans_the_window(self):
        for media in ("movie", "tv"):
            dated(FixtureAPI.items[(media, 1)], media, "2026-12-01")  # Before the window.
        self.add_movie(2)
        dated(FixtureAPI.items[("movie", 2)], "movie", "2026-12-10")
        self.run_window(target_new=0)
        self.assertEqual(list(Movie.objects.values_list("wikidata_id", flat=True)), ["Q1002"])
        self.assertEqual(self.summary()["status"], "source_exhausted")
        self.assertEqual((self.summary()["target_new"], self.summary()["shortfall"]), (None, None))
        self.assertTrue(all(date_range(params) == ("2026-12-04", "2027-01-10")
                            for url, params in FixtureAPI.requests if "/discover/" in url))
        self.run_window()  # --target-new defaults to 0 in the window.
        with self.assertRaisesMessage(CommandError, "--target-new 0"):
            self.run_window(target_new=100)


# ---------------------------------------------------------------- the cache of a campaign


class CampaignCacheTests(SimpleTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = AnimationState(temp.name, {"importer": "animation-v2", "schema_version": 2, "sources": ["tv"],
                                                "window": "recent"})
        self.addCleanup(self.state.db.close)
        self.api = anime.AnimeAPI(self.state, "token", "", ["en"], lambda _message: None,
                                  {"tmdb": 0, "wikidata": 0, "sparql": 0})
        self.addCleanup(self.api.session.close)

    def test_answers_that_change_expire_and_the_rest_are_kept(self):
        self.api.cache_ttl = 3600
        expiring = [f"{popular.TMDB}/discover/tv", f"{popular.TMDB}/tv/7", f"{popular.TMDB}/movie/7",
                    popular.SPARQL, popular.WIKIDATA]
        for url in expiring:
            self.assertEqual(self.api.max_age(url), 3600, url)
        for url in (f"{popular.TMDB}/configuration", f"{popular.TMDB}/keyword/210024", f"{popular.TMDB}/find/tt1"):
            self.assertIsNone(self.api.max_age(url), url)
        self.api.cache_ttl = None
        self.assertIsNone(self.api.max_age(popular.SPARQL))  # The old commands: forever.

    def test_an_expired_answer_is_requested_again(self):
        self.api.cache_ttl = 3600
        answers = iter([{"id": 7, "v": 1}, {"id": 7, "v": 2}])
        response = lambda *args, **kwargs: type("R", (), {"status_code": 200, "headers": {}, "json": lambda self: next(answers)})()
        with patch.object(self.api.session, "get", side_effect=response) as get, patch("time.time", return_value=1_000_000):
            self.assertEqual(self.api.details("tv", 7)["v"], 1)
            self.assertEqual(self.api.details("tv", 7)["v"], 1)  # Fresh: from the cache.
        with patch.object(self.api.session, "get", side_effect=response) as get, patch("time.time", return_value=1_003_601):
            self.assertEqual(self.api.details("tv", 7)["v"], 2)
        self.assertEqual(get.call_count, 1)

    def test_purge_and_old_rows_of_unknown_age(self):
        self.state.db.execute("INSERT INTO cache(key,value) VALUES ('old','1')")  # Written before stored_at existed.
        with patch("time.time", return_value=1_000_000):
            self.state.put("new", 2)
        with patch("time.time", return_value=1_000_100):
            self.assertEqual(self.state.cached("old"), (True, 1))  # Without max_age: as before.
            self.assertEqual(self.state.cached("old", 3600), (False, None))
            self.assertEqual(self.state.cached("new", 3600), (True, 2))
            self.assertEqual(self.state.purge_cache(3600), 1)
        self.assertEqual([row[0] for row in self.state.db.execute("SELECT key FROM cache")], ["new"])

    def test_an_older_manifest_gets_the_new_columns_and_keeps_its_rows(self):
        config = {"importer": "animation-v2", "schema_version": 2, "sources": ["tv"], "window": "recent"}
        directory = self.state.directory
        self.state.db.close()
        with sqlite3.connect(directory / "state.sqlite3") as db:  # As written before this change.
            db.execute("ALTER TABLE manifest DROP COLUMN checked_on")
            db.execute("ALTER TABLE cache DROP COLUMN stored_at")
            db.execute("INSERT INTO manifest(media_type,tmdb_id,status,attempts) VALUES ('tv',5,'skipped',2)")
            db.execute("INSERT INTO cache VALUES ('kept','3')")
        for _ in range(2):  # The second open finds the columns and adds nothing.
            self.state = AnimationState(directory, config)
            self.assertEqual([tuple(row) for row in self.state.db.execute("SELECT tmdb_id,attempts,checked_on FROM manifest")],
                             [(5, 2, "")])
            self.assertEqual(self.state.cached("kept"), (True, 3))
            self.state.db.close()
        self.state = AnimationState(directory, config)


# ---------------------------------------------------------------- the nightly chain through call_command

NIGHTLY = ("import_animation", "import_series", "import_all_movies")


def last_json(output: str) -> dict:
    return json.loads(output.strip().splitlines()[-1])


@skipUnless(connection.vendor == "postgresql", "Campaigns and search documents require PostgreSQL")
class NightlyChainTests(WindowFixtures, TestCase):
    def setUp(self):
        super().setUp()
        CatalogueAPI.items[("movie", 1)]["genres"] = [{"id": 16}]  # So import_animation finds something too.
        self.add("movie", 2, "2026-12-10", production_countries=[{"iso_3166_1": "US"}], origin_country=["US"])

    def test_each_command_runs_by_option_names_and_ends_with_one_json_line(self):
        for command in NIGHTLY:
            with self.subTest(command=command):
                output = self.run_window(command, recent_days=7, lookahead_days=30, target_new=0, max_candidates=0,
                                         cache_ttl_hours=20, auto_retries=5)
                summary = last_json(output)
                self.assertEqual(summary["status"], "source_exhausted")
                self.assertEqual(summary["window"]["from"], "2026-12-04")
                self.assertEqual(summary, self.report(command))
        self.assertEqual(Movie.objects.count(), 3)  # tv/1, movie/1, movie/2; nothing twice.

    def test_a_busy_shared_lock_is_a_command_error_and_touches_nothing(self):
        import psycopg
        other = psycopg.connect(**connection.get_connection_params())
        other.autocommit = True
        self.addCleanup(other.close)
        other.execute("SELECT pg_advisory_lock(%s)", [704913204817])
        for command in NIGHTLY:
            with self.subTest(command=command), self.assertRaisesMessage(CommandError, "Другой импорт RAFS уже работает"):
                self.run_window(command)
            self.assertFalse((self.root / command / "state.sqlite3").exists())
        self.assertFalse(Movie.objects.exists())

    def test_a_failure_still_ends_with_the_json_line(self):
        with patch.object(popular, "refresh_movie_documents", side_effect=RuntimeError("index fixture")), \
                self.assertRaises(CommandError) as failure:
            self.run_window()
        self.assertEqual(failure.exception.returncode, 1)
        self.assertEqual(last_json(self.output.getvalue())["status"], "failed")


@skipUnless(connection.vendor == "postgresql", "reindex_search requires PostgreSQL")
class ReindexSearchSummaryTests(TestCase):
    def test_reindex_search_ends_with_one_json_line(self):
        movie = Movie.objects.create(name="Without a document")
        output = io.StringIO()
        call_command("reindex_search", types="movie", stdout=output)
        summary = last_json(output.getvalue())
        self.assertEqual(summary["status"], "done")
        self.assertEqual(summary["types"]["movie"], {"rebuilt": 0, "removed": 0, "added": 1})
        self.assertTrue(has_document(movie))
