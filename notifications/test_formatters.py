"""Notification formatters: one class per kind instead of if/elif, texts in every site language."""

from decimal import Decimal

from django.conf import settings
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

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

LANGUAGES = ("en", "ru", "uk", "kk", "es", "de")

REPLY = {
    "en": "erkhan replied to your review",
    "ru": "erkhan ответил(а) на вашу рецензию",
    "uk": "erkhan відповів(-ла) на вашу рецензію",
    "kk": "erkhan сіздің рецензияңызға жауап берді",
    "es": "erkhan respondió a tu reseña",
    "de": "erkhan hat auf deine Rezension geantwortet",
}
REPLY_ANONYMOUS = {
    "en": "Someone replied to your review",
    "ru": "Кто-то ответил на вашу рецензию",
    "uk": "Хтось відповів на вашу рецензію",
    "kk": "Біреу сіздің рецензияңызға жауап берді",
    "es": "Alguien respondió a tu reseña",
    "de": "Jemand hat auf deine Rezension geantwortet",
}
# 1, 2, 5 and 21: every plural form the six languages have for whole numbers.
FRAMES = {
    "en": ("+1 Frame", "+2 Frames", "+5 Frames", "+21 Frames"),
    "ru": ("+1 кадр", "+2 кадра", "+5 кадров", "+21 кадр"),
    "uk": ("+1 кадр", "+2 кадри", "+5 кадрів", "+21 кадр"),
    "kk": ("+1 кадр", "+2 кадр", "+5 кадр", "+21 кадр"),
    "es": ("+1 fotograma", "+2 fotogramas", "+5 fotogramas", "+21 fotogramas"),
    "de": ("+1 Frame", "+2 Frames", "+5 Frames", "+21 Frames"),
}
LEVEL_UP = {
    "en": "New level: 3",
    "ru": "Новый уровень: 3",
    "uk": "Новий рівень: 3",
    "kk": "Жаңа деңгей: 3",
    "es": "Nuevo nivel: 3",
    "de": "Neues Level: 3",
}


class FormatterTestCase(TestCase):
    def setUp(self):
        self.ivan = User.objects.create_user(username="ivan", email="ivan@mail.test")
        self.erkhan = User.objects.create_user(username="erkhan", email="erkhan@mail.test")
        self.mask = Movie.objects.create(name="The Mask", year=1994)
        self.review = Review.objects.create(user=self.ivan, movie=self.mask, rating=Decimal("9.0"),
                                            avg_rating=Decimal("9.0"), text="Jim Carrey at his best")
        self.added = []

    def tearDown(self):
        for kind in self.added:
            NotificationFormatter.registry.pop(kind, None)

    def note(self, kind, **kwargs):
        return Notification.objects.create(recipient=self.ivan, kind=kind, **kwargs)

    def reply(self, actor=True):
        return self.note("reply", actor=self.erkhan if actor else None, review=self.review)

    def text(self, notification, language="en"):
        with translation.override(language):
            return NotificationFormatter.for_notification(notification).text()


class StructureTests(FormatterTestCase):
    def test_the_base_class_is_abstract(self):
        with self.assertRaises(TypeError):
            NotificationFormatter(self.reply())

    def test_subclasses_register_themselves_by_kind(self):
        registry = NotificationFormatter.registry
        for kind, cls in (("reply", ReplyFormatter), ("frames", FramesFormatter), ("level_up", LevelUpFormatter)):
            with self.subTest(kind=kind):
                self.assertIs(registry.get(kind), cls)

    def test_every_model_kind_has_a_formatter(self):
        self.assertLessEqual(set(Notification.Kind.values), set(NotificationFormatter.registry))

    def test_for_notification_picks_the_class_of_the_kind(self):
        cases = ((self.reply(), ReplyFormatter), (self.note("frames", amount=100), FramesFormatter),
                 (self.note("level_up", amount=2), LevelUpFormatter))
        for notification, cls in cases:
            with self.subTest(kind=notification.kind):
                formatter = NotificationFormatter.for_notification(notification)
                self.assertIsInstance(formatter, cls)
                self.assertIs(formatter.notification, notification)

    def test_an_unknown_kind_raises_a_lookup_error_naming_the_kind(self):
        with self.assertRaises(UnknownNotificationKind) as raised:
            NotificationFormatter.for_notification(self.note("badge"))
        self.assertIsInstance(raised.exception, LookupError)
        self.assertIn("badge", str(raised.exception))

    def test_a_new_kind_is_a_new_class_with_no_other_edit(self):
        class BirthdayFormatter(NotificationFormatter):
            kind = "birthday"

            def text(self):
                return f"RAFS is {self.notification.amount} today"

            def url(self):
                return None

        self.added.append("birthday")
        formatter = NotificationFormatter.for_notification(self.note("birthday", amount=54))
        self.assertIsInstance(formatter, BirthdayFormatter)
        self.assertEqual(formatter.text_parts(), [{"text": "RAFS is 54 today", "strong": False}])  # the default

    def test_revoked_frames_have_a_minus_and_lead_to_the_profile(self):
        formatter = NotificationFormatter.for_notification(self.note("frames_revoked", amount=100))
        self.assertIn("-100", formatter.text())
        self.assertEqual(formatter.url(), reverse("profile", kwargs={"username": "ivan"}))

    def test_a_subclass_needs_its_own_kind_and_both_methods(self):
        with self.assertRaises(TypeError):
            class NoKind(NotificationFormatter):
                def text(self):
                    return ""

                def url(self):
                    return ""
        with self.assertRaises(TypeError):
            class AnotherReply(NotificationFormatter):
                kind = "reply"

                def text(self):
                    return ""

                def url(self):
                    return ""
        self.assertIs(NotificationFormatter.registry["reply"], ReplyFormatter)  # not replaced

        class HalfDone(NotificationFormatter):
            kind = "half_done"

            def text(self):
                return "no link"

        self.added.append("half_done")
        with self.assertRaises(TypeError):
            HalfDone(self.reply())

    def test_as_dict_lives_in_the_base_class_only(self):
        for cls in (ReplyFormatter, FramesFormatter, LevelUpFormatter):
            self.assertNotIn("as_dict", cls.__dict__)


class TextTests(FormatterTestCase):
    def test_the_site_has_exactly_the_languages_tested_here(self):
        self.assertEqual({code for code, _ in settings.LANGUAGES}, set(LANGUAGES))

    def test_reply_in_every_language(self):
        notification = self.reply()
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual(self.text(notification, language), REPLY[language])

    def test_reply_parts_put_the_author_alone_in_bold(self):
        notification = self.reply()
        for language in LANGUAGES:
            with self.subTest(language=language), translation.override(language):
                formatter = NotificationFormatter.for_notification(notification)
                parts = formatter.text_parts()
                self.assertEqual("".join(part["text"] for part in parts), formatter.text())
                self.assertEqual([part["text"] for part in parts if part["strong"]], ["erkhan"])

    def test_reply_without_an_author_in_every_language(self):
        notification = self.reply(actor=False)  # the author deleted the account: actor is None
        for language in LANGUAGES:
            with self.subTest(language=language), translation.override(language):
                formatter = NotificationFormatter.for_notification(notification)
                self.assertEqual(formatter.text(), REPLY_ANONYMOUS[language])
                self.assertEqual(formatter.text_parts(), [{"text": REPLY_ANONYMOUS[language], "strong": False}])

    def test_frames_plural_forms_in_every_language(self):
        for language in LANGUAGES:
            for amount, expected in zip((1, 2, 5, 21), FRAMES[language]):
                with self.subTest(language=language, amount=amount):
                    self.assertEqual(self.text(self.note("frames", amount=amount), language), expected)
                    self.assertEqual(self.text(self.note("frames_revoked", amount=amount), language),
                                     expected.replace("+", "-"))

    def test_level_up_in_every_language(self):
        notification = self.note("level_up", amount=3)
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual(self.text(notification, language), LEVEL_UP[language])

    def test_links(self):
        reply = NotificationFormatter.for_notification(self.reply())
        movie_url = reverse("movies:detail", kwargs={"movie_id": self.mask.pk})
        self.assertEqual(reply.url(), f"{movie_url}?replies={self.review.pk}#review-{self.review.pk}")
        profile = reverse("profile", kwargs={"username": "ivan"})
        for kind in ("frames", "level_up"):
            with self.subTest(kind=kind):
                self.assertEqual(NotificationFormatter.for_notification(self.note(kind, amount=2)).url(), profile)

    def test_as_dict(self):
        notification = self.note("frames", amount=2)
        with translation.override("ru"):
            data = NotificationFormatter.for_notification(notification).as_dict()
        self.assertEqual(data, {
            "id": notification.pk,
            "kind": "frames",
            "text": "+2 кадра",
            "text_parts": [{"text": "+2 кадра", "strong": False}],
            "url": "/@ivan/",
            "is_read": False,
            "created_at": notification.created_at.isoformat(),
        })


class FormatAllTests(FormatterTestCase):
    def notifications(self):
        return (Notification.objects.filter(recipient=self.ivan)
                .select_related("actor", "review", "recipient").order_by("pk"))

    def test_keeps_the_order_and_skips_an_unknown_kind(self):
        self.note("level_up", amount=2)
        self.note("badge")
        self.reply()
        self.reply(actor=False)
        with self.assertLogs("notifications.formatters", "WARNING") as logs:
            data = format_all(self.notifications())
        self.assertEqual([item["kind"] for item in data], ["level_up", "reply", "reply"])
        self.assertIn("'badge'", logs.output[0])

    def test_queries_do_not_grow_with_the_list(self):
        def count() -> int:
            with CaptureQueriesContext(connection) as queries:
                format_all(self.notifications())
            return len(queries)

        for _ in range(2):
            self.reply()
            self.reply(actor=False)
            self.note("frames", amount=5)
            self.note("level_up", amount=2)
        small = count()
        for _ in range(10):
            self.reply()
            self.note("frames", amount=21)
            self.note("level_up", amount=3)
        self.assertEqual(small, 1)  # the list itself
        self.assertEqual(count(), small)
