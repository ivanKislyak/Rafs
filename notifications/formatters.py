from abc import ABC, abstractmethod


def plural_ru(n, forms):
    """plural_ru(21, ("кадр", "кадра", "кадров")) -> "кадр". Готовый помощник, не задача."""
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


class UnknownNotificationKind(LookupError):
    pass


class NotificationFormatter(ABC):
    registry: dict[str, type['NotificationFormatter']] = {}

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        kind = cls.__dict__.get("kind")
        if not kind:
            raise TypeError(f"{cls.__name__} должен задать атрибут kind")
        if kind in NotificationFormatter.registry:
            raise TypeError(f"Тип уведомления {kind!r} уже зарегистрирован")
        NotificationFormatter.registry[kind] = cls

    def __init__(self, notification):
        self.notification = notification
    
    @classmethod
    def for_notification(cls, notification):
        try:
            formatter_class = cls.registry[notification.kind]
        except KeyError:
            raise UnknownNotificationKind(notification.kind)
        return formatter_class(notification)


    @abstractmethod
    def text(self):
        raise UnknownNotificationKind("Any text")

    @abstractmethod
    def url(self):
        raise UnknownNotificationKind("Any URL")

    def as_dict(self):
        return {
            "id": self.notification.pk,
            "kind": self.notification.kind,
            "text": self.text(),
            "url": self.url(),
            "is_read": self.notification.is_read,
        }


class ReplyFormatter(NotificationFormatter):
    kind = "reply"
    
    def text(self):
        if self.notification.actor is not None:
            reply_string = f"{self.notification.actor.username} ответил(а) на вашу рецензию"
        else:
            reply_string = "Кто-то ответил на вашу рецензию"
        return reply_string

    def url(self):
        return f"/movies/{self.notification.review.movie_id}/?replies={self.notification.review_id}#review-{self.notification.review_id}"


class FramesFormatter(NotificationFormatter):
    kind = "frames"
    
    def text(self):
        frames = plural_ru(self.notification.amount, ("кадр", "кадра", "кадров"))
        return f"+{self.notification.amount} {frames}"

    def url(self):
        return f"/@{self.notification.recipient.username}/"

class LevelUpFormatter(NotificationFormatter):
    kind = "level_up"
    
    def text(self):
        return f"Новый уровень: {self.notification.amount}"

    def url(self):
        return f"/@{self.notification.recipient.username}/"


def format_all(notifications):
    notification_list = []
    for notification in notifications:
        try:
            notification_list.append(
                NotificationFormatter.for_notification(
                    notification=notification
                ).as_dict())
        except UnknownNotificationKind:
            continue
    return notification_list