"""RAFS has one dark interface: no light theme, no switch and no stored choice, also in the seasonal theme."""

from datetime import date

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


class DarkOnlySourcesTests(TestCase):
    def test_theme_script_is_gone_and_the_header_clears_the_old_choice(self):
        self.assertIsNone(finders.find("js/theme.js"))
        with open(finders.find("js/header.js"), encoding="utf-8") as stream:
            self.assertIn('localStorage.removeItem("rafs-theme")', stream.read())

    def test_policy_does_not_mention_the_theme_and_keeps_its_version(self):
        """A new version would show the consent notice again to everyone."""
        self.assertEqual((POLICY_VERSION, POLICY_DATE), ("1.1", date(2026, 12, 24)))
        self.assertNotIn("rafs-theme", self.client.get(reverse("core:privacy")).content.decode())
