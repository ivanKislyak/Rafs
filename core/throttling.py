"""Request limits for DRF and plain Django views, in one place.

Rates live in REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"] (settings.py) and counters in the
Django cache (Redis in production). A signed-in user is counted by account, a guest by
the real IP (core.client_ip). Over the limit the answer is 429 with Retry-After and a
translated text from retry_message().
"""

import math

from django.http import HttpRequest, JsonResponse
from django.utils.translation import gettext, ngettext
from rest_framework import throttling
from rest_framework.permissions import SAFE_METHODS

from .client_ip import client_ip


class ScopedRateThrottle(throttling.ScopedRateThrottle):
    """DRF's ScopedRateThrottle (rate from view.throttle_scope) that knows the real client IP."""

    def get_ident(self, request: HttpRequest) -> str:
        return client_ip(request)


class WriteScopedRateThrottle(ScopedRateThrottle):
    """Counts only POST/PUT/PATCH/DELETE: reading a list of replies never runs out."""

    def allow_request(self, request: HttpRequest, view: object) -> bool:
        if request.method in SAFE_METHODS:
            return True
        return super().allow_request(request, view)


class ScopeThrottle(throttling.SimpleRateThrottle):
    """One named rate for a plain Django view, e.g. ScopeThrottle("vote_day")."""

    def __init__(self, scope: str) -> None:
        self.scope = scope
        super().__init__()

    def get_ident(self, request: HttpRequest) -> str:
        return client_ip(request)

    def get_cache_key(self, request: HttpRequest, view: object) -> str:
        user = getattr(request, "user", None)
        ident = user.pk if user is not None and user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


def throttle_wait(request: HttpRequest, *scopes: str) -> float | None:
    """Count this request against every scope.

    Returns None when all limits allow it, otherwise the seconds until the longest one
    lets the client in again (the same rule DRF uses for several throttles).
    """
    waits = []
    for scope in scopes:
        throttle = ScopeThrottle(scope)
        if not throttle.allow_request(request, None):
            waits.append(throttle.wait())
    if not waits:
        return None
    return max(waits)


def retry_message(wait: float | None) -> str:
    """'Too many requests. Please try again in 3 minutes.' in the active language."""
    if wait is None:
        return gettext("Too many requests. Please try again later.")
    minutes = max(1, math.ceil(wait / 60))
    if minutes < 120:
        return ngettext(
            "Too many requests. Please try again in %(count)d minute.",
            "Too many requests. Please try again in %(count)d minutes.",
            minutes,
        ) % {"count": minutes}
    hours = math.ceil(minutes / 60)
    return ngettext(
        "Too many requests. Please try again in %(count)d hour.",
        "Too many requests. Please try again in %(count)d hours.",
        hours,
    ) % {"count": hours}


def retry_after(wait: float) -> str:
    """Retry-After header value: whole seconds, never 0."""
    return str(max(1, math.ceil(wait)))


def throttled_json(wait: float) -> JsonResponse:
    """429 for views that answer JSON with an "error" key."""
    response = JsonResponse({"error": retry_message(wait)}, status=429)
    response["Retry-After"] = retry_after(wait)
    return response
