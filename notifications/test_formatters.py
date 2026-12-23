"""Задача 3: полиморфизм вместо if/elif – форматтеры уведомлений.

Файл можно положить в notifications/ проекта и запустить:
    python manage.py test notifications.test_formatters
"""
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from accounts.models import User
from movies.models import Movie, Review
from notifications.formatters import (
    FramesFormatter,
    LevelUpFormatter,
    NotificationFormatter,
    ReplyFormatter,
    UnknownNotificationKind,
    format_all,
)
from notifications.models import Notification


class FormatterTestCase(TestCase):
    longMessage = False

    def setUp(self):
        self.ivan = User.objects.create_user(username="ivan", email="ivan@mail.test")
        self.erkhan = User.objects.create_user(username="erkhan", email="erkhan@mail.test")
        self.mask = Movie.objects.create(name="Маска", year=1994)
        self.review = Review.objects.create(user=self.ivan, movie=self.mask, rating=Decimal("9.0"),
                                            avg_rating=Decimal("9.0"), text="Джим Керри в лучшей форме")
        self.added = []

    def tearDown(self):
        for kind in self.added:
            NotificationFormatter.registry.pop(kind, None)

    def note(self, kind, **kwargs):
        return Notification.objects.create(recipient=self.ivan, kind=kind, **kwargs)

    def reply(self, actor="erkhan"):
        return self.note("reply", actor=self.erkhan if actor else None, review=self.review)


class StructureTests(FormatterTestCase):
    def test_01_base_is_abstract(self):
        """NotificationFormatter – абстрактный: сам по себе не создаётся"""
        with self.assertRaises(TypeError, msg="NotificationFormatter(n) создался. Базовый класс должен быть абстрактным (ABC + @abstractmethod на text и url)."):
            NotificationFormatter(self.reply())

    def test_02_registry(self):
        """Реестр: kind → класс, подклассы попадают туда сами"""
        registry = NotificationFormatter.registry
        for kind, cls in (("reply", ReplyFormatter), ("frames", FramesFormatter), ("level_up", LevelUpFormatter)):
            self.assertIs(registry.get(kind), cls,
                          f"registry[{kind!r}] = {registry.get(kind)!r}, ждал {cls.__name__}. Подкласс должен регистрироваться сам при создании класса – __init_subclass__.")

    def test_03_for_notification(self):
        """for_notification: нужный подкласс по kind"""
        cases = ((self.reply(), ReplyFormatter), (self.note("frames", amount=100), FramesFormatter),
                 (self.note("level_up", amount=2), LevelUpFormatter))
        for notification, cls in cases:
            formatter = NotificationFormatter.for_notification(notification)
            self.assertIsInstance(formatter, cls, f"Для kind={notification.kind!r} получился {type(formatter).__name__}.")
            self.assertIs(formatter.notification, notification, "Форматтер должен хранить своё уведомление в .notification.")

    def test_04_unknown_kind(self):
        """Неизвестный kind – UnknownNotificationKind (это LookupError) с kind в тексте"""
        weird = self.note("badge")
        with self.assertRaises(LookupError, msg="Для kind='badge' не было ошибки. Неизвестный тип – UnknownNotificationKind.") as ctx:
            NotificationFormatter.for_notification(weird)
        self.assertIsInstance(ctx.exception, UnknownNotificationKind, f"Вылетел {type(ctx.exception).__name__}, а нужен UnknownNotificationKind.")
        self.assertIn("badge", str(ctx.exception), "В тексте ошибки нет самого kind – по логу будет не понять, что пришло.")


class TextTests(FormatterTestCase):
    def test_05_reply(self):
        """reply: текст с автором, ссылка на рецензию с открытыми ответами"""
        f = NotificationFormatter.for_notification(self.reply())
        self.assertEqual(f.text(), "erkhan ответил(а) на вашу рецензию", f"text(): {f.text()!r}")
        expected = f"/movies/{self.mask.pk}/?replies={self.review.pk}#review-{self.review.pk}"
        self.assertEqual(f.url(), expected, f"url(): {f.url()!r}, ждал {expected!r} – как редирект в delete_reply.")

    def test_06_reply_anonymous(self):
        """reply без автора (удалил аккаунт): «Кто-то ответил…»"""
        f = NotificationFormatter.for_notification(self.reply(actor=None))
        self.assertEqual(f.text(), "Кто-то ответил на вашу рецензию", f"text(): {f.text()!r}. actor может быть None – у поля on_delete=SET_NULL.")

    def test_07_frames_plural(self):
        """frames: «+1 кадр», «+3 кадра», «+11 кадров», «+21 кадр»; ссылка на профиль"""
        for amount, text in ((1, "+1 кадр"), (3, "+3 кадра"), (11, "+11 кадров"), (21, "+21 кадр"), (100, "+100 кадров")):
            f = NotificationFormatter.for_notification(self.note("frames", amount=amount))
            self.assertEqual(f.text(), text, f"amount={amount}: {f.text()!r}. Помощник plural_ru уже в файле.")
        self.assertEqual(f.url(), "/@ivan/", f"url(): {f.url()!r} – профиль получателя.")

    def test_08_level_up(self):
        """level_up: «Новый уровень: N», ссылка на профиль"""
        f = NotificationFormatter.for_notification(self.note("level_up", amount=3))
        self.assertEqual((f.text(), f.url()), ("Новый уровень: 3", "/@ivan/"))

    def test_09_as_dict(self):
        """as_dict: один метод в базовом классе, данные – из подклассов"""
        n = self.note("frames", amount=3)
        data = NotificationFormatter.for_notification(n).as_dict()
        self.assertEqual(data, {"id": n.pk, "kind": "frames", "text": "+3 кадра", "url": "/@ivan/", "is_read": False},
                         f"as_dict(): {data!r}")
        self.assertNotIn("as_dict", FramesFormatter.__dict__,
                         "as_dict переопределён в FramesFormatter. Пусть он живёт только в базовом классе и зовёт text() и url().")


class ExtensionTests(FormatterTestCase):
    def test_10_new_kind_without_edits(self):
        """Новый тип уведомления – новый класс, без правок в старом коде"""
        class FramesRevokedFormatter(NotificationFormatter):
            kind = "frames_revoked"

            def text(self):
                return f"−{self.notification.amount} кадров: рецензию удалил модератор"

            def url(self):
                return "/@ivan/"
        self.added.append("frames_revoked")
        try:
            f = NotificationFormatter.for_notification(self.note("frames_revoked", amount=100))
        except UnknownNotificationKind:
            self.fail("Новый подкласс FramesRevokedFormatter не нашёлся. В for_notification цепочка if/elif? Ищи класс в registry.")
        self.assertIsInstance(f, FramesRevokedFormatter,
                              "Новый подкласс не подхватился. В for_notification цепочка if/elif? Ищи класс в registry.")

    def test_11_subclass_rules(self):
        """Без kind или с занятым kind – TypeError при создании класса; без url() – не создаётся"""
        with self.assertRaises(TypeError, msg="Подкласс без kind создался молча. Проверяй kind в __init_subclass__."):
            class NoKind(NotificationFormatter):
                def text(self):
                    return ""

                def url(self):
                    return ""
        with self.assertRaises(TypeError, msg="Второй класс с kind='reply' создался. Он бы тихо подменил ReplyFormatter."):
            class AnotherReply(NotificationFormatter):
                kind = "reply"

                def text(self):
                    return ""

                def url(self):
                    return ""
        self.assertIs(NotificationFormatter.registry.get("reply"), ReplyFormatter, "Повторный kind затёр ReplyFormatter в реестре.")

        class HalfDone(NotificationFormatter):
            kind = "half_done"

            def text(self):
                return "без ссылки"
        self.added.append("half_done")
        with self.assertRaises(TypeError, msg="HalfDone без url() создался. url() должен быть @abstractmethod."):
            HalfDone(self.reply())

    def test_12_format_all(self):
        """format_all: порядок сохранён, неизвестные пропущены (как return null в bell.js), без лишних запросов"""
        self.note("level_up", amount=2)
        self.note("badge")
        self.reply()
        self.reply(actor=None)
        qs = Notification.objects.filter(recipient=self.ivan).select_related("actor", "recipient", "review").order_by("pk")
        with CaptureQueriesContext(connection) as ctx:
            data = format_all(qs)
        self.assertEqual([d["kind"] for d in data], ["level_up", "reply", "reply"],
                         f"Получились kind: {[d['kind'] for d in data]}. Неизвестный 'badge' пропусти, порядок не меняй.")
        self.assertEqual(len(ctx), 1,
                         f"{len(ctx)} SQL-запросов на 4 уведомления, ждал 1 – сам список. Посмотри, к каким связанным объектам обращается форматтер: для ссылки хватит review.movie_id, а review.movie – это ещё SELECT.")
