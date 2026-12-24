from django.conf import settings
from django.http import HttpRequest

from .privacy import POLICY_VERSION, needs_privacy_notice


def site_event(request):
    """Expose the seasonal switch so templates skip event-only markup entirely."""
    return {"site_event": getattr(settings, "SITE_EVENT", "")}


def privacy_notice(request: HttpRequest) -> dict[str, str]:
    """The policy version the notice asks to accept, or an empty string when there is nothing to show."""
    return {"privacy_notice_version": POLICY_VERSION if needs_privacy_notice(request) else ""}
