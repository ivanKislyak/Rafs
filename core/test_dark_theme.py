"""RAFS has one dark interface: no light theme, no switch and no stored choice, also in the seasonal theme."""

from datetime import date
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.views.defaults import server_error

from accounts.models import User
from core.privacy import POLICY_DATE, POLICY_VERSION

GUEST_PAGES = ("core:home", "core:about", "movies:catalog", "movies:show_reviews", "feedback:page", "core:privacy",
               "login", "accounts:register")
MEMBER_PAGES = ("core:home", "movies:catalog", "profile_settings", "movies:library")


def own_css() -> dict[str, str]:
    """Path -> text of the project's stylesheets (not vendor files or installed packages)."""
    root = Path(settings.BASE_DIR)
    folders = [root / "static"] + [Path(config.path) / "static" for config in apps.get_app_configs()
                                   if Path(config.path).parent == root]
    return {str(path.relative_to(root)): path.read_text(encoding="utf-8")
            for folder in folders for path in folder.rglob("*.css") if "vendor" not in path.parts}


class DarkOnlyPagesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = User.objects.create_user(username="member", email="member@example.com",
                                               password="strongpassword123")

    def pages(self) -> dict[str, str]:
        """Page name -> HTML for a guest, for a signed-in user and for the 500 page."""
        html = {f"guest {name}": self.client.get(reverse(name)).content.decode() for name in GUEST_PAGES}
        self.client.force_login(self.member)
        html |= {f"member {name}": self.client.get(reverse(name)).content.decode() for name in MEMBER_PAGES}
        html["member profile"] = self.client.get(reverse("profile", args=["member"])).content.decode()
        html["404"] = self.client.get("/no-such-page/").content.decode()
        html["500"] = server_error(RequestFactory().get("/")).content.decode()
        return html

    def assert_no_theme_choice(self) -> None:
        for page, html in self.pages().items():
            with self.subTest(page=page):
                self.assertIn("css/base.css", html)
                # "data-theme" also covers the old data-theme-toggle button.
                for marker in ("data-theme", "theme-toggle", "js/theme.js", "Light theme", "Dark theme"):
                    self.assertNotIn(marker, html)

    def test_pages_have_no_theme_switch(self):
        self.assert_no_theme_choice()

    @override_settings(SITE_EVENT="halloween-2026")
    def test_seasonal_pages_have_no_theme_switch(self):
        self.assertIn('data-event="halloween-2026"', self.client.get(reverse("core:home")).content.decode())
        self.assert_no_theme_choice()

    def test_pages_are_declared_dark_before_the_stylesheets(self):
        """The browser reads the meta tag before any CSS, so there is no white flash while the page loads."""
        for page, html in self.pages().items():
            with self.subTest(page=page):
                meta = '<meta name="color-scheme" content="dark">'
                self.assertEqual(html.count(meta), 1)
                self.assertLess(html.index(meta), html.index('rel="stylesheet"'))


class DarkOnlySourcesTests(TestCase):
    def test_own_css_has_no_rules_for_a_theme_attribute(self):
        css = own_css()
        # Without this the loop could silently check nothing.
        self.assertLessEqual({"static/css/base.css", "static/css/halloween.css"}, set(css))
        for path, text in css.items():
            with self.subTest(path=path):
                self.assertNotIn("[data-theme", text)

    def test_color_scheme_is_set_once(self):
        declared = [path for path, text in own_css().items() for _ in range(text.count("color-scheme:"))]
        self.assertEqual(declared, ["static/css/base.css"])
        self.assertIn("color-scheme: dark;", own_css()["static/css/base.css"])

    def test_theme_script_is_gone_and_the_header_clears_the_old_choice(self):
        self.assertIsNone(finders.find("js/theme.js"))
        with open(finders.find("js/header.js"), encoding="utf-8") as stream:
            self.assertIn('localStorage.removeItem("rafs-theme")', stream.read())

    def test_policy_does_not_mention_the_theme_and_keeps_its_version(self):
        """A new version would show the consent notice again to everyone."""
        self.assertEqual((POLICY_VERSION, POLICY_DATE), ("1.1", date(2026, 12, 24)))
        self.assertNotIn("rafs-theme", self.client.get(reverse("core:privacy")).content.decode())
