from rest_framework import exceptions
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from .throttling import retry_message


def exception_handler(exc: Exception, context: dict) -> Response | None:
    """DRF's handler, but 429 says when to come back in the visitor's language."""
    if isinstance(exc, exceptions.Throttled):
        exc.detail = exceptions.ErrorDetail(retry_message(exc.wait), code=exc.default_code)
    return drf_exception_handler(exc, context)
