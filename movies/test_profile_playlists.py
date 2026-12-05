import dataclasses
from datetime import timedelta

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User
from movies.models import KindChoice, Movie, Playlist, PlaylistItem, SavedPlaylist
from movies.services.profile_playlists import PlaylistCard, profile_playlists


class ProfilePlaylistsTests(TestCase):
    longMessage = False

    def setUp(self):
        self.ivan = User.objects.create_user(username="ivan", email="ivan@mail.test")
        self.kinofan = User.objects.create_user(username="kinofan", email="kinofan@mail.test")
        self.erkhan = User.objects.create_user(username="erkhan", email="erkhan@mail.test")
        self.m = [Movie.objects.create(name=f"Movie {i}") for i in range(5)]
        now = timezone.now()
        self.t = lambda minutes: now - timedelta(minutes=minutes)
        self.carrey = self.playlist(self.ivan, "Carrey marathon", True, [self.m[2], self.m[0]], 50)
        self.secret = self.playlist(self.ivan, "Secret list", False, [self.m[1]], 30)
        # "Liked Titles" is created by a signal on sign-up
        self.liked = Playlist.objects.get(owner=self.ivan, kind=KindChoice.FAVOURITE)
        Playlist.objects.filter(pk=self.liked.pk).update(created_at=self.t(90))
        self.horror = self.playlist(self.kinofan, "Horror for the night", True, [self.m[3], self.m[4], self.m[0]], 200)
        self.hidden = self.playlist(self.kinofan, "Went private", False, [self.m[3]], 210)
        self.save(self.ivan, self.horror, 10)
        self.save(self.ivan, self.hidden, 20)

    def playlist(self, owner, name, public, movies, minutes_ago, kind=KindChoice.CUSTOM):
        p = Playlist.objects.create(owner=owner, name=name, is_public=public, kind=kind)
        for pos, movie in enumerate(movies, start=1):
            PlaylistItem.objects.create(playlist=p, movie=movie, position=pos)
        Playlist.objects.filter(pk=p.pk).update(created_at=self.t(minutes_ago))
        return p

    def save(self, user, playlist, minutes_ago):
        s = SavedPlaylist.objects.create(user=user, playlist=playlist)
        SavedPlaylist.objects.filter(pk=s.pk).update(saved_at=self.t(minutes_ago))

    def names(self, cards):
        return [c.name for c in cards]

    def test_01_own_profile(self):
        """Own profile: own (private too) + saved, newest first"""
        cards = profile_playlists(self.ivan, self.ivan)
        self.assertEqual(self.names(cards), ["Horror for the night", "Secret list", "Carrey marathon", "Liked Titles"],
                         f"Got {self.names(cards)}. The saved \"Horror for the night\" was saved 10 minutes ago (saved_at), "
                         "own playlists go by created_at. The author made \"Went private\" private – it must not be there.")

    def test_02_card_fields(self):
        """Card fields: author, number of titles, cover, flags"""
        cards = {c.name: c for c in profile_playlists(self.ivan, self.ivan)}
        horror = cards["Horror for the night"]
        self.assertEqual(horror.external_id, self.horror.external_id)
        self.assertEqual(horror.owner_username, "kinofan", "The author of a saved playlist is kinofan, not the profile owner.")
        self.assertEqual(horror.movies_count, 3)
        self.assertEqual(horror.cover_movie_id, self.m[3].pk, "The cover is the first movie by position.")
        self.assertTrue(horror.is_saved)
        self.assertFalse(horror.is_private)
        carrey = cards["Carrey marathon"]
        self.assertEqual((carrey.movies_count, carrey.cover_movie_id, carrey.is_saved), (2, self.m[2].pk, False))
        self.assertTrue(cards["Secret list"].is_private)

    def test_03_empty_and_liked(self):
        """Empty playlist: 0 titles, no cover. FAVOURITE uses its display name"""
        liked = [c for c in profile_playlists(self.ivan, self.ivan) if c.external_id == self.liked.external_id][0]
        self.assertEqual(liked.movies_count, 0)
        self.assertIsNone(liked.cover_movie_id, "No movies – no cover: None, not an error.")
        self.assertEqual(liked.name, "Liked Titles", "For FAVOURITE the name comes from display_name, and it is a str, not a lazy string.")
        self.assertIs(type(liked.name), str)

    def test_04_other_viewer(self):
        """Someone else's profile: only the owner's public playlists, no saved ones"""
        cards = profile_playlists(self.ivan, self.erkhan)
        self.assertEqual(self.names(cards), ["Carrey marathon"],
                         f"Erkhan sees {self.names(cards)}. Others see only the owner's public playlists. "
                         "What a person saved for themselves is their own business.")

    def test_05_viewer_is_saved(self):
        """Someone else's profile: is_saved shows whether the viewer saved the playlist"""
        cards = {c.name: c for c in profile_playlists(self.kinofan, self.ivan)}
        self.assertEqual(sorted(cards), ["Horror for the night"])
        self.assertTrue(cards["Horror for the night"].is_saved, "Ivan saved \"Horror for the night\" – the bookmark on the card must be filled.")
        cards = {c.name: c for c in profile_playlists(self.kinofan, self.erkhan)}
        self.assertFalse(cards["Horror for the night"].is_saved)

    def test_06_anonymous(self):
        """Guest: public playlists, is_saved=False, no errors"""
        cards = profile_playlists(self.ivan, AnonymousUser())
        self.assertEqual(self.names(cards), ["Carrey marathon"])
        self.assertFalse(cards[0].is_saved)

    def test_07_same_time_by_name(self):
        """Same time – by name"""
        same = self.t(50)
        Playlist.objects.filter(pk=self.secret.pk).update(created_at=same)
        names = self.names(profile_playlists(self.ivan, self.ivan))
        self.assertLess(names.index("Carrey marathon"), names.index("Secret list"),
                        "\"Carrey marathon\" and \"Secret list\" have the same time – then alphabetical. The sort key is a tuple, or two stable sorts.")

    def test_08_dataclass(self):
        """PlaylistCard is a frozen dataclass"""
        card = profile_playlists(self.ivan, self.ivan)[0]
        self.assertIsInstance(card, PlaylistCard)
        self.assertTrue(dataclasses.is_dataclass(card), "A @dataclass is needed, not a dict or a plain class.")
        with self.assertRaises(dataclasses.FrozenInstanceError,
                               msg="The template only reads the card. frozen=True protects it from accidental changes on the way."):
            card.name = "something else"

    def test_09_avatar(self):
        """Author avatar is a URL, and an empty string without an avatar"""
        self.kinofan.avatar_image = "users/avatars/kinofan.png"
        self.kinofan.save()
        cards = {c.name: c for c in profile_playlists(self.ivan, self.ivan)}
        self.assertTrue(cards["Horror for the night"].owner_avatar_url.endswith("users/avatars/kinofan.png"),
                        f"Expected the avatar URL, got {cards['Horror for the night'].owner_avatar_url!r}. An ImageField has .url, but only when a file is set.")
        self.assertEqual(cards["Carrey marathon"].owner_avatar_url, "")

    def count_queries(self, owner, viewer):
        with CaptureQueriesContext(connection) as ctx:
            cards = profile_playlists(owner, viewer)
        self.assertTrue(cards, "The list is empty – nothing to count queries on.")
        return len(ctx)

    def test_10_queries_own(self):
        """Own profile: the same number of queries for 4 and 14 playlists"""
        small = self.count_queries(self.ivan, self.ivan)
        for i in range(5):
            self.playlist(self.ivan, f"More {i}", True, [self.m[i]], 100 + i)
            p = self.playlist(self.kinofan, f"Someone else's {i}", True, [self.m[i], self.m[(i + 1) % 5]], 300 + i)
            self.save(self.ivan, p, 40 + i)
        big = self.count_queries(self.ivan, self.ivan)
        self.assertEqual(big, small,
                         f"4 playlists – {small} queries, 14 – {big}. N+1: the author, movie count or cover are fetched one by one. "
                         "Use select_related, annotate(Count) and a Subquery for the first movie.")

    def test_11_queries_other(self):
        """Someone else's profile: the same number of queries for 1 and 6 playlists"""
        small = self.count_queries(self.ivan, self.erkhan)
        for i in range(5):
            self.playlist(self.ivan, f"Public {i}", True, [self.m[i]], 100 + i)
        big = self.count_queries(self.ivan, self.erkhan)
        self.assertEqual(big, small, f"1 playlist – {small} queries, 6 – {big}.")
    def test_12_cover_image_url(self):
        """Cover: own cover, Liked Titles picture, first movie's file, its TMDB poster (w342), else empty"""
        Movie.objects.filter(pk=self.m[2].pk).update(cover="movie_covers/carrey.jpg", cover_url="https://image.tmdb.org/t/p/w500/carrey.jpg")
        Movie.objects.filter(pk=self.m[3].pk).update(cover_url="https://image.tmdb.org/t/p/w500/horror.jpg")
        Playlist.objects.filter(pk=self.secret.pk).update(cover="playlists/covers/secret.png")
        empty = self.playlist(self.ivan, "Empty", True, [], 5)
        cards = {c.name: c for c in profile_playlists(self.ivan, self.ivan)}
        self.assertTrue(cards["Secret list"].cover_image_url.endswith("/playlists/covers/secret.png"), "Own cover wins.")
        self.assertTrue(cards["Liked Titles"].cover_image_url.endswith("/images/favPl.png"), "Liked Titles has its own picture.")
        self.assertTrue(cards["Carrey marathon"].cover_image_url.endswith("/movie_covers/carrey.jpg"), "A stored poster file wins over the TMDB URL.")
        self.assertEqual(cards["Horror for the night"].cover_image_url, "https://image.tmdb.org/t/p/w342/horror.jpg",
                         "Saved playlists get covers too; TMDB posters in the card size.")
        self.assertEqual(cards["Empty"].cover_image_url, "")
        self.assertEqual(empty.items.count(), 0)
