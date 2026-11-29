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
        return {playlist.pk: playlist for playlist in self.client.get(self.url).context["playlists"]}

    def test_someone_elses_profile_marks_saved_and_unsaved_playlists(self):
        self.client.force_login(self.viewer)
        playlists = self.playlists()
        self.assertIs(playlists[self.saved.pk].is_saved, True)
        self.assertIs(playlists[self.unsaved.pk].is_saved, False)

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

    def bookmarks(self):
        html = self.client.get(self.url).content.decode()
        return html.count("data-playlist-bookmark"), html

    def test_someone_elses_profile_has_a_bookmark_per_playlist_with_its_state(self):
        self.client.force_login(self.viewer)
        count, html = self.bookmarks()
        self.assertEqual(count, 2)
        save_url = reverse("movies:playlist_save_api", kwargs={"pl_external_id": self.saved.external_id})
        saved_button = html[html.index(f'data-save-url="{save_url}"'):]
        self.assertIn('aria-pressed="true"', saved_button[:300])
        unsave_url = reverse("movies:playlist_save_api", kwargs={"pl_external_id": self.unsaved.external_id})
        unsaved_button = html[html.index(f'data-save-url="{unsave_url}"'):]
        self.assertIn('aria-pressed="false"', unsaved_button[:300])
        self.assertIn("movies/js/playlist-bookmarks.js", html)

    def test_own_profile_and_guests_have_no_bookmarks(self):
        count, html = self.bookmarks()
        self.assertEqual(count, 0)
        self.assertNotIn("playlist-bookmarks.js", html)
        self.client.force_login(self.owner)
        count, html = self.bookmarks()
        self.assertEqual(count, 0)
        self.assertNotIn("playlist-bookmarks.js", html)
