from typing import Any

from rest_framework import generics, permissions, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from .formatters import format_all
from .models import Notification


class NotificationListAPIView(generics.ListAPIView):
    """The signed-in user's notifications, newest first, paged by the project default.

    Each item carries its text and link ready, in the request's language (notifications.formatters);
    a kind this code has no formatter for is left out of the page.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # actor: the name in a reply; review: its movie_id for the link; recipient: the profile link.
        return Notification.objects.select_related("actor", "review", "recipient").filter(recipient=self.request.user)

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        if page is None:
            return Response(format_all(queryset))
        return self.get_paginated_response(format_all(page))


class UnreadCountAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(
            data={
                "unread": Notification.objects.filter(
                    recipient=request.user, is_read=False).count()
                }, 
            status=status.HTTP_200_OK)

class MarkAllReadAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
        return Response(status=status.HTTP_204_NO_CONTENT)
