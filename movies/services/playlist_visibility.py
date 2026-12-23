"""Who may see a playlist: one rule for the playlist page, the API, saving, libraries and search.

A public playlist is visible only while its owner's account is live: an account that was deleted
(User.delete() only hides it) or deactivated takes its playlists with it. Saves are kept, so they come
back if the account is restored. The owner always sees their own playlists.
"""
from django.db.models import Q

from ..models import Playlist

PUBLIC_PLAYLIST = Q(is_public=True, owner__is_deleted=False, owner__is_active=True)


def public_playlists():
    """Playlists anyone may open, save and find in search."""
    return Playlist.objects.filter(PUBLIC_PLAYLIST)


def visible_playlists(user):
    """public_playlists(), plus every playlist of the signed-in user."""
    if not user.is_authenticated:
        return public_playlists()
    return Playlist.objects.filter(PUBLIC_PLAYLIST | Q(owner=user))
