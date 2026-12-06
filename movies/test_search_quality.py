"""The 47 queries of the search diagnostics, as regression tests on PostgreSQL.

movies/test_data/search_quality.json is a slice of the real catalogue: for every
query, the titles, people and studios that came out on top before and after the
search rework, plus the expected answers. The combined score of a row does not
depend on the other rows (ts_rank uses no corpus statistics, trigram similarity
compares the query with one title), so the order inside this slice is the order the
full catalogue gives for these records.

People and studios take their popularity from the file: in production it is the
sum over all their titles, and the slice holds only a few of those titles.

Users, playlists and reviews are synthetic: no user data in the repository.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from unittest import expectedFailure, skipUnless

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User
from core.perf import QueryBudget
from movies.models import GlobalSearchIndex, Movie, Playlist, Review
from movies.movie_models import Person, Studio
from movies.services import search_index

DATA_FILE = Path(__file__).parent / "test_data" / "search_quality.json"
ROLES = ("director", "actors", "screenwriter", "producer", "composer")


@dataclass(frozen=True)
class Case:
    query: str
    # (type, key) pairs, any of which must be within the first `top` results.
    # Catalogue keys are Wikidata IDs; synthetic objects use their name.
    expected: tuple[tuple[str, str], ...]
    top: int


def load_catalogue() -> dict[tuple[str, str], int]:
    """Create the slice of the catalogue; returns (type, key) -> pk."""
    data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    keys: dict[tuple[str, str], int] = {}
    popularity: dict[tuple[str, str], float] = {}
    for kind, model in (("person", Person), ("studio", Studio)):
        for row in data["people" if kind == "person" else "studios"]:
            names = row["names"]
            first_language = "en" if "en" in names else next(iter(names))
            instance = model.objects.create(
                wikidata_id=row["key"], _current_language=first_language, name=names[first_language],
            )
            for language, name in names.items():
                if language != first_language:
                    instance.set_current_language(language)
                    instance.name = name
                    instance.save()
            keys[(kind, row["key"])] = instance.pk
            popularity[(kind, row["key"])] = row["popularity"]
    for row in data["movies"]:
        movie = Movie.objects.create(
            wikidata_id=None if row["key"].startswith("pk") else row["key"],
            name=row["name"], year=row["year"], tmdb_popularity=row["popularity"],
        )
        for language, (name, description) in row["translations"].items():
            movie.set_current_language(language)
            movie.wikidata_name = name or ""
            movie.wikidata_description = description or ""
            movie.save()
        for role in ROLES:
            getattr(movie, role).set(keys[("person", key)] for key in row.get(role, ()))
        movie.studio.set(keys[("studio", key)] for key in row.get("studio", ()))
        keys[("movie", row["key"])] = movie.pk

    owner = User.objects.create_user(username="kislyak", email="kislyak@example.com")
    for username in ("kislyak2000", "kislyakov", "кислый", "кисель"):
        user = User.objects.create_user(username=username, email=f"{len(keys)}@example.com")
        keys[("user", username)] = user.pk
    keys[("user", "kislyak")] = owner.pk
    for name in ("спасибо за детство", "Holy peak", "Лучшие фильмы"):
        playlist = Playlist.objects.create(owner=owner, name=name, is_public=True)
        keys[("playlist", name)] = playlist.pk
    # Reviews mention the queries in passing: they must not push the cards down.
    matrix = Movie.objects.get(pk=keys[("movie", "Q83495")])
    for username, text in (
        ("kislyak2000", "Интересный фильм, интересно было смотреть, интерстеллар лучше"),
        ("kislyakov", "Киану Ривз как всегда хорош, киану молодец"),
        ("кисель", "Кислый финал, но в целом неплохо"),
    ):
        Review.objects.create(user_id=keys[("user", username)], movie=matrix, rating=7, text=text)

    search_index.index_new_movies()
    search_index.index_new_reviews()
    search_index.index_new_users()
    search_index.index_new_persons()
    search_index.index_new_studios()
    search_index.index_new_playlists()
    for (kind, key), value in popularity.items():
        model = Person if kind == "person" else Studio
        GlobalSearchIndex.objects.filter(
            content_type=ContentType.objects.get_for_model(model), object_id=keys[(kind, key)],
        ).update(tmdb_popularity=value)
    return keys


MATRIX = ("movie", "Q83495")
INTERSTELLAR = ("movie", "Q13417189")
HARRY_POTTER = tuple(("movie", key) for key in (
    "Q102438", "Q102244", "Q102448", "Q102225", "Q102235", "Q161687", "Q161678", "Q232009",
))
DRAGON_BALL = tuple(("movie", key) for key in (
    "Q137883816", "Q19839121", "Q123022503", "Q704651", "Q1150595", "Q107656066", "Q48781975",
))
SPIDER_MAN = tuple(("movie", key) for key in (
    "Q484442", "Q190145", "Q182212", "Q569934", "Q113244935", "Q76448600", "Q29588607",
    "Q68934496", "Q23010088", "Q27985819", "Q2333456", "Q1157151",
))
SAW = tuple(("movie", key) for key in (
    "Q270410", "Q276392", "Q676284", "Q326319", "Q326177", "Q834327", "Q15712110", "Q115734942",
))
WALKING_DEAD = ("movie", "Q232737")
AVENGERS = tuple(("movie", key) for key in (
    "Q182218", "Q14171368", "Q23781155", "Q23780914",
))
WITCHER = tuple(("movie", key) for key in ("Q47500433", "Q1979337"))
POKEMON = tuple(("movie", key) for key in ("Q239937", "Q115733264", "Q2194608"))
DARK_KNIGHT = tuple(("movie", key) for key in ("Q163872", "Q194023", "Q189330"))
WARNER = tuple(("studio", key) for key in ("Q126399", "Q8016302", "Q13416804", "Q1156642"))

# "Ожидается" of the diagnostics table: N = 1 where it says "первым", 3 otherwise.
# For the rows marked "работает", N is the rank the expected result had before,
# so the test fails if it gets worse.
CASES = (
    Case("матрца", (MATRIX,), 1),
    Case("интерстелар", (INTERSTELLAR,), 1),
    Case("интерстеллер", (INTERSTELLAR,), 1),
    Case("breking bad", (("movie", "Q1079"),), 1),
    Case("гари потер", HARRY_POTTER, 3),
    Case("pokemn", POKEMON, 3),
    Case("инте", (INTERSTELLAR,), 1),
    Case("матр", (MATRIX,), 1),
    Case("dragon b", DRAGON_BALL, 3),
    Case("ходяч", (WALKING_DEAD,), 1),
    Case("spider m", SPIDER_MAN, 3),
    Case("пилы", SAW, 3),
    Case("ходячих мертвецов", (WALKING_DEAD,), 2),
    Case("мстителей", AVENGERS, 3),
    Case("ведьмака", WITCHER, 1),
    Case("gbkf", SAW, 3),
    Case("vfnhbwf", (MATRIX,), 3),
    Case("matrica", (MATRIX,), 3),
    Case("маска 1994", (("movie", "Q219421"),), 1),
    Case("the mask 1994", (("movie", "Q219421"),), 1),
    Case("человек паук 2002", (("movie", "Q484442"),), 1),
    Case("fight club", (("movie", "Q190050"),), 1),
    Case("бойцовский клуб", (("movie", "Q190050"),), 1),
    Case("1+1", (("movie", "Q595"),), 3),
    Case("человек паук", SPIDER_MAN, 1),
    Case("spiderman", SPIDER_MAN, 1),
    Case("темный рыцарь", DARK_KNIGHT, 1),
    Case("унесенные призраками", (("movie", "Q155653"),), 1),
    Case("amelie", (("movie", "Q484048"),), 1),
    Case("leon", (("movie", "Q484675"),), 3),
    Case("pokemon", POKEMON, 1),
    Case("відьмак", WITCHER, 3),
    Case("месники", AVENGERS, 3),
    Case("тарантино", (("person", "Q3772"),), 1),
    Case("tarantino", (("person", "Q3772"),), 1),
    Case("киану ривз", (("person", "Q43416"),), 3),
    Case("keanu", (("person", "Q43416"),), 1),
    Case("миядзаки", (("person", "Q55400"),), 3),
    Case("pixar", (("studio", "Q127552"),), 3),
    Case("гибли", (("studio", "Q182950"),), 3),
    Case("ghibli", (("studio", "Q182950"),), 3),
    Case("мосфильм", (("studio", "Q141336"),), 3),
    Case("warner", WARNER, 3),
    Case("детство", (("playlist", "спасибо за детство"),), 1),
    Case("holy", (("playlist", "Holy peak"),), 5),
    Case("kislyak", (("user", "kislyak"),), 1),
    Case("кислый", (("user", "кислый"),), 2),
)

# Queries that the reworked search still answers wrongly, with the reason.
EXPECTED_FAILURES = {
    # The film "Keanu" (2016) is titled exactly "keanu" and gets the exact-match
    # bonus; Keanu Reeves only matches the first word of his name. Making his
    # popularity outweigh that bonus breaks "1+1", "the mask 1994" and
    # "человек паук 2002", which need the bonus.
    "keanu": "exact title of an obscure film beats a famous person",
    # Studio Ghibli has no Russian name in the catalogue, and Cyrillic -> Latin
    # transliteration was left out of this change on purpose.
    "гибли": "needs transliteration",
}


@skipUnless(connection.vendor == "postgresql", "Search uses PostgreSQL full text and pg_trgm")
class SearchQualityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.keys = load_catalogue()
        cls.url = reverse("movies:search_results_api")

    def setUp(self):
        # The search API is throttled (60/min) through the default cache: start every
        # test with a fresh budget and leave none of it to the next test class.
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    def api_id(self, kind: str, key: str) -> object:
        pk = self.keys[(kind, key)]
        # The API shows playlists by external_id only.
        return Playlist.objects.get(pk=pk).external_id if kind == "playlist" else pk

    def top_results(self, query: str, count: int) -> list[tuple[str, object]]:
        response = self.client.get(self.url, {"query": query})
        self.assertEqual(response.status_code, 200)
        return [(row["type"], row["id"]) for row in response.json()["results"][:count] if row]

    def assert_in_top(self, case: Case) -> None:
        expected = {(kind, self.api_id(kind, key)) for kind, key in case.expected}
        found = self.top_results(case.query, case.top)
        self.assertTrue(
            expected & set(found),
            f"{case.query!r}: none of {sorted(expected)} in the top {case.top}: {found}",
        )

    def test_reviews_stay_below_the_cards_they_mention(self):
        for query in ("интерстеллар", "киану ривз"):
            with self.subTest(query=query):
                types = [kind for kind, _id in self.top_results(query, 25)]
                self.assertIn("review", types)
                self.assertNotEqual(types[0], "review")

    def test_documents_not_rebuilt_yet_are_still_found_by_full_text(self):
        # Right after migration 0061 every search_title is NULL until reindex_search runs.
        GlobalSearchIndex.objects.update(search_title=None)
        found = self.top_results("ходячие мертвецы", 3)
        self.assertIn(("movie", self.keys[("movie", "Q232737")]), found)
        self.assertEqual(self.top_results("матрца", 3), [], "Typo search needs search_title")

    def test_one_or_two_characters_use_the_prefix_without_trigrams(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url, {"query": "ма"})
        self.assertGreater(response.json()["count"], 0)
        sql = " ".join(query["sql"] for query in queries)
        self.assertNotIn("pg_trgm", sql)
        self.assertNotIn("WORD_SIMILARITY", sql.upper())
        self.assertIn("'ма:*'", sql)

    def test_query_count_does_not_grow_with_results(self):
        # count, page, then one prefetch per result type and its translations.
        for query in ("матрица", "warner", "инте", "киану ривз"):
            with self.subTest(query=query), QueryBudget(12):
                response = self.client.get(self.url, {"query": query})
                self.assertEqual(response.status_code, 200)


def _make_case_test(case: Case):
    def test(self: SearchQualityTests) -> None:
        self.assert_in_top(case)

    test.__doc__ = f"{case.query!r} -> {case.expected[0]} within the top {case.top}"
    return expectedFailure(test) if case.query in EXPECTED_FAILURES else test


for _index, _case in enumerate(CASES):
    _name = "".join(char if char.isalnum() else "_" for char in _case.query)
    setattr(SearchQualityTests, f"test_query_{_index:02d}_{_name}", _make_case_test(_case))
