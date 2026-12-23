"""Top users by frames (the /leaders/ page).

Who takes part: active, not deleted users with frames; staff and admins on the same terms.
Ties share a place ("1, 2, 2, 4"): a user's place is 1 + the number of users with more frames, so the
table and the "your place" row always agree. Within a tie, the earlier sign-up comes first.
"""
from django.core.cache import cache

from accounts.models import User

TOP_SIZE = 50
CACHE_KEY = "leaderboard:frames:v1"
CACHE_SECONDS = 5 * 60
ROW_FIELDS = ("pk", "username", "avatar_image", "user_lvl", "user_frames")


def ranked_users():
    return User.objects.filter(is_active=True, is_deleted=False, user_frames__gt=0)


def top_users():
    """The TOP_SIZE best users as dicts of ROW_FIELDS plus place, from one query, cached for CACHE_SECONDS."""
    rows = cache.get(CACHE_KEY)
    if rows is None:
        rows = []
        for row in ranked_users().order_by("-user_frames", "date_joined", "pk").values(*ROW_FIELDS)[:TOP_SIZE]:
            tied = rows and rows[-1]["user_frames"] == row["user_frames"]
            rows.append({**row, "place": rows[-1]["place"] if tied else len(rows) + 1})
        cache.set(CACHE_KEY, rows, CACHE_SECONDS)
    return rows


def takes_part(user):
    return user.is_authenticated and user.is_active and not user.is_deleted and user.user_frames > 0


def place_of(user):
    """The user's place from their current frames (not cached), or None if they do not take part."""
    if not takes_part(user):
        return None
    return ranked_users().filter(user_frames__gt=user.user_frames).count() + 1
