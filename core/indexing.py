"""Which user pages are worth a place in search engines.

One rule for two places: sitemap.xml lists exactly the pages that do not carry noindex.
"""

from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q, QuerySet

from accounts.models import User
from movies.models import Playlist, PlaylistItem, Review
from movies.services.playlist_visibility import public_playlists

# A live account with a review that has text or with a public playlist. Ratings without text are not
# shown to other people, so on their own they leave the profile empty for a visitor.
INDEXABLE_PROFILE = Q(is_active=True, is_deleted=False) & (
    Q(Exists(Review.objects.filter(user=OuterRef("pk")).exclude(text="")))
    | Q(Exists(Playlist.objects.filter(owner=OuterRef("pk"), is_public=True)))
)
# The same rule as a column: User.objects.annotate(is_indexable=IS_INDEXABLE_PROFILE).
IS_INDEXABLE_PROFILE = ExpressionWrapper(INDEXABLE_PROFILE, output_field=BooleanField())


def indexable_profiles() -> QuerySet[User]:
    return User.objects.filter(INDEXABLE_PROFILE)


def indexable_playlists() -> QuerySet[Playlist]:
    """Public playlists of live accounts with at least one title."""
    return public_playlists().filter(Exists(PlaylistItem.objects.filter(playlist=OuterRef("pk"))))
