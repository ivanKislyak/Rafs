"""Privacy: no third-party trackers or CDNs, the /privacy/ page, consent at sign-up."""

import inspect
from datetime import date, timedelta

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core import mail
from django.core.cache import cache
from django.core.management import get_commands
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone, translation

from accounts.models import User
from core.privacy import CONTACT_EMAIL, POLICY_DATE, POLICY_VERSION
from feedback.models import Feedback
from feedback.tasks import send_feedback_email
from notifications.tasks import cleanup_read_notifications

BOOTSTRAP = "vendor/bootstrap-5.0.2/bootstrap.min.css"
THIRD_PARTY = ("googletagmanager", "google-analytics", "gtag(", "dataLayer", "cdn.jsdelivr.net")


class NoTrackingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_pages_load_no_analytics_or_cdn(self):
        for name in ("core:home", "core:about", "core:community_guidelines", "movies:catalog",
                     "accounts:register", "login", "feedback:page", "core:privacy"):
            with self.subTest(page=name):
                html = self.client.get(reverse(name)).content.decode()
                for marker in THIRD_PARTY:
                    self.assertNotIn(marker, html)
                self.assertIn(f'href="/static/{BOOTSTRAP}"', html)

    def test_bootstrap_and_its_source_map_are_local(self):
        # ManifestStaticFilesStorage follows the sourceMappingURL: collectstatic fails without the map.
        self.assertIsNotNone(finders.find(BOOTSTRAP))
        self.assertIsNotNone(finders.find(BOOTSTRAP + ".map"))


class PrivacyPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def get(self, language: str) -> str:
        response = self.client.get(reverse("core:privacy"), HTTP_ACCEPT_LANGUAGE=language)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_page_opens_in_every_language_with_operator_contact_and_version(self):
        for language, _name in settings.LANGUAGES:
            with self.subTest(language=language):
                html = self.get(language)
                self.assertIn(f'href="mailto:{CONTACT_EMAIL}"', html)
                self.assertIn(POLICY_VERSION, html)
                self.assertIn('rel="canonical" href="https://rafs.app/privacy/"', html)
                for name in ("sessionid", "csrftoken", "django_language", "messages", "rafs-theme"):
                    self.assertIn(f"<code>{name}</code>", html)

    def test_english_and_russian_texts_are_complete(self):
        english, russian = self.get("en"), self.get("ru")
        self.assertIn("Ivan Kislyak, Astana, Kazakhstan", english)
        self.assertIn("Иван Кисляк, Астана, Казахстан", russian)
        with translation.override("ru"):
            # Every heading of the page is translated, not left in English.
            for heading in ("Who is responsible for your data", "What data we collect and why",
                            "What other people can see", "Cookies and browser storage", "Who receives your data",
                            "Where and how long data is kept", "How to get, correct or delete your data",
                            "Changes to this policy"):
                self.assertNotEqual(translation.gettext(heading), heading)
                self.assertIn(translation.gettext(heading), russian)

    def test_age_storage_logs_backups_and_answer_time_are_stated(self):
        russian = self.get("ru")
        for text in ("Сайт предназначен для людей от 16 лет.", "на сервере RAFS в Астане, Казахстан",
                     "Журнал веб-сервера хранится 14 дней", "Вашего IP-адреса в этих журналах нет",
                     "журнал приложения – 30 дней", "храним её на том же сервере 30 дней",
                     "Последние 7 копий сохраняются всегда", "в течение 15 рабочих дней",
                     "обычно до 30 дней, пока эти копии не удалятся", "ссылки для восстановления пароля",
                     "могут обрабатываться за пределами Казахстана", "принимает письма на адрес hello@rafs.app",
                     "Cloudflare, Resend и Google – иностранные компании",
                     "попадают в почтовый ящик оператора в Gmail, и Google их хранит",
                     "Google Analytics и других сервисов Google на сайте нет",
                     "Сообщение приходит нам письмом на hello@rafs.app"):
            self.assertIn(text, russian)
        # The page promises password reset by email and deletion on request: both must exist.
        self.assertEqual(reverse("password_reset"), "/accounts/password_reset/")
        self.assertIn("erase_user", get_commands())

    def test_edition_1_1_names_the_new_traffic_path_in_every_language(self):
        """Since 23 December 2026: visitor -> VPS in Almaty -> server in Astana, Cloudflare only as a fallback."""
        self.assertEqual((POLICY_VERSION, POLICY_DATE), ("1.1", date(2026, 12, 24)))
        paragraphs = ("<strong>Technical data.</strong>", "<strong>Servercore.</strong>",
                      "<strong>Cloudflare.</strong>", "Data is kept in the database", "<strong>Server logs.</strong>",
                      "<strong>Backups.</strong>")
        english = self.get("en")
        for text in paragraphs:
            self.assertIn(text, english)
        self.assertNotIn("All traffic to rafs.app passes through Cloudflare", english)
        for language, _name in settings.LANGUAGES:
            if language == "en":
                continue
            with self.subTest(language=language):
                html = self.get(language)
                self.assertIn("<strong>Servercore.</strong>", html)
                # An untranslated paragraph would fall back to English.
                for text in ("Traffic to rafs.app normally passes", "During a failure or an attack",
                             "The server in Almaty records", "investigate failures and attacks",
                             "The server in Almaty keeps only", "including failed sign-in records"):
                    self.assertIn(text, " ".join(english.split()))
                    self.assertNotIn(text, html)

    def test_russian_text_says_where_ip_addresses_are_logged(self):
        russian = self.get("ru")
        for text in ("арендованный у хостинг-провайдера Servercore в Алматы, Казахстан",
                     "При сбое или атаке трафик к rafs.app может временно идти через Cloudflare",
                     "ваш IP-адрес, определённую по нему страну", "Эти записи хранятся 7 дней",
                     "На сервере в Алматы хранится только журнал запросов",
                     "записи о неудачных попытках входа с IP-адресом, остаются в резервных копиях"):
            self.assertIn(text, russian)
        self.assertNotIn("Весь трафик к rafs.app проходит через Cloudflare", russian)

    def test_footer_links_to_the_policy(self):
        html = self.client.get(reverse("core:home")).content.decode()
        self.assertIn(f'href="{reverse("core:privacy")}"', html)

    def test_terms_on_the_page_match_the_code(self):
        """The page states these lifetimes and names: change the page together with the settings."""
        self.assertEqual(settings.SESSION_COOKIE_NAME, "sessionid")
        self.assertEqual(settings.SESSION_COOKIE_AGE, 365 * 24 * 3600)
        self.assertTrue(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertEqual(settings.CSRF_COOKIE_NAME, "csrftoken")
        self.assertEqual(settings.CSRF_COOKIE_AGE, 31449600)  # 52 weeks
        self.assertEqual(settings.LANGUAGE_COOKIE_NAME, "django_language")
        self.assertIsNone(settings.LANGUAGE_COOKIE_AGE)  # a browser-session cookie
        self.assertEqual(settings.AXES_COOLOFF_TIME, timedelta(minutes=15))
        # Expired failed sign-ins are deleted by the database handler on the next sign-in, failure or sign-out,
        # not by a timer (that would be AXES_USE_ATTEMPT_EXPIRATION): the page says exactly this.
        self.assertEqual(settings.AXES_HANDLER, "axes.handlers.database.AxesDatabaseHandler")
        self.assertFalse(settings.AXES_USE_ATTEMPT_EXPIRATION)
        self.assertEqual(CONTACT_EMAIL, settings.FEEDBACK_EMAIL)
        self.assertEqual(inspect.signature(cleanup_read_notifications).parameters["days"].default, 90)
        theme_js = finders.find("js/theme.js")
        with open(theme_js, encoding="utf-8") as stream:
            self.assertIn('const storageKey = "rafs-theme"', stream.read())
        longest = {"min": 60, "hour": 3600, "day": 86400}
        windows = [longest[rate.split("/")[1]] for rate in settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"].values()]
        self.assertLessEqual(max(windows), 24 * 3600)


class SignUpConsentTests(TestCase):
    URL = reverse("accounts:register")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def payload(self, **extra: str) -> dict[str, str]:
        return {"username": "newcomer", "email": "newcomer@example.com",
                "password1": "strongpassword123", "password2": "strongpassword123", **extra}

    def test_checkbox_is_required_unchecked_and_links_to_the_policy(self):
        html = self.client.get(self.URL).content.decode()
        self.assertInHTML('<input type="checkbox" name="privacy_consent" id="id_privacy_consent" required>', html)
        self.assertIn(f'href="{reverse("core:privacy")}"', html)
        russian = self.client.get(self.URL, HTTP_ACCEPT_LANGUAGE="ru").content.decode()
        self.assertIn("в том числе на их передачу за пределы Казахстана", russian)

    def test_sign_up_without_consent_is_refused_on_the_server(self):
        for payload in (self.payload(), self.payload(privacy_consent="")):
            with self.subTest(payload=payload):
                response = self.client.post(self.URL, payload)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(User.objects.filter(username="newcomer").exists())
                self.assertContains(response, "To create an account, agree to the processing of your personal data")

    def test_sign_up_with_consent_saves_its_date_and_policy_version(self):
        before = timezone.now()
        response = self.client.post(self.URL, self.payload(privacy_consent="on"))
        self.assertRedirects(response, reverse("movies:catalog"), fetch_redirect_response=False)
        user = User.objects.get(username="newcomer")
        self.assertEqual(user.privacy_policy_version, POLICY_VERSION)
        self.assertIsNotNone(user.privacy_accepted_at)
        self.assertGreaterEqual(user.privacy_accepted_at, before)
        self.assertLessEqual(user.privacy_accepted_at, timezone.now())

    def test_users_from_before_the_consent_are_not_blocked(self):
        old = User.objects.create_user(username="veteran", email="veteran@example.com", password="strongpassword123")
        self.assertIsNone(old.privacy_accepted_at)
        self.assertIsNone(old.privacy_policy_version)
        response = self.client.post(reverse("login"), {"username": "veteran", "password": "strongpassword123"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get(reverse("core:home")).status_code, 200)
        self.assertEqual(self.client.get(reverse("profile_settings")).status_code, 200)


class FeedbackPrivacyNoteTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_guest_sees_the_note_with_a_policy_link(self):
        html = self.client.get(reverse("feedback:page")).content.decode()
        self.assertIn('class="feedback-hint feedback-privacy"', html)
        self.assertIn(f'<a href="{reverse("core:privacy")}">privacy policy</a>', html)
        self.assertNotIn('type="checkbox"', html)  # sending the message is the consent, no separate box
        russian = self.client.get(reverse("feedback:page"), HTTP_ACCEPT_LANGUAGE="ru").content.decode()
        self.assertIn("Отправляя сообщение, вы соглашаетесь на обработку вашего адреса почты и текста сообщения, "
                      "в том числе за пределами Казахстана", russian)

    def test_feedback_is_emailed_to_the_address_the_policy_names(self):
        """/privacy/: feedback reaches CONTACT_EMAIL with the message, page, email and, if signed in, username."""
        user = User.objects.create_user(username="member", email="member@example.com", password="strongpassword123")
        feedback = Feedback.objects.create(user=user, email=user.email, message="Broken poster", page_url="/movies/")
        send_feedback_email(feedback.pk)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [CONTACT_EMAIL])
        for text in ("Broken poster", "/movies/", "member", "member@example.com"):
            self.assertIn(text, mail.outbox[0].body)

    def test_signed_in_user_has_no_email_field_and_no_note(self):
        user = User.objects.create_user(username="member", email="member@example.com", password="strongpassword123")
        self.client.force_login(user)
        html = self.client.get(reverse("feedback:page")).content.decode()
        self.assertNotIn("feedback-privacy", html)
