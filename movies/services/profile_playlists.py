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