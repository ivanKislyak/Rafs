from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import User
from movies.models import Movie, Playlist, PlaylistItem, SavedPlaylist


class ProfilePlaylistSavedStateTests(TestCase):
    def setUp(self):
        # django-parler caches translations in the default cache, which outlives each test.
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(username="curator", email="curator@example.com")
        self.viewer = User.objects.create_user(username="visitor", email="visitor@example.com")
        self.saved = Playlist.objects.create(owner=self.owner, name="Saved one", is_public=True)
        self.unsaved = Playlist.objects.create(owner=self.owner, name="Not saved", is_public=True)
        SavedPlaylist.objects.create(user=self.viewer, playlist=self.saved)
        self.url = reverse("profile", args=[self.owner.username])

    def playlists(self):
        return {card.external_id: card for card in self.client.get(self.url).context["playlist_cards"]}

    def test_someone_elses_profile_marks_saved_and_unsaved_playlists(self):
        self.client.force_login(self.viewer)
        playlists = self.playlists()
        self.assertIs(playlists[self.saved.external_id].is_saved, True)
        self.assertIs(playlists[self.unsaved.external_id].is_saved, False)

    def test_another_viewers_saves_do_not_count(self):
        stranger = User.objects.create_user(username="stranger", email="stranger@example.com")
        self.client.force_login(stranger)
        self.assertEqual({p.is_saved for p in self.playlists().values()}, {False})

    def test_own_profile_and_guests_get_false(self):
        self.assertEqual({p.is_saved for p in self.playlists().values()}, {False})
        self.client.force_login(self.owner)
        self.assertEqual({p.is_saved for p in self.playlists().values()}, {False})

    def test_query_count_does_not_depend_on_the_number_of_playlists(self):
        self.client.force_login(self.viewer)

        def count_queries():
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
            return len(queries)

        movie = Movie.objects.create(name="Cover movie", year=2024)
        PlaylistItem.objects.create(playlist=self.saved, movie=movie, position=0)
        with_two = count_queries()
        for index in range(4):
            playlist = Playlist.objects.create(owner=self.owner, name=f"Extra {index}", is_public=True)
            PlaylistItem.objects.create(playlist=playlist, movie=movie, position=0)
            if index % 2:
                SavedPlaylist.objects.create(user=self.viewer, playlist=playlist)
        self.assertEqual(len(self.playlists()), 6)
        self.assertEqual(count_queries(), with_two)


class ProfilePlaylistBookmarkMarkupTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.owner = User.objects.create_user(username="curator", email="curator@example.com")
        self.viewer = User.objects.create_user(username="visitor", email="visitor@example.com")
        self.saved = Playlist.objects.create(owner=self.owner, name="Saved one", is_public=True)
        self.unsaved = Playlist.objects.create(owner=self.owner, name="Not saved", is_public=True)
        SavedPlaylist.objects.create(user=self.viewer, playlist=self.saved)
        self.url = reverse("profile", args=[self.owner.username])

    def page(self):
        return self.client.get(self.url).content.decode()

    def button_for(self, html, playlist):
        url = reverse("movies:playlist_save_api", kwargs={"pl_external_id": playlist.external_id})
        return html[html.index(f'data-save-url="{url}"'):][:400]

    def test_someone_elses_profile_has_a_bookmark_per_playlist_with_its_state(self):
        self.client.force_login(self.viewer)
        html = self.page()
        self.assertEqual(html.count("data-playlist-bookmark"), 2)
        self.assertIn('aria-pressed="true"', self.button_for(html, self.saved))
        self.assertIn('aria-pressed="false"', self.button_for(html, self.unsaved))
        self.assertIn("accounts/js/profile-playlist-list.js", html)
        self.assertNotIn("data-filter=", html, "Filters are for the own profile only.")
        self.assertNotIn("profile-playlist-author", html, "Every card here is the profile owner's own.")

    def test_own_profile_lists_saved_playlists_with_author_and_bookmark(self):
        other = User.objects.create_user(username="kinofan", email="kinofan@example.com")
        theirs = Playlist.objects.create(owner=other, name="Their horror", is_public=True)
        SavedPlaylist.objects.create(user=self.owner, playlist=theirs)
        self.client.force_login(self.owner)
        html = self.page()
        self.assertEqual(html.count("data-playlist-bookmark"), 1, "Own playlists have no bookmark, the saved one has.")
        self.assertIn('aria-pressed="true"', self.button_for(html, theirs))
        self.assertIn(f'href="{reverse("profile", args=["kinofan"])}"', html)
        self.assertEqual(html.count('data-source="saved"'), 1)
        self.assertIn('data-filter="saved"', html)
        self.assertNotIn(reverse("movies:library"), html, "The Library page is no longer linked.")

    def test_guest_bookmark_goes_to_login_and_back(self):
        html = self.page()
        self.assertEqual(html.count("data-playlist-bookmark"), 0)
        login = f'{reverse("login")}?next=/%40curator/'
        self.assertEqual(html.count(f'href="{login}"'), 2, "Each card has a bookmark link to sign in and come back.")
        self.assertNotIn("profile-playlist-list.js", html)
