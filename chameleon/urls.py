import logging

from chameleon_mailman import views as chameleon_mailman_views
from cms.sitemaps import CMSSitemap
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import REDIRECT_FIELD_NAME
from django.contrib.sitemaps.views import sitemap
from django.http import HttpResponseRedirect
from django.views import View
from django.views.generic import RedirectView, TemplateView
from django.urls import reverse, reverse_lazy, path, re_path, include
from user_news.views import OutageDetailView, OutageFeed, OutageListView

from allocations import views as allocations_views
from chameleon import os_login as chameleon_os_login
from chameleon import views as chameleon_views
from djangoRT import views as djangoRT_views

logger = logging.getLogger(__name__)


class AdminOIDCLogin(View):
    """Overrides default login view to perform login via OIDC."""

    def get(self, request, **kwargs):
        url = reverse("oidc_authentication_init")
        if REDIRECT_FIELD_NAME in request.GET:
            url += f"?{REDIRECT_FIELD_NAME}={request.GET[REDIRECT_FIELD_NAME]}"
        return HttpResponseRedirect(url)


urlpatterns = [
    # admin urls
    path("admin/login/", AdminOIDCLogin.as_view()),
    path(
        "admin/allocations/",
        include("allocations.urls", namespace="allocations_admin"),
    ),
    path(
        "admin/contact-users/",
        djangoRT_views.contact_users,
        name="admin_contact_users",
    ),
    path("admin/", admin.site.urls),
    # contrib urls
    path("oidc/", include("mozilla_django_oidc.urls")),
    path("terms/", include("termsandconditions.urls")),
    path(
        "sitemap.xml",
        sitemap,
        {"sitemaps": {"cmspages": CMSSitemap}},
        name="django.contrib.sitemaps.views.sitemap",
    ),
    # custom urls
    path("login/", chameleon_os_login.custom_login, name="login"),
    path("logout/", chameleon_os_login.custom_logout, name="logout"),
    path("register/", chameleon_views.OIDCRegisterView.as_view(), name="register"),
    # Legacy account endpoints
    path("user/", include("tas.urls", namespace="tas")),
    path("user/dashboard/", chameleon_views.dashboard, name="dashboard"),
    path("user/usage/", allocations_views.usage, name="usage"),
    path(
        "user/usage/<int:project_id>/",
        allocations_views.usage_history,
        name="usage_history",
    ),
    path(
        "feed.xml",
        RedirectView.as_view(permanent=True, url=reverse_lazy("user_news:feed")),
    ),
    path("user/outages/", OutageListView.as_view(), name="outage_list"),
    path("user/outages/rss/", OutageFeed(), name="outage_feed"),
    path(
        "user/outages/<slug:slug>/",
        OutageDetailView.as_view(),
        name="outage_detail",
    ),
    path("hardware/", include("g5k_discovery.urls", namespace="hardware")),
    # Edge hardware discovery
    path("edge/hardware/", chameleon_views.edge_hardware_discovery),
    # Unclear if this legacy route still needs to be supported
    path(
        "user/discovery/",
        RedirectView.as_view(permanent=True, url=reverse_lazy("hardware:discovery")),
    ),
    path("user/projects/", include("projects.urls", namespace="projects")),
    path("user/help/", include("djangoRT.urls", namespace="djangoRT")),
    path("api/balance_service/", include("balance_service.urls")),
    path(
        "api/allocations/summary/",
        allocations_views.allocations_summary,
        name="allocations_summary",
    ),
    path(
        "api/allocations/estimate/",
        allocations_views.allocations_estimate,
        name="allocations_estimate",
    ),
    path(
        "api/allocations/rates/",
        allocations_views.allocations_rates,
        name="allocations_rates",
    ),
    path("trovi-launcher/", include("trovi_launcher.urls")),
    # mailing list resource for mailman autosubscribe
    path(
        "mailman/new_members.txt",
        chameleon_mailman_views.mailman_export_list,
        name="mailman_export_list",
    ),
    # redirect blog to custom view for all paths under /blog, instead of internal blog app
    re_path(r"^blog/.*", chameleon_views.blog_redirect, name="blog_redirect"),
    # robots.txt
    path(
        "robots.txt",
        TemplateView.as_view(template_name="robots.txt", content_type="text/plain"),
    ),
    path("featured.json", chameleon_views.featured_json, name="featured_json"),
    path("header.html", chameleon_views.site_header, name="site_header"),
    path(
        "dataset/download/<int:dataset_id>",
        chameleon_views.download_dataset,
        name="download_dataset",
    ),
    path(
        "api/institutions/search/",
        chameleon_views.institution_search,
        name="institution_search",
    ),
    # cms urls — catch-all, must stay last
    path("", include("cms.urls")),
    # /appliances is bound to appliance_catalog app via CMS integration
    # /share is bound to sharing_portal app via CMS integration
    # /news is bound to user_news app via CMS integration
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
