from django.urls import path, include
from .privacy import CONTACT_EMAIL, POLICY_DATE, POLICY_VERSION
from .views import HomePageView, PrivacyNoticeAPIView, leaderboard
from django.views.generic import TemplateView

app_name = "core"

urlpatterns = [
    path("", HomePageView.as_view(), name="home"),
    path('i18n/', include('django.conf.urls.i18n')),
    path("leaders/", leaderboard, name="leaderboard"),
    path("about_site/", TemplateView.as_view(template_name="core/about_site.html"), name="about"),
    path(
        "community-guidelines/",
        TemplateView.as_view(template_name="core/community_guidelines.html"),
        name="community_guidelines",
    ),
    path(
        "privacy/",
        TemplateView.as_view(
            template_name="core/privacy.html",
            extra_context={"policy_version": POLICY_VERSION, "policy_date": POLICY_DATE, "contact_email": CONTACT_EMAIL},
        ),
        name="privacy",
    ),
    path("privacy/notice/", PrivacyNoticeAPIView.as_view(), name="privacy_notice"),
]
