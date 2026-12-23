# Profile as in Spotify: own playlists and saved ones in one list.
from dataclasses import dataclass
from datetime import datetime

from django.contrib.auth.models import AnonymousUser
from django.core.files.storage import default_storage
from django.db.models import Count, OuterRef, Subquery
from django.templatetags.static import static

from accounts.models import User
from core.templatetags.images import poster_size
from movies.models import KindChoice, Playlist, PlaylistItem, SavedPlaylist
from movies.services.playlist_visibility import PUBLIC_PLAYLIST, public_playlists


@dataclass(frozen=True)
class PlaylistCard:
    external_id: str
    name: str
    cover_image_url: str
    owner_username: str
    owner_avatar_url: str
    movies_count: int
    cover_movie_id: int | None
    is_saved: bool
    is_private: bool
    activity_at: datetime


def first_movie_fields(playlist_ref):
    """The first movie of a playlist (by position) as three subqueries: its id, cover file and TMDB poster URL."""
    first = PlaylistItem.objects.filter(playlist=OuterRef(playlist_ref)).order_by("position", "pk")
    return {
        "cover_movie_id": Subquery(first.values("movie_id")[:1]),
        "cover_movie_file": Subquery(first.values("movie__cover")[:1]),
        "cover_movie_url": Subquery(first.values("movie__cover_url")[:1]),
    }


def cover_image_url(playlist, movie_file, movie_url):
    """Same order as the profile always used: own cover, Liked Titles picture, first movie's poster, nothing.

    No file-exists check: the template's <img onerror> drops a missing file and shows the placeholder.
    """
    if playlist.cover:
        return playlist.cover.url
    if playlist.kind == KindChoice.FAVOURITE:
        return static("images/favPl.png")
    if movie_file:
        return default_storage.url(movie_file)
    if movie_url:
        return poster_size(movie_url, "w342")
    return ""


def profile_playlists(owner: User, viewer: User | AnonymousUser) -> list[PlaylistCard]:
    is_own = viewer.is_authenticated and viewer == owner
    playlist_cards = []

    def add_card(pl, row, is_saved, activity_at):
        playlist_cards.append(
            PlaylistCard(
                external_id=pl.external_id,
                name=str(pl.display_name),
                cover_image_url=cover_image_url(pl, row.cover_movie_file, row.cover_movie_url),
                owner_username=pl.owner.username,
                owner_avatar_url=pl.owner.avatar_image.url if pl.owner.avatar_image else "",
                movies_count=row.movies_count,
                cover_movie_id=row.cover_movie_id,
                is_saved=is_saved,
                is_private=not pl.is_public,
                activity_at=activity_at,
            )
        )

    # Owner's playlists
    playlists = Playlist.objects.filter(owner=owner)
    if not is_own:
        playlists = playlists.filter(PUBLIC_PLAYLIST)
    playlists = playlists.select_related("owner").annotate(movies_count=Count("items"), **first_movie_fields("pk"))

    if not is_own and viewer.is_authenticated:
        viewer_saved_ids = set(
            SavedPlaylist.objects.filter(user=viewer, playlist__owner=owner).values_list("playlist_id", flat=True)
        )
    else:
        viewer_saved_ids = set()

    for pl in playlists:
        add_card(pl, pl, pl.pk in viewer_saved_ids, pl.created_at)

    # Saved playlists of other people: only on the own profile, and only while they stay visible.
    if is_own:
        saved_playlists = (
            SavedPlaylist.objects.filter(user=owner, playlist__in=public_playlists())
            .select_related("playlist", "playlist__owner")
            .annotate(movies_count=Count("playlist__items"), **first_movie_fields("playlist__pk"))
        )
        for saved in saved_playlists:
            add_card(saved.playlist, saved, True, saved.saved_at)

    # Newest activity first; the same time goes by name (two stable sorts).
    playlist_cards.sort(key=lambda c: c.name)
    playlist_cards.sort(key=lambda c: c.activity_at, reverse=True)
    return playlist_cards
