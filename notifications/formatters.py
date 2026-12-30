"""Notification text and link, one formatter class per notification kind.

A formatter subclass registers itself by its `kind`; `NotificationFormatter.for_notification` picks the
class for a notification and `format_all` turns a list of notifications into API items. A new kind is a
new subclass, with no edit elsewhere. Texts follow the active language (the request's in the API).
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Any, ClassVar, TypedDict

from django.urls import reverse
from django.utils.translation import gettext, ngettext

from notifications.models import Notification

logger = logging.getLogger(__name__)


class TextPart(TypedDict):
    """A piece of a notification text; the bell shows `strong` pieces (the author's name) in bold."""

    text: str
    strong: bool


class UnknownNotificationKind(LookupError):
    """No formatter is registered for this notification kind."""


class NotificationFormatter(ABC):
    """The text and link of one notification; a subclass per kind registers itself in `registry`."""

    kind: ClassVar[str]
    registry: ClassVar[dict[str, type[NotificationFormatter]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if not kind:
            raise TypeError(f"{cls.__name__} must set the kind attribute")
        if kind in NotificationFormatter.registry:
            raise TypeError(f"Notification kind {kind!r} is already registered")
        NotificationFormatter.registry[kind] = cls

    def __init__(self, notification: Notification) -> None:
        self.notification = notification

    @classmethod
    def for_notification(cls, notification: Notification) -> NotificationFormatter:
        """The formatter of this notification's kind; UnknownNotificationKind if there is none."""
        try:
            formatter_class = cls.registry[notification.kind]
        except KeyError:
            raise UnknownNotificationKind(notification.kind) from None
        return formatter_class(notification)

    @abstractmethod
    def text(self) -> str:
        """The notification as plain text in the active language."""

    @abstractmethod
    def url(self) -> str | None:
        """Where the notification leads, or None when there is nowhere to go."""

    def text_parts(self) -> list[TextPart]:
        """The text in pieces for the bell to style; joined, they are exactly text()."""
        return [{"text": self.text(), "strong": False}]

    def as_dict(self) -> dict[str, Any]:
        """One item of the notifications API."""
        return {
            "id": self.notification.pk,
            "kind": self.notification.kind,
            "text": self.text(),
            "text_parts": self.text_parts(),
            "url": self.url(),
            "is_read": self.notification.is_read,
            "created_at": self.notification.created_at.isoformat(),
        }


def profile_url(notification: Notification) -> str:
    """The recipient's profile: where earned Frames and levels are shown."""
    return reverse("profile", kwargs={"username": notification.recipient.username})


class ReplyFormatter(NotificationFormatter):
    """Someone replied to the recipient's review."""

    kind = "reply"

    def text(self) -> str:
        return "".join(part["text"] for part in self.text_parts())

    def text_parts(self) -> list[TextPart]:
        actor = self.notification.actor
        if actor is None:  # the author deleted the account (on_delete=SET_NULL)
            return [{"text": gettext("Someone replied to your review"), "strong": False}]
        before, placeholder, after = gettext("{actor} replied to your review").partition("{actor}")
        if not placeholder:  # a translation that lost {actor}: still a sentence, without the name
            return [{"text": before, "strong": False}]
        parts: list[TextPart] = [
            {"text": before, "strong": False},
            {"text": actor.username, "strong": True},
            {"text": after, "strong": False},
        ]
        return [part for part in parts if part["text"]]

    def url(self) -> str | None:
        review_id = self.notification.review_id
        if review_id is None:
            return None
        # review.movie_id is a column of the review row: no query for the movie itself.
        movie_url = reverse("movies:detail", kwargs={"movie_id": self.notification.review.movie_id})
        return f"{movie_url}?replies={review_id}#review-{review_id}"


class FramesFormatter(NotificationFormatter):
    """The recipient earned Frames."""

    kind = "frames"

    def text(self) -> str:
        amount = self.notification.amount or 0
        return ngettext("+{amount} Frame", "+{amount} Frames", amount).replace("{amount}", str(amount))

    def url(self) -> str | None:
        return profile_url(self.notification)


class FramesRevokedFormatter(NotificationFormatter):
    """Frames were deducted from the recipient's account"""

    kind = "frames_revoked"

    def text(self) -> str:
        amount = self.notification.amount or 0
        return ngettext("-{amount} Frame", "-{amount} Frames", amount).replace("{amount}", str(amount))

    def url(self) -> str | None:
        return profile_url(self.notification)


class LevelUpFormatter(NotificationFormatter):
    """The recipient reached a new level; `amount` is the level."""

    kind = "level_up"

    def text(self) -> str:
        return gettext("New level: {amount}").replace("{amount}", str(self.notification.amount or 0))

    def url(self) -> str | None:
        return profile_url(self.notification)


def format_all(notifications: Iterable[Notification]) -> list[dict[str, Any]]:
    """API items for the notifications, in order; a kind with no formatter is skipped and logged."""
    notification_list = []
    for notification in notifications:
        try:
            notification_list.append(NotificationFormatter.for_notification(notification=notification).as_dict())
        except UnknownNotificationKind:
            logger.warning("No formatter for notification kind %r (id %s)", notification.kind, notification.pk)
            continue
    return notification_list
