"""Privacy: no third-party trackers or CDNs, the /privacy/ page, consent at sign-up."""

from django.contrib.staticfiles import finders
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

BOOTSTRAP = "vendor/bootstrap-5.0.2/bootstrap.min.css"
THIRD_PARTY = ("googletagmanager", "google-analytics", "gtag(", "dataLayer", "cdn.jsdelivr.net")


class NoTrackingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_pages_load_no_analytics_or_cdn(self):
        for name in ("core:home", "core:about", "core:community_guidelines", "movies:catalog",
                     "accounts:register", "login", "feedback:page"):
            with self.subTest(page=name):
                html = self.client.get(reverse(name)).content.decode()
                for marker in THIRD_PARTY:
                    self.assertNotIn(marker, html)
                self.assertIn(f'href="/static/{BOOTSTRAP}"', html)

    def test_bootstrap_and_its_source_map_are_local(self):
        # ManifestStaticFilesStorage follows the sourceMappingURL: collectstatic fails without the map.
        self.assertIsNotNone(finders.find(BOOTSTRAP))
        self.assertIsNotNone(finders.find(BOOTSTRAP + ".map"))
