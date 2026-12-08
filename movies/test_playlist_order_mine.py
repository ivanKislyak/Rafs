from django.http import HttpResponse
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import User
from core.perf import QueryBudget
from movies.models import Movie, Playlist, PlaylistItem


class PlaylistOrderMyTests(APITestCase):
    def setUp(self) -> None:
        self.ivan = User.objects.create_user(username="ivan", email="ivan@mail.test")
        self.playlist = Playlist.objects.create(owner=self.ivan, name="Керри-марафон", is_public=True)
        self.mask, self.bruce, self.truman = [
            Movie.objects.create(name=name) for name in ("Маска", "Брюс Всемогущий", "Шоу Трумана")
        ]
        self.initial_order = [(self.mask.pk, 1), (self.bruce.pk, 2), (self.truman.pk, 3)]
        for movie_id, position in self.initial_order:
            PlaylistItem.objects.create(playlist=self.playlist, movie_id=movie_id, position=position)
        self.url = reverse("movies:playlist_order_api", kwargs={"pl_external_id": self.playlist.external_id})
        self.client.force_authenticate(self.ivan)

    def put_order(self, movie_ids: list, url: str | None = None) -> HttpResponse:
        return self.client.put(url or self.url, {"movie_ids": movie_ids}, format="json")

    def order(self, playlist: Playlist | None = None) -> list[tuple[int, int]]:
        """[(movie_id, position), ...] sorted by position, handy for comparing as a whole."""
        return list(
            PlaylistItem.objects.filter(playlist=playlist or self.playlist)
            .order_by("position", "pk")
            .values_list("movie_id", "position")
        )

    def assertOrderUnchanged(self) -> None:
        self.assertEqual(self.order(), self.initial_order)

    def test_reorder_is_saved(self) -> None:
        """The new order is saved with positions 1..n."""
        response = self.put_order([self.truman.pk, self.mask.pk, self.bruce.pk])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"movie_ids": [self.truman.pk, self.mask.pk, self.bruce.pk]})
        self.assertEqual(self.order(), [(self.truman.pk, 1), (self.mask.pk, 2), (self.bruce.pk, 3)])

    def test_same_order_keeps_positions(self) -> None:
        """Sending the current order is fine and changes nothing."""
        response = self.put_order([self.mask.pk, self.bruce.pk, self.truman.pk])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertOrderUnchanged()

    def test_other_playlists_are_not_touched(self) -> None:
        """Reordering one playlist does not change positions in another one."""
        other = Playlist.objects.create(owner=self.ivan, name="Другой", is_public=True)
        PlaylistItem.objects.create(playlist=other, movie=self.mask, position=1)
        PlaylistItem.objects.create(playlist=other, movie=self.truman, position=2)

        response = self.put_order([self.truman.pk, self.bruce.pk, self.mask.pk])

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.order(other), [(self.mask.pk, 1), (self.truman.pk, 2)])

    def test_anonymous_is_rejected(self) -> None:
        """An anonymous user cannot reorder a playlist."""
        self.client.force_authenticate(None)

        response = self.put_order([self.truman.pk, self.mask.pk, self.bruce.pk])

        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
        self.assertOrderUnchanged()

    def test_only_owner_can_reorder(self) -> None:
        """Someone else's playlist looks like a missing one: 404, order unchanged."""
        stranger = User.objects.create_user(username="stranger", email="stranger@mail.test")
        self.client.force_authenticate(stranger)

        response = self.put_order([self.truman.pk, self.mask.pk, self.bruce.pk])

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertOrderUnchanged()

    def test_unknown_playlist_returns_404(self) -> None:
        """An unknown external_id returns 404."""
        url = reverse("movies:playlist_order_api", kwargs={"pl_external_id": "no-such-playlist"})

        response = self.put_order([self.truman.pk, self.mask.pk, self.bruce.pk], url=url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_only_put_is_allowed(self) -> None:
        """GET, POST and PATCH are not supported by this endpoint."""
        for method in ("get", "post", "patch"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def assertRejected(self, movie_ids: list) -> None:
        response = self.put_order(movie_ids)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("movie_ids", response.json())
        self.assertOrderUnchanged()

    def test_empty_list_is_rejected(self) -> None:
        """An empty list returns 400."""
        self.assertRejected([])

    def test_duplicates_are_rejected(self) -> None:
        """The same movie twice returns 400 even if every movie of the playlist is present."""
        self.assertRejected([self.truman.pk, self.bruce.pk, self.bruce.pk, self.mask.pk])

    def test_missing_movie_is_rejected(self) -> None:
        """A list without one of the playlist movies returns 400."""
        self.assertRejected([self.truman.pk, self.bruce.pk])

    def test_extra_movie_is_rejected(self) -> None:
        """A movie that is not in the playlist, added to the full list, returns 400."""
        stranger_movie = Movie.objects.create(name="Чужой")
        self.assertRejected([self.truman.pk, self.bruce.pk, self.mask.pk, stranger_movie.pk])

    def test_replaced_movie_is_rejected(self) -> None:
        """Same length, but one movie swapped for a foreign one, returns 400."""
        stranger_movie = Movie.objects.create(name="Лжец, лжец")
        self.assertRejected([self.truman.pk, self.bruce.pk, stranger_movie.pk])

    def test_bad_id_values_are_rejected(self) -> None:
        """Zero, negative and non-numeric ids return 400."""
        for bad_id in (0, -1, "mask", None):
            with self.subTest(bad_id=bad_id):
                self.assertRejected([self.truman.pk, self.bruce.pk, bad_id])

    def test_missing_movie_ids_key_is_rejected(self) -> None:
        """A body without movie_ids returns 400."""
        response = self.client.put(self.url, {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertOrderUnchanged()

    def test_query_count_does_not_grow_with_playlist_size(self) -> None:
        """No N+1: a playlist of 3 and of 30 movies costs the same number of queries."""
        with QueryBudget(10) as small:
            response = self.put_order([self.truman.pk, self.mask.pk, self.bruce.pk])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for position in range(4, 31):
            movie = Movie.objects.create(name=f"Фильм {position}")
            PlaylistItem.objects.create(playlist=self.playlist, movie=movie, position=position)
        movie_ids = [movie_id for movie_id, _ in self.order()][::-1]

        with QueryBudget(small.count) as large:
            response = self.put_order(movie_ids)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.order(), [(movie_id, pos) for pos, movie_id in enumerate(movie_ids, start=1)])
        self.assertEqual(large.count, small.count)
