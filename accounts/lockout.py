from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from core.throttling import retry_after, retry_message


def lockout_response(
    request: HttpRequest,
    original_response: HttpResponse | None = None,
    credentials: dict | None = None,
) -> HttpResponse:
    """Page django-axes shows instead of the login form after too many failed attempts (AXES_LOCKOUT_CALLABLE)."""
    wait = settings.AXES_COOLOFF_TIME.total_seconds()
    response = render(request, "accounts/lockout.html", {"message": retry_message(wait)}, status=429)
    response["Retry-After"] = retry_after(wait)
    return response
