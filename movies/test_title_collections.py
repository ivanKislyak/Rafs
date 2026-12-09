"""Title series: model rules, saving and ordering, import hooks and the "Other parts" block."""
from datetime import date
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse

from core.perf import QueryBudget
from movies.models import Collection, CollectionPart, Movie
from movies.services import title_collections
from movies.services.title_collections import (
    CollectionData, PartData, collection_block, save_collection, tmdb_collection_data,
)
from movies.services.title_import import POSTER_BASE, StaffImportError, import_tmdb
from movies.test_title_import import FixtureWebAPI, matrix_details, matrix_entity

MODULE = "movies.services.title_collections"


class CleanCacheTestCase(TestCase):
    """parler keeps translations in the default cache; SQLite reuses primary keys after a rollback."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)


def named(collection, **names):
    for language, name in names.items():
        collection.set_current_language(language)
        collection.name = name
        collection.save()
    return collection


class ModelTests(CleanCacheTestCase):
    def test_tmdb_id_needs_its_type_and_is_unique_per_type(self):
        Movie.objects.create(name="Matrix", tmdb_id=603, tmdb_type="movie")
        Movie.objects.create(name="Other 603", tmdb_id=603, tmdb_type="tv")  # Another numbering.
        Movie.objects.create(name="No TMDB 1")
        Movie.objects.create(name="No TMDB 2")  # Many empty rows are fine.
        with self.assertRaises(IntegrityError), transaction.atomic():
            Movie.objects.create(name="Duplicate", tmdb_id=603, tmdb_type="movie")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Movie.objects.create(name="No type", tmdb_id=1)

    def test_missing_part_title_falls_back_to_english_and_poster_uses_the_import_base(self):
        part = CollectionPart(titles={"en": "Saw", "ru": "Пила"}, poster_path="/saw.jpg")
        self.assertEqual((part.title_in("ru"), part.title_in("kk")), ("Пила", "Saw"))
        self.assertEqual(part.poster_url, POSTER_BASE + "/saw.jpg")
        self.assertEqual(CollectionPart().poster_url, "")


class SaveCollectionTests(CleanCacheTestCase):
    def setUp(self):
        super().setUp()
        self.first = Movie.objects.create(name="Part 1", year=2001)
        self.second = Movie.objects.create(name="Part 2", year=2003)

    def data(self, *parts, **fields):
        return CollectionData(source="tmdb", names={"en": "Series"}, parts=list(parts), tmdb_collection_id=10, **fields)

    def order(self, collection):
        return list(collection.parts.order_by("position").values_list("movie_id", "tmdb_id"))

    def test_order_is_date_then_number_then_year_of_our_title(self):
        save_collection(self.data(
            PartData(movie_id=self.second.pk),  # No part date: 1 January 2003.
            PartData(tmdb_id=7, release_date=date(2003, 6, 3), ordinal="2", titles={"en": "B"}),
            PartData(tmdb_id=8, release_date=date(2003, 6, 3), ordinal="1", titles={"en": "A"}),
            PartData(movie_id=self.first.pk, release_date=date(2001, 5, 1)),
        ))
        collection = Collection.objects.get()
        self.assertEqual(self.order(collection), [(self.first.pk, None), (self.second.pk, None), (None, 8), (None, 7)])
        self.assertEqual(list(collection.parts.order_by("position").values_list("position", flat=True)), [1, 2, 3, 4])

    def test_second_save_is_unchanged_and_staff_names_survive(self):
        data = self.data(PartData(movie_id=self.first.pk), PartData(tmdb_id=9, release_date=date(2005, 1, 1), titles={"en": "C"}))
        self.assertEqual(save_collection(data), "created")
        collection = named(Collection.objects.get(), en="Edited by staff")
        cache.clear()
        self.assertEqual(save_collection(data), "unchanged")
        self.assertEqual(Collection.objects.get().safe_translation_getter("name", language_code="en"), "Edited by staff")

    def test_a_missing_part_becomes_ours_and_dropped_missing_parts_go_away(self):
        save_collection(self.data(
            PartData(movie_id=self.first.pk, tmdb_id=1),
            PartData(tmdb_id=2, release_date=date(2003, 1, 1), titles={"en": "Two"}, poster_path="/2.jpg"),
            PartData(tmdb_id=3, release_date=date(2009, 1, 1), titles={"en": "Three"}),
        ))
        self.assertEqual(save_collection(self.data(
            PartData(movie_id=self.first.pk, tmdb_id=1),
            PartData(movie_id=self.second.pk, tmdb_id=2, release_date=date(2003, 1, 1)),
        )), "updated")
        collection = Collection.objects.get()
        self.assertEqual(self.order(collection), [(self.first.pk, 1), (self.second.pk, 2)])
        part = collection.parts.get(tmdb_id=2)
        self.assertEqual((part.titles, part.poster_path), ({}, ""))

    def test_merged_qid_already_used_by_a_wikidata_series_is_not_copied(self):
        Collection.objects.create(source="wikidata", wikidata_id="Q5")
        self.assertEqual(save_collection(self.data(PartData(movie_id=self.first.pk), wikidata_id="Q5")), "created")
        self.assertIsNone(Collection.objects.get(tmdb_collection_id=10).wikidata_id)

    def test_our_titles_are_never_removed_automatically(self):
        save_collection(self.data(PartData(movie_id=self.first.pk), PartData(movie_id=self.second.pk)))
        save_collection(self.data(PartData(movie_id=self.first.pk)))
        self.assertEqual(CollectionPart.objects.count(), 2)

    def test_tmdb_payload_drops_undated_announcements(self):
        payload = {"id": 10, "name": "Series", "parts": [
            {"id": 1, "title": "One", "release_date": "2001-01-01"},
            {"id": 2, "title": "Untitled", "release_date": ""},
            {"id": 3, "title": "Ours, no date", "release_date": ""},
            {"id": 4, "title": "Bad poster", "release_date": "2010-01-01", "poster_path": "javascript:x"},
        ]}
        data = tmdb_collection_data(payload, {}, {3: self.first.pk})
        self.assertEqual([(p.tmdb_id, p.movie_id) for p in data.parts], [(1, None), (3, self.first.pk), (4, None)])
        self.assertEqual((data.skipped_undated, data.parts[2].poster_path), (1, ""))


def collection_api(*, belongs=True):
    """The Matrix import fixtures plus TMDB /collection (en with translations; ru)."""
    details = matrix_details()
    if belongs:
        details["belongs_to_collection"] = {"id": 2344, "name": "The Matrix Collection", "poster_path": "/c.jpg"}
    collection = {"id": 2344, "name": "The Matrix Collection",
                  "translations": {"translations": [{"iso_639_1": "ru", "iso_3166_1": "RU", "data": {"title": "Матрица (Коллекция)"}}]},
                  "parts": [{"id": 603, "title": "The Matrix", "release_date": "1999-03-31"},
                            {"id": 604, "title": "The Matrix Reloaded", "release_date": "2003-05-15", "poster_path": "/r.jpg"}]}

    class CollectionAPI(FixtureWebAPI):
        def get(self, url, params=None):
            if url.endswith("/collection/2344"):
                self.calls.append((url, dict(params or {})))
                if (params or {}).get("language", "en-US").startswith("ru"):
                    return {"id": 2344, "parts": [{"id": 604, "title": "Матрица: Перезагрузка"}]}
                return collection
            return super().get(url, params)

    return CollectionAPI(tmdb={("movie", 603): details}, documents={"Q83495": matrix_entity()})


class ImportHookTests(CleanCacheTestCase):
    def test_staff_import_sets_tmdb_id_and_loads_the_new_collection_after_commit(self):
        with self.captureOnCommitCallbacks(execute=True):
            result = import_tmdb("movie", 603, api=collection_api())
        movie = Movie.objects.get(pk=result.movie.pk)
        self.assertEqual((movie.tmdb_type, movie.tmdb_id), ("movie", 603))
        collection = Collection.objects.get(tmdb_collection_id=2344)
        self.assertIsNotNone(collection.fetched_at)
        self.assertEqual(collection.safe_translation_getter("name", language_code="ru"), "Матрица (Коллекция)")
        parts = list(collection.parts.order_by("position"))
        self.assertEqual([(p.movie_id, p.tmdb_id) for p in parts], [(movie.pk, 603), (None, 604)])
        self.assertEqual(parts[1].titles, {"en": "The Matrix Reloaded", "ru": "Матрица: Перезагрузка"})

    def test_bulk_import_without_network_creates_an_english_stub(self):
        """import_one has no API: the collection waits for fill_collections (fetched_at NULL)."""
        with self.captureOnCommitCallbacks(execute=False):
            result = import_tmdb("movie", 603, api=collection_api())
        collection = Collection.objects.get()
        self.assertIsNone(collection.fetched_at)
        self.assertEqual(collection.safe_translation_getter("name", language_code="en"), "The Matrix Collection")
        self.assertEqual(list(collection.parts.values_list("movie_id", "release_date")), [(result.movie.pk, date(1999, 3, 31))])

    def test_import_links_a_missing_part_by_tmdb_id(self):
        collection = Collection.objects.create(source="tmdb", tmdb_collection_id=2344, fetched_at="2026-01-01T00:00Z")
        CollectionPart.objects.create(collection=collection, tmdb_id=603, release_date=date(1999, 3, 31),
                                      titles={"en": "The Matrix"}, poster_path="/m.jpg", position=1)
        with self.captureOnCommitCallbacks(execute=True):
            result = import_tmdb("movie", 603, api=collection_api())
        part = CollectionPart.objects.get()
        self.assertEqual((part.movie_id, part.titles, part.poster_path, part.position), (result.movie.pk, {}, "", 1))

    def test_import_links_a_missing_wikidata_part_by_qid(self):
        collection = Collection.objects.create(source="wikidata", wikidata_id="Q1210827")
        CollectionPart.objects.create(collection=collection, wikidata_id="Q83495", release_date=date(1999, 3, 31))
        with self.captureOnCommitCallbacks(execute=True):
            result = import_tmdb("movie", 603, api=collection_api(belongs=False))
        self.assertEqual(CollectionPart.objects.get().movie_id, result.movie.pk)

    def test_a_collection_failure_never_undoes_the_import(self):
        with patch(f"{MODULE}.attach_tmdb_collection", side_effect=RuntimeError("boom")), \
                self.assertLogs(MODULE, "ERROR"), self.captureOnCommitCallbacks(execute=True):
            result = import_tmdb("movie", 603, api=collection_api())
        self.assertTrue(Movie.objects.filter(pk=result.movie.pk, tmdb_id=603).exists())
        self.assertFalse(Collection.objects.exists())

    def test_tmdb_id_taken_by_another_title_is_a_conflict(self):
        matrix = Movie.objects.create(name="The Matrix", wikidata_id="Q83495")
        Movie.objects.create(name="Earlier record", tmdb_id=603, tmdb_type="movie")
        with self.assertRaises(StaffImportError) as raised:
            import_tmdb("movie", 603, api=collection_api(belongs=False))
        self.assertEqual(raised.exception.code, "rejected")
        self.assertIsNone(Movie.objects.get(pk=matrix.pk).tmdb_id)


class BlockTests(CleanCacheTestCase):
    def setUp(self):
        super().setUp()
        self.movies = [Movie.objects.create(name=f"Part {n}", year=2000 + n) for n in range(1, 4)]

    def series(self, movies, *, tmdb=None, qid=None, visible=True, missing=()):
        collection = named(Collection.objects.create(
            source="tmdb" if tmdb else "wikidata", tmdb_collection_id=tmdb, wikidata_id=qid, is_visible=visible), en=f"S{tmdb or qid}")
        for position, movie in enumerate(movies, start=1):
            CollectionPart.objects.create(collection=collection, movie=movie, position=position)
        for offset, (title, released) in enumerate(missing, start=len(movies) + 1):
            CollectionPart.objects.create(collection=collection, position=offset, titles={"en": title}, release_date=released)
        return collection

    def test_tmdb_first_then_the_smallest_visible_wikidata_series(self):
        first = self.movies[0]
        mcu = self.series(self.movies, qid="Q642878")
        avengers = self.series(self.movies[:2], qid="Q20021634")
        self.assertEqual(collection_block(first, "en").collection, avengers)
        self.series(self.movies[:1], qid="Q1", missing=[("Next", date(2030, 1, 1))])  # 2 parts, smaller still
        tmdb = self.series(self.movies, tmdb=86311)
        self.assertEqual(collection_block(first, "en").collection, tmdb)
        Collection.objects.filter(pk=tmdb.pk).update(is_visible=False)
        self.assertNotEqual(collection_block(first, "en").collection, mcu)

    def test_no_block_without_another_part(self):
        self.series(self.movies[:1], tmdb=1, missing=[])
        collection = self.series(self.movies[:1], qid="Q2")
        CollectionPart.objects.create(collection=collection, titles={"en": "Undated"}, position=5)  # Not shown.
        self.assertIsNone(collection_block(self.movies[0], "en"))

    def test_query_count_does_not_grow_with_the_series(self):
        small = self.series(self.movies[:2], tmdb=1)
        many = [Movie.objects.create(name=f"Long {n}", year=1990 + n) for n in range(20)]
        self.series(many, tmdb=2, missing=[("Missing", date(2030, 1, 1))])
        for movie in (self.movies[0], many[5]):
            cache.clear()
            with QueryBudget(4) as budget:
                block = collection_block(movie, "en")
                [(part.display_title, part.display_year) for part in block.parts]
            self.assertLessEqual(budget.count, 4)
        self.assertEqual(len(collection_block(many[5], "en").parts), 21)
        self.assertEqual(small.parts.count(), 2)

    def test_page_renders_current_ours_and_missing_parts(self):
        collection = self.series(self.movies[:2], tmdb=656, missing=[("Saw X", date(2023, 9, 27))])
        CollectionPart.objects.filter(collection=collection, movie__isnull=True).update(
            titles={"en": "Saw X", "ru": "Пила X"}, poster_path="/x.jpg")
        named(collection, ru="Пила (Коллекция)")
        response = self.client.get(reverse("movies:detail", args=[self.movies[1].pk]), HTTP_ACCEPT_LANGUAGE="ru")
        self.assertContains(response, "Другие части")
        self.assertContains(response, "Пила (Коллекция)")
        self.assertContains(response, "Пила X")
        self.assertContains(response, "Пока нет на RAFS")
        self.assertContains(response, 'aria-current="page"', count=1)
        self.assertContains(response, reverse("movies:detail", args=[self.movies[0].pk]))
        self.assertContains(response, "w342/x.jpg")
        self.assertContains(response, "title-collection.css")
        self.assertContains(response, "title-collection.js")

    def test_page_without_series_has_no_block_or_assets(self):
        response = self.client.get(reverse("movies:detail", args=[self.movies[0].pk]))
        self.assertNotContains(response, "data-title-collection")
        self.assertNotContains(response, "title-collection.js")

    def test_page_query_count_is_the_same_for_short_and_long_series(self):
        counts = []
        for size in (2, 15):
            movies = [Movie.objects.create(name=f"S{size}-{n}", year=1990 + n) for n in range(size)]
            self.series(movies, tmdb=1000 + size)
            cache.clear()
            with QueryBudget(100) as budget:
                response = self.client.get(reverse("movies:detail", args=[movies[0].pk]))
            self.assertEqual(response.status_code, 200)
            counts.append(budget.count)
        self.assertEqual(counts[0], counts[1])


@skipUnless(connection.vendor == "postgresql", "Partial unique indexes and row locks as in production")
class PostgresTests(CleanCacheTestCase):
    def test_save_and_block_on_postgresql(self):
        movie = Movie.objects.create(name="One", year=2001)
        other = Movie.objects.create(name="Two", year=2002)
        save_collection(CollectionData(source="tmdb", names={"en": "S", "ru": "С"}, tmdb_collection_id=5, parts=[
            PartData(movie_id=other.pk, tmdb_id=2), PartData(movie_id=movie.pk, tmdb_id=1),
            PartData(tmdb_id=3, release_date=date(2010, 1, 1), titles={"en": "Three"}),
        ]))
        block = collection_block(movie, "ru")
        self.assertEqual(block.name, "С")
        self.assertEqual([part.display_title for part in block.parts], ["One", "Two", "Three"])
        self.assertEqual(title_collections.save_collection(CollectionData(
            source="tmdb", names={}, tmdb_collection_id=5, parts=[PartData(movie_id=movie.pk, tmdb_id=1)])), "updated")


class AdminTests(CleanCacheTestCase):
    def test_missing_parts_filter_lists_series_to_import(self):
        from django.contrib.auth import get_user_model
        admin = get_user_model().objects.create_superuser(username="boss", email="boss@example.com", password="x")
        self.client.force_login(admin)
        movie = Movie.objects.create(name="Ours", year=2001)
        complete = named(Collection.objects.create(source="tmdb", tmdb_collection_id=1), en="Complete series")
        CollectionPart.objects.create(collection=complete, movie=movie, position=1)
        gaps = named(Collection.objects.create(source="tmdb", tmdb_collection_id=2), en="Series with gaps")
        CollectionPart.objects.create(collection=gaps, movie=movie, position=1)
        CollectionPart.objects.create(collection=gaps, titles={"en": "Not here"}, release_date=date(2010, 1, 1), position=2)
        url = reverse("admin:movies_collection_changelist")
        response = self.client.get(url, {"missing": "yes"})
        self.assertContains(response, "Series with gaps")
        self.assertNotContains(response, "Complete series")
        response = self.client.get(reverse("admin:movies_collection_change", args=[gaps.pk]))
        self.assertContains(response, "Not here")
