from django.urls import path, include
from django.views.generic import TemplateView
from django.contrib import admin
from django.conf import settings
from django.conf.urls.static import static
from django.contrib.sitemaps.views import sitemap
from core.sitemaps import SITEMAPS, sitemap_index
from accounts import views as accounts_views
from movies import views as movies_views

urlpatterns = [
    path("sitemap.xml", sitemap_index, name="sitemap"),
    path("sitemap-<section>.xml", sitemap, {"sitemaps": SITEMAPS}, name="sitemap-section"),
    path("robots.txt", TemplateView.as_view(template_name="robots.txt", content_type="text/plain"), name="robots"),
    path("", include("core.urls")),
    path("i18n/", include("django.conf.urls.i18n")),
    path("movies/", include("movies.urls")),
    path("people/", include("movies.people_urls")),
    path("", include("feedback.urls")),
    path("", include("notifications.urls")),
    path(settings.ADMIN_URL_PATH, admin.site.urls),
    path('accounts/', include('django.contrib.auth.urls')),
    path('accounts/', include('accounts.urls')),
    path("@<str:username>/", accounts_views.profile, name="profile"),
    path("@<str:username>/reviews/", movies_views.user_reviews, name="user_reviews"),
    path("settings/", accounts_views.profile_settings, name="profile_settings"),
]

if settings.DEBUG:
    urlpatterns += static(
        settings.MEDIA_URL,
        document_root=settings.MEDIA_ROOT,
    )