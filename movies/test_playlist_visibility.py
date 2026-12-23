"""One visibility rule for playlists: a public playlist is visible only while its owner's account is live.

The search already hides playlists of deleted or deactivated accounts; the playlist page, the API,
saving and the libraries of people who saved such a playlist must follow the same rule.
Run with:
    python manage.py test movies.test_playlist_visibility
"""
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from movies.models import Movie, Playlist, PlaylistItem, SavedPlaylist
from movies.services.search_index import searchable_playlists


class PlaylistOfGoneOwnerTests(TestCase):
    longMessage = False

    def setUp(self):
        self.owner = User.objects.create_user(username="gone_owner", email="gone@rafs.test")
        self.fan = User.objects.create_user(username="kino_fan", email="fan@rafs.test")
        self.playlist = Playlist.objects.create(owner=self.owner, name="Carrey marathon", is_public=True)
        self.movie = Movie.objects.create(name="The Mask")
        PlaylistItem.objects.create(playlist=self.playlist, movie=self.movie, position=1)
        SavedPlaylist.objects.create(user=self.fan, playlist=self.playlist)
        self.api = APIClient()
        self.api.force_authenticate(user=self.fan)
        self.client.force_login(self.fan)

    def urls(self):
        pl = self.playlist.external_id
        return {
            "page": reverse("movies:playlist", args=[pl]),
            "api": reverse("movies:playlist_api", args=[pl]),
            "item": reverse("movies:playlist_item_api", args=[pl, self.movie.pk]),
            "save": reverse("movies:playlist_save_api", args=[pl]),
        }

    def gone_owners(self):
        """Both ways an account stops being live: soft deletion (admin) and deactivation."""
        yield "deleted", lambda user: user.delete()
        yield "deactivated", lambda user: User.objects.filter(pk=user.pk).update(is_active=False)

    def test_live_owner_playlist_is_visible(self):
        urls = self.urls()
        self.assertEqual(self.client.get(urls["page"]).status_code, 200)
        self.assertEqual(self.api.get(urls["api"]).status_code, 200)
        self.assertEqual(self.api.get(urls["item"]).status_code, 200)
        self.assertEqual(self.client_class().get(urls["page"]).status_code, 200,
                         "A guest sees a public playlist of a live account.")
        library = self.api.get(reverse("movies:library_api")).json()
        self.assertEqual([row["id"] for row in library["results"]], [self.playlist.external_id])

    def test_page_and_api_are_404_for_everyone(self):
        for label, make_gone in self.gone_owners():
            with self.subTest(label):
                make_gone(self.owner)
                urls = self.urls()
                guest = self.client_class()
                for name, response in [
                    ("page (guest)", guest.get(urls["page"])),
                    ("page (signed in)", self.client.get(urls["page"])),
                    ("API", self.api.get(urls["api"])),
                    ("item API", self.api.get(urls["item"])),
                    ("save", self.api.put(urls["save"])),
                ]:
                    self.assertEqual(response.status_code, 404,
                                     f"{label} owner, {name}: expected 404, got {response.status_code}.")
                User.objects.filter(pk=self.owner.pk).update(is_deleted=False, is_active=True)

    def test_playlist_leaves_libraries_of_people_who_saved_it(self):
        for label, make_gone in self.gone_owners():
            with self.subTest(label):
                make_gone(self.owner)
                library = self.api.get(reverse("movies:library_api")).json()
                self.assertEqual(library["results"], [], f"{label} owner: the library API still lists the playlist.")
                page = self.client.get(reverse("movies:library"))
                self.assertNotContains(page, self.playlist.name,
                                       msg_prefix=f"{label} owner: the library page still shows the playlist.")
                profile = self.client.get(reverse("profile", args=[self.fan.username]))
                self.assertNotIn(self.playlist.external_id, [card.external_id for card in profile.context["playlist_cards"]],
                                 f"{label} owner: the saver's own profile still shows the playlist.")
                self.assertTrue(SavedPlaylist.objects.filter(user=self.fan, playlist=self.playlist).exists(),
                                "Hidden, not deleted: the save comes back if the account is restored.")
                User.objects.filter(pk=self.owner.pk).update(is_deleted=False, is_active=True)

    def test_unsave_still_works(self):
        self.owner.delete()
        response = self.api.delete(self.urls()["save"])
        self.assertEqual(response.status_code, 204)
        self.assertFalse(SavedPlaylist.objects.filter(user=self.fan).exists())

    def test_owner_still_sees_own_private_playlist(self):
        private = Playlist.objects.create(owner=self.fan, name="Draft", is_public=False)
        url = reverse("movies:playlist", args=[private.external_id])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client_class().get(url).status_code, 404)

    def test_search_uses_the_same_rule(self):
        self.assertIn(self.playlist, searchable_playlists())
        self.owner.delete()
        self.assertNotIn(self.playlist, searchable_playlists())
