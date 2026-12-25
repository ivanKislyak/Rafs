"""Logos: SVG files in the header, the 500 page, the About page and the footer."""

import re

from django.contrib.staticfiles import finders
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.views.defaults import server_error

FOOTER_LOGO = "images/kk-logo.svg"
SEASONAL_FOOTER_LOGO = "images/kk-logo-halloween.svg"


def images(html: str) -> list[tuple[str, str]]:
    """(class, src) of every <img> of the page."""
    return [(match["cls"], match["src"]) for match in re.finditer(
        r'<img\s+class="(?P<cls>[^"]*)"\s+src="/static/(?P<src>[^"]+)"', html)]


class LogoTests(TestCase):
    def assert_files_exist(self, paths):
        for path in paths:
            with self.subTest(path=path):
                self.assertIsNotNone(finders.find(path), f"{path} is not in static")

    def test_header_and_about_use_the_svg_logos(self):
        html = self.client.get(reverse("core:about")).content.decode()
        sources = [src for _cls, src in images(html)]
        for path in ("images/def_rafs_logo.svg", "images/red_gl_rafs_logo.svg", "images/blue_gl_rafs_logo.svg"):
            self.assertIn(path, sources)
        self.assertEqual(sources.count("images/def_rafs_logo.svg"), 2)  # header and the About heading
        self.assertNotIn(".png", " ".join(src for src in sources if "rafs_logo" in src))
        self.assert_files_exist(sources)

    def test_500_page_uses_the_svg_logos(self):
        html = server_error(RequestFactory().get("/")).content.decode()
        sources = [src for _cls, src in images(html)]
        self.assertEqual(sorted(sources), ["images/blue_gl_rafs_logo.svg", "images/def_rafs_logo.svg",
                                           "images/red_gl_rafs_logo.svg"])
        self.assert_files_exist(sources)

    def footer_logos(self) -> dict[str, str]:
        html = self.client.get(reverse("core:home")).content.decode()
        return {src: cls for cls, src in images(html) if cls.startswith("footer-logo")}

    def test_footer_has_one_logo(self):
        self.assertEqual(self.footer_logos(), {FOOTER_LOGO: "footer-logo"})
        self.assert_files_exist([FOOTER_LOGO])

    @override_settings(SITE_EVENT="halloween-2026")
    def test_seasonal_footer_hides_the_usual_logo_and_shows_its_own(self):
        self.assertEqual(self.footer_logos(), {FOOTER_LOGO: "footer-logo",
                                               SEASONAL_FOOTER_LOGO: "footer-logo halloween-art"})
        self.assert_files_exist([FOOTER_LOGO, SEASONAL_FOOTER_LOGO])
        with open(finders.find("css/halloween.css"), encoding="utf-8") as stream:
            css = stream.read()
        # Only .halloween-art stays visible while the event is on; base.css hides it the rest of the time.
        self.assertRegex(css, r'\.footer-logo:not\(\.halloween-art\) \{\s*display: none;')
        self.assertRegex(css, r'html\[data-event="halloween-2026"\] \.halloween-art \{\s*display: block;')

    def test_light_logos_are_gone(self):
        for path in ("images/kk-logo-light.svg", "images/kk-logo-halloween-light.svg"):
            with self.subTest(path=path):
                self.assertIsNone(finders.find(path))
