from dataclasses import dataclass
from datetime import datetime

from django.db.models import Count, OuterRef, Subquery

from movies.models import Playlist, PlaylistItem, SavedPlaylist
from django.contrib.auth.models import AnonymousUser
from accounts.models import User

@dataclass(frozen=True)
class PlaylistCard:
    external_id: str
    name: str
    owner_username: str
    owner_avatar_url: str
    movies_count: int
    cover_movie_id: int | None
    is_saved: bool
    is_private: bool
    activity_at: datetime

def profile_playlists(owner: User, viewer: User | AnonymousUser) -> list[PlaylistCard]:    
    is_own = viewer.is_authenticated and viewer == owner
    playlist_cards = []
    
    def add_card(pl, movies_count, cover_movie_id, is_saved, activity_at):
        playlist_cards.append(
            PlaylistCard(
                external_id=pl.external_id,
                name=str(pl.display_name),
                owner_username=pl.owner.username,
                owner_avatar_url=pl.owner.avatar_image.url if pl.owner.avatar_image else "",
                movies_count=movies_count,
                cover_movie_id=cover_movie_id,
                is_saved=is_saved,
                is_private=not pl.is_public,
                activity_at=activity_at
            )
        )

    # Owner's playlists
    playlists = Playlist.objects.filter(owner=owner)
    if not is_own:
        playlists = playlists.filter(is_public=True)

    selected_own_movie = PlaylistItem.objects.filter(playlist=OuterRef('pk'))
    playlists = playlists.select_related('owner').annotate(
            movies_count=Count('items'),
            cover_movie_id=Subquery(
                selected_own_movie.order_by('position', 'pk').values('movie_id')[:1]
            )
        )
    
    if not is_own and viewer.is_authenticated:
        viewer_saved_ids = set(
            SavedPlaylist.objects.filter(
                user=viewer, playlist__owner=owner
            ).values_list('playlist_id', flat=True)
        )
    else:
        viewer_saved_ids = set()

    for pl in playlists:
        add_card(
            pl,
            pl.movies_count,
            pl.cover_movie_id,
            pl.pk in viewer_saved_ids,
            pl.created_at,
        )

    if is_own:
        selected_saved_movie = PlaylistItem.objects.filter(playlist=OuterRef('playlist__pk'))
        saved_playlist = (
            SavedPlaylist.objects.filter(user=owner, playlist__is_public=True)
            .select_related('playlist', 'playlist__owner')
            .annotate(
                movies_count=Count('playlist__items'),
                cover_movie_id=Subquery(
                    selected_saved_movie.order_by('position', 'pk').values('movie_id')[:1]
                )
            )
        )
        for saved in saved_playlist:
            add_card(
                saved.playlist,
                saved.movies_count,
                saved.cover_movie_id,
                True,
                saved.saved_at,
            )


    playlist_cards.sort(key=lambda c: c.name)
    playlist_cards.sort(key=lambda c: c.activity_at, reverse=True)
    return playlist_cards