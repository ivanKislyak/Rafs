"""Logos: SVG files in the header, the 500 page, the About page and the footer, one footer logo per theme."""

import re

from django.contrib.staticfiles import finders
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.views.defaults import server_error

FOOTER = {"footer-logo--dark": "images/kk-logo.svg", "footer-logo--light": "images/kk-logo-light.svg"}
HALLOWEEN_FOOTER = {
    "footer-logo--dark": "images/kk-logo-halloween.svg",
    "footer-logo--light": "images/kk-logo-halloween-light.svg",
}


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

    def test_footer_has_one_logo_per_theme(self):
        html = self.client.get(reverse("core:home")).content.decode()
        footer = {cls.split()[1]: src for cls, src in images(html) if cls.startswith("footer-logo")}
        self.assertEqual(footer, FOOTER)
        self.assert_files_exist(footer.values())

    @override_settings(SITE_EVENT="halloween-2026")
    def test_halloween_footer_has_its_own_logo_per_theme(self):
        html = self.client.get(reverse("core:home")).content.decode()
        seasonal = {cls.split()[1]: src for cls, src in images(html) if "halloween-art" in cls.split()
                    and cls.startswith("footer-logo")}
        self.assertEqual(seasonal, HALLOWEEN_FOOTER)
        self.assert_files_exist(seasonal.values())

    def test_the_light_variant_differs_only_by_the_front_letter(self):
        for dark, light in ((FOOTER["footer-logo--dark"], FOOTER["footer-logo--light"]),
                            (HALLOWEEN_FOOTER["footer-logo--dark"], HALLOWEEN_FOOTER["footer-logo--light"])):
            with self.subTest(light=light):
                with open(finders.find(dark)) as dark_file, open(finders.find(light)) as light_file:
                    dark_svg, light_svg = dark_file.read(), light_file.read()
                self.assertIn('fill="white"', dark_svg)
                self.assertNotIn('fill="white"', light_svg)
                self.assertEqual(re.sub(r'fill="[^"]*"', "", dark_svg), re.sub(r'fill="[^"]*"', "", light_svg))
