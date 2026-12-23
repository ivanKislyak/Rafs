"""Person pages (/people/<id>/), the cast and crew block of a title page and people in search."""

import json
import re
from xml.etree import ElementTree

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from core.perf import QueryBudget
from movies.models import GlobalSearchIndex, Movie
from movies.movie_models import Person
from movies.serializers import SearchResultSerializer
from movies.services.people import CAST_PREVIEW, TITLES_PER_PAGE, indexable_person_ids, person_name

PHOTO = "https://image.tmdb.org/t/p/w185/portrait.jpg"


def make_person(qid: str, en: str = "", ru: str = "", **fields) -> Person:
    person = Person.objects.create(wikidata_id=qid, **fields)
    for code, name in (("en", en), ("ru", ru)):
        if name:
            person.set_current_language(code)
            person.name = name
            person.save()
    return person


def make_movie(name: str, rank: float | None = None, **fields) -> Movie:
    return Movie.objects.create(name=name, rank_score=rank, **fields)


class PeopleTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def page(self, person: Person, language: str = "en", **params):
        response = self.client.get(reverse("people:detail", args=[person.pk]), params, HTTP_ACCEPT_LANGUAGE=language)
        self.assertEqual(response.status_code, 200)
        return response, response.content.decode()


class PersonPageTests(PeopleTestCase):
    def setUp(self):
        super().setUp()
        self.person = make_person("Q1", en="Ridley Scott", ru="Ридли Скотт")
        self.alien = make_movie("Alien", 9.0, year=1979)
        self.gladiator = make_movie("Gladiator", 8.5, year=2000)
        self.unranked = make_movie("Unranked", None, year=2020)
        self.alien.director.add(self.person)
        self.alien.producer.add(self.person)  # two roles in one title: still one title
        self.gladiator.director.add(self.person)
        self.unranked.actors.add(self.person)

    def test_name_follows_the_site_language_with_english_then_any_as_fallback(self):
        _, russian = self.page(self.person, "ru")
        self.assertIn("<h1>Ридли Скотт</h1>", russian)
        self.assertIn("<title>Ридли Скотт", russian)
        only_german = make_person("Q2")
        only_german.set_current_language("de")
        only_german.name = "Nur Deutsch"
        only_german.save()
        make_movie("X").actors.add(only_german)
        _, english = self.page(only_german, "en")
        self.assertIn("<h1>Nur Deutsch</h1>", english)
        nameless = make_person("Q3")
        make_movie("Y").actors.add(nameless)
        self.assertEqual(person_name(Person.objects.prefetch_related("translations").get(pk=nameless.pk)), "Q3")

    def test_filmography_is_by_rank_score_with_titles_counted_once(self):
        response, html = self.page(self.person)
        self.assertEqual([movie.pk for movie in response.context["page_obj"]],
                         [self.alien.pk, self.gladiator.pk, self.unranked.pk])
        self.assertEqual(response.context["titles_total"], 3)
        self.assertIn("3 titles on RAFS", html)
        # Both roles under the card of the title where the person had two.
        alien_card = html[html.index('<h2 title="Alien">'):html.index('<h2 title="Gladiator">')]
        self.assertIn("<span>Directing</span>", alien_card)
        self.assertIn("<span>Producing</span>", alien_card)

    def test_role_tabs_filter_and_are_not_indexed(self):
        _, html = self.page(self.person)
        self.assertIn('href="?role=director"', html)
        self.assertIn('href="?role=actor"', html)
        response, html = self.page(self.person, role="director")
        self.assertEqual({movie.pk for movie in response.context["page_obj"]}, {self.alien.pk, self.gladiator.pk})
        self.assertIn('<meta name="robots" content="noindex, follow">', html)
        self.assertIn(f'rel="canonical" href="https://rafs.app/people/{self.person.pk}/?role=director"', html)
        # An unknown role is the plain page.
        response, html = self.page(self.person, role="stuntman")
        self.assertIsNone(response.context["role"])
        self.assertIn(f'rel="canonical" href="https://rafs.app/people/{self.person.pk}/"', html)

    def test_seo_title_description_canonical_and_json_ld(self):
        _, html = self.page(self.person)
        self.assertIn("<title>Ridley Scott – filmography · RAFS</title>", html)
        self.assertIn("Ridley Scott – filmography on RAFS: 3 titles, including Alien, Gladiator, Unranked.", html)
        self.assertIn(f'rel="canonical" href="https://rafs.app/people/{self.person.pk}/"', html)
        self.assertNotIn('name="robots"', html)
        blocks = [json.loads(block) for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
        data = next(block for block in blocks if block.get("@type") == "Person")
        self.assertEqual(data["@type"], "Person")
        self.assertEqual(data["name"], "Ridley Scott")
        self.assertIn("https://www.wikidata.org/wiki/Q1", data["sameAs"])

    def test_pagination_keeps_the_order_and_self_canonicalizes(self):
        for number in range(TITLES_PER_PAGE):
            make_movie(f"Extra {number}", 1.0 + number / 100).actors.add(self.person)
        response, html = self.page(self.person, page=2)
        self.assertEqual(response.context["page_obj"].number, 2)
        self.assertEqual(len(response.context["page_obj"]), 3)
        self.assertIn(f'rel="canonical" href="https://rafs.app/people/{self.person.pk}/?page=2"', html)
        self.assertIn('rel="prev"', html)

    def test_photo_goes_through_the_proxy_size_and_a_placeholder_otherwise(self):
        _, html = self.page(self.person)
        self.assertIn('class="person-photo person-photo-empty"', html)
        self.assertNotIn("<img class=\"person-photo\"", html)
        Person.objects.filter(pk=self.person.pk).update(photo_url=PHOTO, tmdb_id=578)
        _, html = self.page(self.person)
        self.assertIn('<img class="person-photo"', html)
        self.assertIn('src="https://image.tmdb.org/t/p/w185/portrait.jpg"', html)
        self.assertIn('href="https://www.themoviedb.org/person/578"', html)

    def test_missing_person_is_404(self):
        self.assertEqual(self.client.get(reverse("people:detail", args=[999999])).status_code, 404)

    def test_queries_do_not_grow_with_the_filmography(self):
        with QueryBudget(30) as small:
            self.page(self.person)
        for number in range(40):
            movie = make_movie(f"More {number}", 5.0)
            movie.actors.add(self.person)
            movie.composer.add(self.person)
        with QueryBudget(small.count):
            response, _ = self.page(self.person)
        self.assertEqual(response.context["titles_total"], 43)


class IndexingRuleTests(PeopleTestCase):
    def person_with(self, qid: str, titles: int, photo: bool = False) -> Person:
        person = make_person(qid, en=qid)
        if photo:
            Person.objects.filter(pk=person.pk).update(photo_url=PHOTO)
        for number in range(titles):
            make_movie(f"{qid} {number}").actors.add(person)
        return person

    def test_three_titles_or_two_with_a_photo_are_indexed_and_listed(self):
        one = self.person_with("Q11", 1, photo=True)
        two = self.person_with("Q12", 2)
        two_photo = self.person_with("Q13", 2, photo=True)
        three = self.person_with("Q14", 3)
        # A title in two roles counts once: the director-actor of two titles is "two".
        double = self.person_with("Q15", 2)
        for movie in double.acted_in_movies.all():
            movie.director.add(double)
        self.assertEqual(indexable_person_ids(), sorted([two_photo.pk, three.pk]))
        for person, indexed in ((one, False), (two, False), (two_photo, True), (three, True), (double, False)):
            with self.subTest(person=person.wikidata_id):
                _, html = self.page(person)
                self.assertEqual('<meta name="robots" content="noindex, follow">' not in html, indexed)

    def test_people_sitemap_lists_only_indexable_pages(self):
        listed = self.person_with("Q21", 3)
        hidden = self.person_with("Q22", 1)
        index = ElementTree.fromstring(self.client.get(reverse("sitemap"), HTTP_HOST="localhost").content)
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        self.assertIn("https://rafs.app/sitemap-people.xml", [node.text for node in index.findall("s:sitemap/s:loc", ns)])
        root = ElementTree.fromstring(self.client.get("/sitemap-people.xml", HTTP_HOST="localhost").content)
        locations = [node.text for node in root.findall("s:url/s:loc", ns)]
        self.assertEqual(locations, [f"https://rafs.app/people/{listed.pk}/"])
        self.assertNotIn(f"https://rafs.app/people/{hidden.pk}/", locations)


class TitleCreditsTests(PeopleTestCase):
    def setUp(self):
        super().setUp()
        self.movie = make_movie("Blade Runner", 8.0)
        self.director = make_person("Q100", en="Ridley Scott", ru="Ридли Скотт")
        self.movie.director.add(self.director)
        self.composer = make_person("Q101", en="Vangelis")
        self.movie.composer.add(self.composer)

    def detail(self, language: str = "en") -> str:
        response = self.client.get(reverse("movies:detail", args=[self.movie.pk]), HTTP_ACCEPT_LANGUAGE=language)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def add_cast(self, count: int, start: int = 0) -> list[Person]:
        people = [make_person(f"Q{2000 + start + number}", en=f"Actor {start + number:02d}") for number in range(count)]
        self.movie.actors.add(*people)
        return people

    def test_names_link_to_person_pages_in_the_site_language(self):
        html = self.detail("ru")
        self.assertIn(f'<a href="/people/{self.director.pk}/">Ридли Скотт</a>', html)
        self.assertIn(f'<a href="/people/{self.composer.pk}/">Vangelis</a>', html)
        with translation.override("ru"):
            self.assertIn(translation.gettext("Directed by"), html)

    def test_cast_shows_the_best_known_first_and_the_rest_folded(self):
        people = self.add_cast(CAST_PREVIEW + 3)
        content_type = ContentType.objects.get_for_model(Person)
        star = people[-1]
        GlobalSearchIndex.objects.create(content_type=content_type, object_id=star.pk, tmdb_popularity=99.0)
        html = self.detail()
        cast = html[html.index("<dt>Cast</dt>"):]
        preview, folded = cast.split('<details class="title-credits-more">', 1)
        self.assertLess(preview.index(star.translations.get().name), preview.index("Actor 00"))
        self.assertEqual(preview.count('href="/people/'), CAST_PREVIEW)
        self.assertEqual(folded.split("</details>")[0].count('href="/people/'), 3)
        self.assertIn(f"Show all {CAST_PREVIEW + 3}", folded)

    def test_one_hover_card_and_portraits_only_as_links_data(self):
        Person.objects.filter(pk=self.director.pk).update(photo_url=PHOTO)
        self.add_cast(CAST_PREVIEW + 3)
        with self.settings(TMDB_IMAGE_PROXY_PREFIX="/tmdb-media/"):
            html = self.detail()
        block = html[html.index('<section class="title-credits"'):]
        block = block[:block.index("</section>")]
        self.assertEqual(html.count('id="person-card"'), 1)
        self.assertNotIn("<img", block)  # the script loads a portrait on hover, not the page
        self.assertIn(
            f'<a href="/people/{self.director.pk}/" data-photo="/tmdb-media/w92/portrait.jpg">Ridley Scott</a>', block,
        )
        self.assertIn(f'<a href="/people/{self.composer.pk}/">Vangelis</a>', block)  # no photo, no attribute
        card = block[block.index('id="person-card"'):]
        self.assertIn('class="person-photo person-photo-empty"', card)  # the person page's placeholder
        self.assertIn("movies/js/person-card.js", html)

    def test_no_people_no_block(self):
        movie = make_movie("Nobody")
        html = self.client.get(reverse("movies:detail", args=[movie.pk])).content.decode()
        self.assertNotIn("title-credits", html)
        self.assertNotIn("person-card", html)

    def test_queries_do_not_grow_with_the_cast(self):
        self.add_cast(2)
        self.detail()  # warm the content type cache
        with QueryBudget(40) as small:
            self.detail()
        self.add_cast(40, start=10)
        for number in range(5):
            self.movie.producer.add(make_person(f"Q{3000 + number}", en=f"Producer {number}"))
        with QueryBudget(small.count):
            html = self.detail()
        self.assertEqual(html.count('href="/people/'), 2 + 2 + 40 + 5)


class SearchResultTests(PeopleTestCase):
    def test_a_person_result_links_to_the_page_and_shows_a_proxied_portrait(self):
        person = make_person("Q500", en="Sigourney Weaver", photo_url=PHOTO)
        document = GlobalSearchIndex.objects.create(
            content_type=ContentType.objects.get_for_model(Person), object_id=person.pk,
        )
        data = SearchResultSerializer(document).data
        self.assertEqual(data["url"], reverse("people:detail", args=[person.pk]))
        self.assertEqual(data["image"], PHOTO)  # tests run without the proxy prefix
        with self.settings(TMDB_IMAGE_PROXY_PREFIX="/tmdb-media/"):
            self.assertEqual(SearchResultSerializer(document).data["image"], "/tmdb-media/w185/portrait.jpg")
