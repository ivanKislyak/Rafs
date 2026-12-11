"""Universes ("From the same universe"): grouping rules, saving, the block, the page and fill_universes."""
import json
import re
from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse

from core.perf import QueryBudget
from movies.management.commands.import_popular_movies import run_lock
from movies.models import Collection, CollectionKind, CollectionPart, Country, Movie
from movies.services.title_collections import collection_block
from movies.services.title_universes import (
    Relations, StoredUniverse, UniverseData, build_universes, match_stored, save_universe, universe_block,
)
from movies.test_fill_collections import FakeSession, FillCollectionsTestCase
from movies.test_title_collections import CleanCacheTestCase, named

SERVICE = "movies.services.title_universes"


def pair(first, second):
    return frozenset((first, second))


def universe(movies, *, qid=None, source="wikidata", visible=True):
    collection = Collection.objects.create(kind=CollectionKind.UNIVERSE, source=source, wikidata_id=qid, is_visible=visible)
    for position, movie in enumerate(movies, start=1):
        CollectionPart.objects.create(collection=collection, movie=movie, position=position)
    return collection


def series(movies, *, tmdb=None, qid=None):
    collection = named(Collection.objects.create(source="tmdb" if tmdb else "wikidata", tmdb_collection_id=tmdb, wikidata_id=qid), en="Series")
    for position, movie in enumerate(movies, start=1):
        CollectionPart.objects.create(collection=collection, movie=movie, position=position)
    return collection


class BuildTests(CleanCacheTestCase):
    """Pure grouping on Movie pks; no database."""

    def build(self, relations, countries=None, franchises=None):
        return build_universes(relations, countries or {}, franchises or {})

    def test_links_form_one_component_and_foreign_remakes_are_dropped(self):
        relations = Relations(chain={pair(1, 2), pair(2, 3)}, adaptation={pair(3, 4), pair(1, 5), pair(1, 6)})
        countries = {1: {10}, 3: {10, 20}, 4: {20}, 5: {30}}  # 5: another country; 6: no countries, kept.
        universes, stats = self.build(relations, countries)
        self.assertEqual([data.movie_ids for data in universes], [frozenset({1, 2, 3, 4, 6})])
        self.assertEqual(stats["edges_dropped_countries"], 1)

    def test_a_big_component_keeps_only_direct_sequel_neighbours(self):
        chain = {pair(n, n + 1) for n in range(1, 5)}  # 1-2-3-4-5
        with patch(f"{SERVICE}.UNIVERSE_LIMIT", 3):
            universes, stats = self.build(Relations(chain=chain, adaptation={pair(1, 9)}))
        self.assertEqual(sorted(sorted(data.movie_ids) for data in universes), [[1, 2], [2, 3], [3, 4], [4, 5]])
        self.assertEqual(stats["components_trimmed"], 1)

    def test_franchises_are_separate_groups_with_limit_and_type_checks(self):
        franchise = {"types": {"Q196600"}, "names": {"en": "F"}}
        relations = Relations(franchises={"Q1": {1, 2}, "Q2": {2, 3}, "Q3": {1, 2, 3, 4}, "Q4": {7, 8}, "Q5": {9}})
        info = {"Q1": franchise, "Q2": franchise, "Q4": {"types": {"Q215380"}}}  # Q4: a musical group.
        with patch(f"{SERVICE}.UNIVERSE_LIMIT", 3):
            universes, stats = self.build(relations, franchises=info)
        # Q1 and Q2 share title 2 but stay apart: title 1 never sees title 3.
        self.assertEqual(sorted((data.wikidata_id, sorted(data.movie_ids)) for data in universes),
                         [("Q1", [1, 2]), ("Q2", [2, 3])])
        self.assertEqual((stats["franchises_over_limit"], stats["franchises_rejected_p31"]), (1, 1))

    def test_a_group_inside_a_bigger_one_is_not_stored(self):
        relations = Relations(chain={pair(1, 2), pair(2, 3)}, franchises={"Q1": {1, 3}})
        universes, stats = self.build(relations, franchises={"Q1": {"types": {"Q196600"}}})
        self.assertEqual([data.movie_ids for data in universes], [frozenset({1, 2, 3})])
        self.assertEqual(stats["groups_inside_others"], 1)

    def test_matching_by_qid_then_by_similar_titles(self):
        stored = [
            StoredUniverse(10, "Q1", frozenset({1, 2}), False),
            StoredUniverse(11, None, frozenset({3, 4, 5}), False),
            StoredUniverse(12, None, frozenset({7, 8}), True),
        ]
        universes = [
            UniverseData(frozenset({1, 2, 9}), wikidata_id="Q1"),
            UniverseData(frozenset({3, 4, 5, 6})),  # 3/4 alike: the same universe, grown.
            UniverseData(frozenset({7, 20, 21})),  # 1/4 alike: a new one.
            UniverseData(frozenset({7, 8})),  # A hidden or manual one: matched, then left alone by the command.
        ]
        matched = match_stored(universes, stored)
        self.assertEqual({index: universe.pk for index, universe in matched.items()}, {0: 10, 1: 11, 3: 12})


class SaveTests(CleanCacheTestCase):
    def setUp(self):
        super().setUp()
        self.movies = [Movie.objects.create(name=f"T{n}", year=2000 + n) for n in range(4)]
        self.pks = [movie.pk for movie in self.movies]

    def test_create_update_unchanged_and_staff_universes(self):
        data = UniverseData(frozenset(self.pks[:3]), wikidata_id="Q1", names={"en": "Franchise"})
        self.assertEqual(save_universe(data, None), "created")
        collection = Collection.objects.get()
        self.assertEqual((collection.kind, collection.source, collection.wikidata_id), ("universe", "wikidata", "Q1"))
        self.assertEqual(save_universe(data, collection.pk), "unchanged")
        self.assertEqual(save_universe(UniverseData(frozenset(self.pks[1:])), collection.pk), "updated")
        self.assertEqual(sorted(collection.parts.values_list("movie_id", flat=True)), self.pks[1:])
        self.assertEqual(list(collection.parts.order_by("position").values_list("movie_id", flat=True)), self.pks[1:])
        Collection.objects.filter(pk=collection.pk).update(source="manual")
        self.assertEqual(save_universe(data, collection.pk), "protected")
        self.assertEqual(sorted(collection.parts.values_list("movie_id", flat=True)), self.pks[1:])


class BlockTests(CleanCacheTestCase):
    def setUp(self):
        super().setUp()
        self.movies = [Movie.objects.create(name=f"Part {n}", year=2000 + n) for n in range(1, 4)]

    def test_a_small_universe_never_takes_the_place_of_the_series(self):
        first, second, third = self.movies
        tmdb = series(self.movies, tmdb=1)
        universe([first, second], qid="Q2020")  # Smaller than the series.
        self.assertEqual(collection_block(first, "en").collection, tmdb)
        Collection.objects.filter(pk=tmdb.pk).delete()
        wikidata = series([first, third], qid="Q5")
        universe([first, second], qid="Q5")  # The same QID in the other kind is allowed.
        self.assertEqual(collection_block(first, "en").collection, wikidata)
        Collection.objects.filter(pk=wikidata.pk).delete()
        self.assertIsNone(collection_block(first, "en"))

    def test_joins_universes_by_year_without_the_title_and_the_series(self):
        first, second, third = self.movies
        late = Movie.objects.create(name="Late", year=1990, tmdb_type="tv", tmdb_id=5)
        undated = Movie.objects.create(name="Undated")
        hidden = Movie.objects.create(name="Hidden", year=2001)
        universe([first, second, late])
        universe([first, third, undated, second], qid="Q9")
        universe([first, hidden], visible=False)
        universe([second, hidden])  # Not a universe of the first title.
        block = universe_block(first, "en", exclude=[third.pk])
        self.assertEqual([card.movie for card in block.cards], [late, second, undated])
        self.assertEqual([card.is_series for card in block.cards], [True, False, False])
        self.assertIsNone(universe_block(third, "en", exclude=[first.pk, second.pk, undated.pk]))

    def test_cards_after_twelve_wait_for_show_all(self):
        many = [Movie.objects.create(name=f"M{n}", year=1980 + n) for n in range(15)]
        universe(many)
        block = universe_block(many[0], "en")
        self.assertEqual((block.total, block.has_extra), (14, True))
        self.assertEqual([card.is_extra for card in block.cards].count(True), 2)

    def test_query_count_does_not_grow_with_the_universe(self):
        for size in (3, 33):
            movies = [Movie.objects.create(name=f"U{size}-{n}", year=1980 + n) for n in range(size)]
            universe(movies)
            cache.clear()
            with QueryBudget(2):
                block = universe_block(movies[0], "en")
                [card.display_title for card in block.cards]
            self.assertEqual(block.total, size - 1)


class PageTests(CleanCacheTestCase):
    def page(self, movie, language="ru"):
        return self.client.get(reverse("movies:detail", args=[movie.pk]), HTTP_ACCEPT_LANGUAGE=language)

    def test_both_blocks_and_show_all(self):
        film = Movie.objects.create(name="DBZ: Battle of Gods", year=2013, tmdb_type="movie", tmdb_id=1)
        sequel = Movie.objects.create(name="DBZ: Resurrection F", year=2015, tmdb_type="movie", tmdb_id=2)
        shows = [Movie.objects.create(name=f"Show {n}", year=1990 + n, tmdb_type="tv", tmdb_id=100 + n) for n in range(15)]
        series([film, sequel], tmdb=10)
        universe([film, sequel, *shows], qid="Q2020")
        response = self.page(film)
        content = response.content.decode()
        self.assertContains(response, "Другие части")
        self.assertContains(response, "Из той же вселенной")
        self.assertContains(response, "Показать все (15)")
        self.assertEqual(content.count("data-universe-extra hidden"), 3)
        self.assertContains(response, "title-universe.js")
        # The sequel is in "Other parts" only: once in the page, as a link.
        self.assertEqual(content.count(reverse("movies:detail", args=[sequel.pk]) + '"'), 1)
        universe_html = content[content.index("data-title-universe"):]
        self.assertEqual(universe_html.count("<span>Сериал</span>"), 15)
        self.assertEqual(len(re.findall(r'<img[^>]+loading="lazy"', universe_html)), 15)

    def test_small_universe_without_series_needs_no_script(self):
        show = Movie.objects.create(name="Show", year=2009, tmdb_type="tv", tmdb_id=1)
        film = Movie.objects.create(name="Film", year=2012, tmdb_type="movie", tmdb_id=2)
        universe([show, film])
        response = self.page(show)
        self.assertContains(response, "Из той же вселенной")
        self.assertContains(response, "title-collection.css")
        self.assertNotContains(response, "data-title-collection")
        self.assertNotContains(response, "Показать все")
        self.assertNotContains(response, "title-universe.js")
        self.assertNotContains(self.page(Movie.objects.create(name="Alone")), "data-title-universe")

    def test_page_query_count_is_the_same_for_universes_of_3_and_33(self):
        counts = []
        for size in (3, 33):
            movies = [Movie.objects.create(name=f"P{size}-{n}", year=1980 + n, tmdb_type="tv", tmdb_id=1000 * size + n)
                      for n in range(size)]
            series(movies[:2], tmdb=size)
            universe(movies, qid=f"Q{size}")
            cache.clear()
            with QueryBudget(100) as budget:
                response = self.page(movies[0])
            self.assertContains(response, "data-title-universe")
            self.assertContains(response, "data-title-collection")
            counts.append(budget.count)
        self.assertEqual(counts[0], counts[1])


class UniverseSession(FakeSession):
    """FakeSession plus the two queries of fill_universes."""

    def sparql(self, query):
        values = re.findall(r"wd:(Q\d+)", query)
        uri = lambda qid: {"type": "uri", "value": f"http://www.wikidata.org/entity/{qid}"}  # noqa: E731
        literal = lambda value: {"type": "literal", "value": str(value)}  # noqa: E731
        if "#rafs:universe" in query:
            return [{"item": uri(qid), "prop": literal(prop), "target": uri(target)}
                    for qid in values for prop, target in self.world.relations.get(qid, [])]
        if "#rafs:franchises" in query:
            rows = []
            for qid in values:
                info = self.world.franchises.get(qid)
                if info:
                    row = {"franchise": uri(qid),
                           "types": literal(" ".join(f"http://www.wikidata.org/entity/{t}" for t in info["types"]))}
                    row.update({language: literal(name) for language, name in info.get("names", {}).items()})
                    rows.append(row)
            return rows
        return super().sparql(query)


class FillUniversesTests(FillCollectionsTestCase):
    def setUp(self):
        super().setUp()
        self.session = UniverseSession(self.world)
        japan, usa = Country.objects.create(wikidata_id="Q17"), Country.objects.create(wikidata_id="Q30")
        self.gt = self.movie("Dragon Ball GT", "Q735669", year=1996, tmdb_type="tv", tmdb_id=888)
        self.kai = self.movie("Dragon Ball Kai", "Q704651", year=2009, tmdb_type="tv", tmdb_id=61709)
        self.super = self.movie("Dragon Ball Super", "Q19839121", year=2015, tmdb_type="tv", tmdb_id=62715)
        self.film = self.movie("Dragon Ball: Curse of the Blood Rubies", "Q1", year=1986)
        self.remake = self.movie("Dragonball Evolution", "Q2", year=2009)
        self.daima = self.movie("Dragon Ball Daima", "Q123022503", year=2024)  # No countries: kept.
        self.naruto = self.movie("Naruto", "Q3", year=2002)
        self.boruto = self.movie("Boruto", "Q4", year=2017)
        for movie in (self.gt, self.kai, self.super, self.film):
            movie.countries.add(japan)
        self.remake.countries.add(usa)
        self.world.relations = {
            "Q735669": [("P156", "Q704651"), ("P8345", "Q2020")],
            "Q704651": [("P156", "Q19839121"), ("P8345", "Q2020")],
            "Q19839121": [("P4969", "Q123022503"), ("P8345", "Q2020")],
            "Q1": [("P8345", "Q2020")],
            "Q2": [("P144", "Q735669")],  # A foreign adaptation: dropped.
            "Q3": [("P8345", "Q900"), ("P8345", "Q901")],
            "Q4": [("P8345", "Q900"), ("P8345", "Q901"), ("P155", "Q404")],  # Q404 is not ours.
        }
        self.world.franchises = {
            "Q2020": {"types": ["Q196600"], "names": {"en": "Dragon Ball", "ru": "Жемчуг дракона"}},
            "Q900": {"types": ["Q18591554"], "names": {"en": "Naruto"}},
            "Q901": {"types": ["Q215380"], "names": {"en": "A band"}},
        }

    def fill_universes(self, *args):
        out = StringIO()
        call_command("fill_universes", "--state-dir", str(self.directory / "state"), *args, stdout=out)
        return out.getvalue()

    def members(self, collection):
        return set(collection.parts.values_list("movie_id", flat=True))

    def universes(self):
        return Collection.objects.filter(kind=CollectionKind.UNIVERSE)

    def test_fills_universes_and_reports(self):
        out = self.fill_universes()
        linked = self.universes().get(wikidata_id__isnull=True)
        self.assertEqual(self.members(linked), {self.gt.pk, self.kai.pk, self.super.pk, self.daima.pk})
        # Named for the admin after its most popular title (all equal here: the first one).
        self.assertEqual(linked.safe_translation_getter("name", language_code="en"), "Dragon Ball GT")
        franchise = self.universes().get(wikidata_id="Q2020")
        self.assertEqual(self.members(franchise), {self.gt.pk, self.kai.pk, self.super.pk, self.film.pk})
        self.assertEqual(franchise.safe_translation_getter("name", language_code="ru"), "Жемчуг дракона")
        self.assertEqual(self.members(self.universes().get(wikidata_id="Q900")), {self.naruto.pk, self.boruto.pk})
        self.assertEqual(self.universes().count(), 3)
        for line in ("вселенных создано: 3", "тайтлов во вселенных: 7", "отброшено фильтром стран (нет общей страны): 1",
                     "франшиз отброшено проверкой P31: 1", "франшиз отброшено по лимиту 40: 0",
                     "компонент > 40 урезано до соседей P155/P156: 0"):
            self.assertIn(line, out)
        block = universe_block(self.film, "en")
        self.assertEqual([card.movie for card in block.cards], [self.gt, self.kai, self.super])

    def test_call_command_ends_with_one_json_line_for_a_scheduler(self):
        out = self.fill_universes()
        summary = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((summary["status"], summary["dry_run"], summary["universes_created"]), ("done", False, 3))
        self.assertIn("network_requests", summary)

    def test_a_busy_state_directory_is_a_command_error(self):
        with run_lock(self.directory / "state"), self.assertRaisesMessage(CommandError, "уже запущен"):
            self.fill_universes()
        self.assertFalse(self.universes().exists())

    def test_dry_run_writes_nothing_and_a_rerun_is_answered_from_the_cache(self):
        out = self.fill_universes("--dry-run")
        self.assertIn("вселенных было бы создано: 3", out)
        self.assertFalse(self.universes().exists())
        requests = len(self.session.calls)
        self.fill_universes()
        out = self.fill_universes()
        self.assertEqual(len(self.session.calls), requests)
        self.assertIn("вселенных без изменений: 3", out)

    def test_staff_universes_are_left_alone(self):
        self.fill_universes()
        franchise = self.universes().get(wikidata_id="Q2020")
        franchise.is_visible = False
        franchise.save()
        linked = self.universes().get(wikidata_id__isnull=True)
        Collection.objects.filter(pk=linked.pk).update(source="manual")
        linked.parts.filter(movie=self.daima).delete()  # Staff removed a wrong title.
        jojo = universe([self.movie("JoJo", "Q28930028", year=2012), self.movie("Phantom Blood", "Q17151916", year=2007)],
                        source="manual")
        self.world.relations["Q2"].append(("P8345", "Q2020"))  # Wikidata adds a title to the franchise.
        out = self.fill_universes("--max-age-days", "0")
        self.assertIn("вселенных не тронуто (ручные или скрытые): 2", out)
        self.assertNotIn(self.remake.pk, self.members(franchise))
        self.assertFalse(Collection.objects.get(pk=franchise.pk).is_visible)
        self.assertNotIn(self.daima.pk, self.members(linked))
        self.assertTrue(Collection.objects.filter(pk=jojo.pk).exists())
        self.assertEqual(self.universes().count(), 4)  # No copies of the protected ones.

    def test_universes_that_disappear_are_deleted(self):
        self.fill_universes()
        self.world.relations["Q3"] = self.world.relations["Q4"] = []
        out = self.fill_universes("--max-age-days", "0")
        self.assertIn("устаревших вселенных удалено: 1", out)
        self.assertFalse(self.universes().filter(wikidata_id="Q900").exists())

    def test_mass_deletion_is_held_back(self):
        stale = [Collection(kind=CollectionKind.UNIVERSE, source="wikidata") for _ in range(60)]
        Collection.objects.bulk_create(stale)
        out = self.fill_universes()
        self.assertIn("удалений отложено (защита от массового удаления): 60", out)
        self.assertEqual(self.universes().count(), 63)
        out = self.fill_universes("--allow-mass-delete")
        self.assertIn("устаревших вселенных удалено: 60", out)

    def test_series_are_never_read_or_changed(self):
        dragon_ball = series([self.film, self.naruto], qid="Q2020")  # The same QID as the franchise.
        tmdb = series([self.gt, self.kai], tmdb=5)
        self.fill_universes()
        self.fill_universes()
        self.assertEqual(self.members(dragon_ball), {self.film.pk, self.naruto.pk})
        self.assertEqual(self.members(tmdb), {self.gt.pk, self.kai.pk})
        self.assertEqual(Collection.objects.filter(kind=CollectionKind.SERIES).count(), 2)
        self.assertEqual(self.universes().filter(wikidata_id="Q2020").count(), 1)
        self.assertEqual(collection_block(self.film, "en").collection, dragon_ball)


class FillCollectionsKeepsUniversesTests(FillCollectionsTestCase):
    def test_fill_collections_does_not_touch_universes(self):
        first = self.movie("Hawaiian Vacation", "Q2457085", year=2011)
        second = self.movie("Partysaurus Rex", "Q2252704", year=2012)
        other = self.movie("Other", "Q5", year=2000)
        same_qid = universe([first, other], qid="Q15271001")
        named(same_qid, en="Staff name")
        self.world.titles = {
            "Q2457085": {"movie": 77887, "series": [("Q15271001", "1")]},
            "Q2252704": {"movie": 130925, "series": [("Q15271001", "3")]},
        }
        self.world.movies = {77887: {"id": 77887}, 130925: {"id": 130925}}
        self.world.series = {"Q15271001": {"types": ["Q56884562"], "names": {"en": "Toy Story Toons"}}}
        self.world.members = {"Q15271001": [
            {"qid": "Q2457085", "ordinal": "1", "types": ["Q17517379"], "date": "2011-06-24"},
            {"qid": "Q2252704", "ordinal": "3", "types": ["Q17517379"], "date": "2012-06-14"},
        ]}
        for _run in range(2):
            self.fill()
        toons = Collection.objects.get(kind=CollectionKind.SERIES, wikidata_id="Q15271001")
        self.assertEqual(set(toons.parts.values_list("movie_id", flat=True)), {first.pk, second.pk})
        same_qid = Collection.objects.get(pk=same_qid.pk)
        self.assertEqual((same_qid.kind, same_qid.wikidata_id), ("universe", "Q15271001"))
        self.assertEqual(set(same_qid.parts.values_list("movie_id", flat=True)), {first.pk, other.pk})
        self.assertEqual(same_qid.safe_translation_getter("name", language_code="en"), "Staff name")
        self.assertIsNone(same_qid.fetched_at)
        self.assertEqual(collection_block(first, "en").collection, toons)
