from django.contrib.sitemaps import Sitemap
from django.contrib.sitemaps.views import x_robots_tag
from django.core.cache import cache
from django.http import HttpRequest
from django.template.response import TemplateResponse
from django.urls import reverse

from movies.models import Movie
from movies.services.people import indexable_person_ids
from core.seo import PUBLIC_DOMAIN, PUBLIC_ORIGIN


class PublicSitemap(Sitemap):
    protocol = "https"

    def get_domain(self, site=None):
        # Django's RequestSite otherwise uses the requesting host (e.g. localhost).
        return PUBLIC_DOMAIN


class StaticSitemap(PublicSitemap):
    def items(self):
        return ["core:home", "core:about", "movies:catalog",
                "movies:show_reviews", "core:leaderboard", "core:community_guidelines", "core:privacy"]

    def location(self, item):
        return reverse(item)


class MovieSitemap(PublicSitemap):
    def items(self):
        # Primary keys only: a page holds up to `limit` titles, model instances would be wasted.
        return Movie.objects.order_by("pk").values_list("pk", flat=True)

    def location(self, pk):
        # reverse() once per page, not per title: a page of 50 000 is then about three times faster.
        if not hasattr(self, "_template"):
            self._template = reverse("movies:detail", kwargs={"movie_id": 918273645}).replace("918273645", "{}")
        return self._template.format(pk)


class PeopleSitemap(PublicSitemap):
    """Only person pages worth indexing (movies.services.people.is_indexable); the rest carry noindex."""

    CACHE_KEY = "sitemap:people:v1"
    CACHE_SECONDS = 6 * 3600  # the list takes about a second on 190 000 people; photos arrive in batches

    def items(self):
        ids = cache.get(self.CACHE_KEY)
        if ids is None:
            ids = indexable_person_ids()
            cache.set(self.CACHE_KEY, ids, self.CACHE_SECONDS)
        return ids

    def location(self, pk):
        if not hasattr(self, "_template"):
            self._template = reverse("people:detail", kwargs={"person_id": 918273645}).replace("918273645", "{}")
        return self._template.format(pk)


SITEMAPS = {
    "static": StaticSitemap,
    "movies": MovieSitemap,
    "people": PeopleSitemap,
}


@x_robots_tag
def sitemap_index(request: HttpRequest, sitemaps: dict[str, type[Sitemap]] = SITEMAPS) -> TemplateResponse:
    """/sitemap.xml: one entry per section page, always on the public origin.

    A sitemap holds at most Sitemap.limit (50 000) addresses, so a section larger than that is split
    into ?p=2, ?p=3 … pages, each listed here. django.contrib.sitemaps.views.index would build these
    addresses from the requesting host (localhost behind the proxy), hence this small copy.
    """
    entries = []
    for section, sitemap_class in sitemaps.items():
        site = sitemap_class()
        location = PUBLIC_ORIGIN + reverse("sitemap-section", kwargs={"section": section})
        entries.append({"location": location, "last_mod": None})
        entries += [{"location": f"{location}?p={page}", "last_mod": None}
                    for page in range(2, site.paginator.num_pages + 1)]
    return TemplateResponse(request, "sitemap_index.xml", {"sitemaps": entries}, content_type="application/xml")
