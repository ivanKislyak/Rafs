"""The current edition of the privacy policy (/privacy/) and the notice about a new one.

Bump POLICY_VERSION and POLICY_DATE whenever the text of core/templates/core/privacy.html changes
in substance: sign-up stores the version a user accepted (User.privacy_policy_version).
A new version shows the notice to every signed-in user again, so rewrite "what has changed" in
core/templates/core/_privacy_notice.html at the same time.
"""

from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.http import HttpRequest
from django.utils import timezone

POLICY_VERSION = "1.1"
POLICY_DATE = date(2026, 12, 24)
CONTACT_EMAIL = "hello@rafs.app"

# "Later" hides the notice for this long. It is kept in the session: no new cookie, nothing in the user's row.
NOTICE_SNOOZE = timedelta(days=7)
NOTICE_SESSION_KEY = "privacy_notice_later"


def needs_privacy_notice(request: HttpRequest) -> bool:
    """A signed-in user who has not accepted the current version and did not press "Later" in the last 7 days."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or user.privacy_policy_version == POLICY_VERSION:
        return False
    later = request.session.get(NOTICE_SESSION_KEY)
    # "Later" is about one version: a newer policy shows the notice at once.
    return not (later and later["version"] == POLICY_VERSION and timezone.now().timestamp() < later["until"])


def accept_policy(request: HttpRequest) -> None:
    """Record the current version for the signed-in user."""
    # update() writes only these two columns; User.save() would also rewrite the level from possibly stale Frames.
    get_user_model().objects.filter(pk=request.user.pk).update(
        privacy_policy_version=POLICY_VERSION, privacy_accepted_at=timezone.now(),
    )
    request.session.pop(NOTICE_SESSION_KEY, None)


def snooze_notice(request: HttpRequest) -> None:
    until = timezone.now() + NOTICE_SNOOZE
    request.session[NOTICE_SESSION_KEY] = {"version": POLICY_VERSION, "until": until.timestamp()}
