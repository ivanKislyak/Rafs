"""Profiles and playlists in search: sitemap.xml lists exactly the pages without noindex."""

from unittest.mock import patch
from urllib.parse import urlsplit
from xml.etree import ElementTree

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from core.perf import QueryBudget
from core.seo import PUBLIC_ORIGIN
from core.test_seo import LANGUAGES, PageHTML
from movies.models import Movie, Playlist, PlaylistItem, Review

NOINDEX = ["noindex, follow"]


class IndexingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.movie = Movie.objects.create(name="Film", year=2000)

    def user(self, username: str, **fields) -> User:
        return User.objects.create_user(username=username, email=f"{len(username)}-{User.objects.count()}@example.com", **fields)

    def review(self, user: User, text: str = "Good") -> Review:
        return Review.objects.create(user=user, movie=self.movie, text=text, rating=8)

    def playlist(self, owner: User, public: bool = True, titles: bool = True) -> Playlist:
        playlist = Playlist.objects.create(owner=owner, name="Best", is_public=public)
        if titles:
            PlaylistItem.objects.create(playlist=playlist, movie=self.movie)
        return playlist

    def section(self, name: str) -> list[str]:
        response = self.client.get(reverse("sitemap-section", args=[name]), HTTP_HOST="localhost")
        self.assertEqual(response.status_code, 200)
        return [node.text for node in ElementTree.fromstring(response.content).iter(
            "{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]

    def page(self, url: str, language: str = "en") -> PageHTML:
        response = self.client.get(url, HTTP_ACCEPT_LANGUAGE=language)
        self.assertEqual(response.status_code, 200)
        return PageHTML(response.content.decode())

    def profile(self, user: User, language: str = "en") -> PageHTML:
        return self.page(reverse("profile", args=[user.username]), language)

    def test_profiles_with_a_text_review_or_a_public_playlist_only(self):
        writer, curator = self.user("writer"), self.user("куратор")
        rater, hidden, empty = self.user("rater"), self.user("hidden"), self.user("empty")
        self.review(writer)
        self.playlist(curator)
        self.review(rater, text="")
        self.playlist(hidden, public=False)
        locations = self.section("profiles")
        self.assertEqual(locations, [PUBLIC_ORIGIN + reverse("profile", args=[name]) for name in ("writer", "куратор")])
        for user in (writer, curator, rater, hidden, empty):
            with self.subTest(user=user.username):
                page = self.profile(user)
                self.assertEqual(page.canonical[0] in locations, user in (writer, curator))
                self.assertEqual(page.values("name", "robots"), [] if user in (writer, curator) else NOINDEX)

    def test_deleted_and_deactivated_accounts_leave_with_their_playlists(self):
        deleted, inactive = self.user("deleted"), self.user("inactive")
        for user in (deleted, inactive):
            self.review(user)
            self.playlist(user)
        self.assertEqual((len(self.section("profiles")), len(self.section("playlists"))), (2, 2))
        deleted.delete()
        User.objects.filter(pk=inactive.pk).update(is_active=False)
        self.assertEqual((self.section("profiles"), self.section("playlists")), ([], []))

    def test_public_playlists_with_titles_only(self):
        owner = self.user("owner")
        full, empty = self.playlist(owner), self.playlist(owner, titles=False)
        private = self.playlist(owner, public=False)
        url = reverse("movies:playlist", args=[full.external_id])
        self.assertEqual(self.section("playlists"), [PUBLIC_ORIGIN + url])
        self.assertEqual(self.page(url).values("name", "robots"), [])
        self.assertEqual(self.page(reverse("movies:playlist", args=[empty.external_id])).values("name", "robots"), NOINDEX)
        private_url = reverse("movies:playlist", args=[private.external_id])
        self.assertEqual(self.client.get(private_url).status_code, 404)
        self.client.force_login(owner)
        self.assertEqual(self.page(private_url).values("name", "robots"), NOINDEX)
        full.is_public = False  # made private: out of the sitemap at once
        full.save()
        self.assertEqual(self.section("playlists"), [])

    def test_the_index_lists_both_sections_and_counts_them_in_one_query(self):
        for number in range(3):
            self.review(self.user(f"writer{number}"))
        cache.set("sitemap:people:v1", [])
        with QueryBudget(1):
            html = self.client.get(reverse("sitemap")).content.decode()
        for section in ("profiles", "playlists"):
            self.assertIn(f"<loc>{PUBLIC_ORIGIN}/sitemap-{section}.xml</loc>", html)

    def test_long_sections_are_split_into_pages(self):
        for number in range(3):
            self.review(self.user(f"writer{number}"))
        with patch("core.sitemaps.ProfileSitemap.limit", 2):
            html = self.client.get(reverse("sitemap")).content.decode()
            self.assertIn("/sitemap-profiles.xml?p=2<", html)
            self.assertNotIn("/sitemap-profiles.xml?p=3<", html)
            second = self.client.get("/sitemap-profiles.xml?p=2").content.decode()
        self.assertIn("/@writer2/", second)

    def test_profile_description_counts_public_things_only(self):
        user = self.user("ivan")
        user.name = 'Ivan <b>"K"</b>'
        user.save()
        self.review(user)
        for public in (True, True, False):
            self.playlist(user, public=public)
        page = self.profile(user)
        self.assertEqual(page.values("name", "description"), [
            'Ivan <b>"K"</b> (@ivan) on RAFS: 1 review, 2 public playlists. '
            "Ratings and reviews of films, series and anime."])
        self.assertEqual(page.values("property", "og:description"), page.values("name", "description"))
        self.assertEqual(page.values("property", "og:title"), [page.title])
        self.assertIn("1 рецензия, 2 публичных плейлиста", self.profile(user, "ru").values("name", "description")[0])
        for viewer in (None, user):
            if viewer:
                self.client.force_login(viewer)
            texts = {self.profile(user, language).values("name", "description")[0] for language in LANGUAGES}
            self.assertEqual(len(texts), len(LANGUAGES))
            self.assertFalse([text for text in texts if "3" in text])

    def test_empty_profile_has_a_description_without_numbers(self):
        self.assertEqual(self.profile(self.user("newbie")).values("name", "description"),
                         ["@newbie on RAFS, a site for ratings and reviews of films, series and anime."])

    def test_sitemap_pages_are_allowed_by_robots_txt(self):
        self.playlist(self.user("owner"))
        disallowed = [line.split(": ")[1] for line in self.client.get(reverse("robots")).content.decode().splitlines()
                      if line.startswith("Disallow: ")]
        for location in self.section("profiles") + self.section("playlists"):
            self.assertFalse([rule for rule in disallowed if urlsplit(location).path.startswith(rule)])
