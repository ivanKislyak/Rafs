"""Security settings: SECRET_KEY, headers, the browsable API and the admin URL.

settings.py is evaluated once, when Django starts, so most tests here run the file
again as a separate module with a chosen environment (see load_settings). That way
the production branch (DEBUG=False) is tested even when the test run itself uses DEBUG.
"""

import importlib
import importlib.util
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings
from django.urls import clear_url_caches, reverse
from django.utils.module_loading import import_string
from rest_framework.views import APIView

from feedback.models import Feedback
from feedback.tasks import feedback_email_body

SETTINGS_FILE = Path(settings.BASE_DIR) / "config" / "settings.py"
PRODUCTION = {"DJANGO_DEBUG": "False", "SECRET_KEY": "a-production-like-secret-key-" + "x" * 30}


def load_settings(env: dict[str, str], argv: tuple[str, ...] = ("manage.py", "runserver")) -> ModuleType:
    """Run config/settings.py with exactly this environment and command line, ignoring .env."""
    spec = importlib.util.spec_from_file_location("settings_under_test", SETTINGS_FILE)
    module = importlib.util.module_from_spec(spec)
    with patch.dict("os.environ", env, clear=True), patch("sys.argv", list(argv)), patch("dotenv.load_dotenv"):
        spec.loader.exec_module(module)
    return module


class SecretKeySettingsTests(TestCase):
    def test_production_without_secret_key_refuses_to_start(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertRaisesMessage(ImproperlyConfigured, "SECRET_KEY is not set"):
                    load_settings({**PRODUCTION, "SECRET_KEY": value})

    def test_production_uses_the_key_from_the_environment(self):
        self.assertEqual(load_settings(PRODUCTION).SECRET_KEY, PRODUCTION["SECRET_KEY"])

    def test_debug_and_tests_get_a_random_key_instead_of_a_fixed_one(self):
        cases = {
            "debug": ({"DJANGO_DEBUG": "True"}, ("manage.py", "runserver")),
            "tests": ({"DJANGO_DEBUG": "False"}, ("manage.py", "test")),
        }
        for name, (env, argv) in cases.items():
            with self.subTest(name):
                first, second = load_settings(env, argv).SECRET_KEY, load_settings(env, argv).SECRET_KEY
                self.assertGreaterEqual(len(first), 50)
                self.assertNotEqual(first, second)
                self.assertNotIn("insecure", first)


class SecurityHeaderSettingsTests(TestCase):
    def test_production_sends_conservative_hsts_and_strict_headers(self):
        production = load_settings(PRODUCTION)
        self.assertEqual(production.SECURE_HSTS_SECONDS, 3600)
        self.assertFalse(production.SECURE_HSTS_INCLUDE_SUBDOMAINS)
        self.assertFalse(production.SECURE_HSTS_PRELOAD)
        self.assertTrue(production.SECURE_CONTENT_TYPE_NOSNIFF)
        self.assertEqual(production.SECURE_REFERRER_POLICY, "strict-origin-when-cross-origin")
        self.assertEqual(production.X_FRAME_OPTIONS, "DENY")

    def test_hsts_can_be_raised_from_the_environment(self):
        self.assertEqual(load_settings({**PRODUCTION, "SECURE_HSTS_SECONDS": "86400"}).SECURE_HSTS_SECONDS, 86400)

    def test_debug_never_pins_the_browser_to_https(self):
        self.assertFalse(hasattr(load_settings({"DJANGO_DEBUG": "True"}), "SECURE_HSTS_SECONDS"))

    def test_https_response_carries_the_headers(self):
        production = load_settings(PRODUCTION)
        names = ("SECURE_HSTS_SECONDS", "SECURE_HSTS_INCLUDE_SUBDOMAINS", "SECURE_HSTS_PRELOAD",
                 "SECURE_CONTENT_TYPE_NOSNIFF", "SECURE_REFERRER_POLICY", "X_FRAME_OPTIONS")
        with override_settings(**{name: getattr(production, name) for name in names}):
            response = self.client.get(reverse("robots"), secure=True)
        self.assertEqual(response["Strict-Transport-Security"], "max-age=3600")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertEqual(response["X-Frame-Options"], "DENY")


class BrowsableAPITests(TestCase):
    BROWSABLE = "rest_framework.renderers.BrowsableAPIRenderer"

    def test_browsable_api_only_in_debug(self):
        production = load_settings(PRODUCTION).REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]
        debug = load_settings({"DJANGO_DEBUG": "True"}).REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]
        self.assertEqual(production, ["rest_framework.renderers.JSONRenderer"])
        self.assertIn(self.BROWSABLE, debug)

    def test_production_api_answers_a_browser_with_json(self):
        renderers = [import_string(path) for path in load_settings(PRODUCTION).REST_FRAMEWORK["DEFAULT_RENDERER_CLASSES"]]
        user = get_user_model().objects.create_user(username="api-reader", email="api-reader@example.com")
        self.client.force_login(user)
        # DRF copies the renderer list onto APIView when it is imported, so swap it there.
        with patch.object(APIView, "renderer_classes", renderers):
            html = self.client.get(reverse("accounts:me"), HTTP_ACCEPT="text/html,application/xhtml+xml,*/*;q=0.8")
            forced = self.client.get(reverse("accounts:me"), {"format": "api"})
        self.assertEqual(html.status_code, 200)
        self.assertEqual(html["Content-Type"], "application/json")
        self.assertEqual(forced.status_code, 404)


@contextmanager
def admin_mounted_at(path: str) -> Iterator[None]:
    """Rebuild the URLconf as if the site had started with ADMIN_URL_PATH=path."""
    import config.urls

    try:
        with override_settings(ADMIN_URL_PATH=path):
            importlib.reload(config.urls)
            clear_url_caches()
            yield
    finally:
        importlib.reload(config.urls)
        clear_url_caches()


class AdminURLPathTests(TestCase):
    def test_default_is_not_the_well_known_admin_path(self):
        self.assertEqual(load_settings(PRODUCTION).ADMIN_URL_PATH, "rafs-staff/")

    def test_value_is_normalised_to_one_trailing_slash(self):
        for raw, expected in {"door-42": "door-42/", "/door-42/": "door-42/", " team/panel// ": "team/panel/"}.items():
            with self.subTest(raw=raw):
                self.assertEqual(load_settings({**PRODUCTION, "ADMIN_URL_PATH": raw}).ADMIN_URL_PATH, expected)

    def test_empty_value_is_refused(self):
        for raw in ("", "/", "  "):
            with self.subTest(raw=raw), self.assertRaisesMessage(ImproperlyConfigured, "ADMIN_URL_PATH"):
                load_settings({**PRODUCTION, "ADMIN_URL_PATH": raw})

    def test_admin_lives_only_at_the_configured_path(self):
        admin = get_user_model().objects.create_superuser(username="boss", email="boss@example.com", password="x")
        self.client.force_login(admin)
        with admin_mounted_at("door-42/"):
            self.assertEqual(reverse("admin:index"), "/door-42/")
            self.assertEqual(self.client.get("/door-42/").status_code, 200)
            self.assertEqual(self.client.get("/admin/").status_code, 404)

    def test_feedback_email_links_to_the_configured_admin(self):
        feedback = Feedback.objects.create(kind="bug", message="Broken poster", email="guest@example.com")
        with admin_mounted_at("door-42/"):
            body = feedback_email_body(feedback)
        self.assertIn(f"https://rafs.app/door-42/feedback/feedback/{feedback.pk}/change/", body)
