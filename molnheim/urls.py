# Modified for Molnheim.
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.views.generic import TemplateView
from django.urls import include, path, re_path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerSplitView,
)
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import api_view
from rest_framework.exceptions import NotFound

from appsettings import mail
from appsettings.setup import hide as hide_setup
from appsettings.views import appsettings, watch_hardware
from computes import cluster
from storages.views import storage_pools
from console.views import console
from molnheim.metrics import metrics
from instances import export, forecast, remediation, rule_views, services, tuning, usage_report, workspace
from instances.attention import acknowledge_many, acknowledge_snapshots, acknowledge_unwritten, attention
from instances.snooze import show_again, snooze
from instances.dashboard import alarms, dashboard, diagnostics
from operations import views as operations_views
from operations import webpush


@extend_schema(exclude=True)
@api_view(["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"])
def api_not_found(request):
    """An API URL that names nothing: JSON, after the API's authentication, as
    every other API answer. Only one with a trailing slash: one without is
    redirected to it first."""
    raise NotFound


urlpatterns = [
    path("storage-pools/", storage_pools, name="storage_pools"),
    path("tuning/", tuning.tuning, name="tuning"),
    path("tuning/usage.csv", export.usage, name="export_usage"),
    path("tuning/services/", services.overview, name="services"),
    path("tuning/usage/", usage_report.report, name="usage_report"),
    path("tuning/usage/month.csv", usage_report.as_csv, name="usage_csv"),
    path("tuning/forecast/", forecast.forecast, name="forecast"),
    path("tuning/forecast/<slug:resource>/", forecast.forecast, name="forecast"),
    path("tuning/storage/", forecast.storage, name="storage_forecast"),
    path("attention/acknowledge/<slug:kind>/", acknowledge_many, name="acknowledge_many"),
    path("attention/snapshots/<int:pk>/", acknowledge_snapshots, name="acknowledge_snapshots"),
    path("attention/unwritten/<int:pk>/", acknowledge_unwritten, name="acknowledge_unwritten"),
    path("attention/snooze/", snooze, name="snooze"),
    path("attention/snooze/<int:pk>/", show_again, name="show_again"),
    path("tuning/host-qemu/", tuning.host_qemu, name="tuning_host_qemu"),
    path("tuning/rules/", rule_views.rules_list, name="health_rules"),
    path("tuning/rules/new/", rule_views.edit, name="health_rule_new"),
    path("tuning/rules/test/", rule_views.test, name="health_rule_test"),
    path("tuning/rules/<slug:slug>/", rule_views.edit, name="health_rule"),
    path("tuning/rules/<slug:slug>/change/", rule_views.change, name="health_rule_change"),
    path("tuning/remediate/", remediation.remediate, name="tuning_remediate"),
    path("tuning/<int:pk>/", tuning.review, name="tuning_review"),
    path("attention/", attention, name="attention"),
    path("activity/", workspace.activity, name="activity"),
    path("inventory/cluster/<int:pk>/", cluster.storage, name="cluster_storage"),
    path("inventory/vm/<int:pk>/group/", workspace.vm_group, name="vm_group"),
    path("inventory/hosts/", workspace.placement, name="placement"),
    path("inventory/", workspace.inventory, name="inventory"),
    path("inventory/<int:pk>/", workspace.resources, name="inventory_resources"),
    path("", dashboard, name="index"),
    path("alarms/", alarms, name="alarms"),
    path("diagnostics.zip", diagnostics, name="diagnostics"),
    path("admin/", include(("admin.urls", "admin"), namespace="admin")),
    path("accounts/", include("accounts.urls")),
    path("appsettings/", appsettings, name="appsettings"),
    path("appsettings/mail/", mail.save, name="mail_relay"),
    path("appsettings/mail/test/", mail.test, name="mail_relay_test"),
    path("appsettings/hardware/", watch_hardware, name="watch_hardware"),
    path("appsettings/setup/hide/", hide_setup, name="hide_setup"),
    path("computes/", include("computes.urls")),
    path("console/<int:compute_id>/<str:uuid>/", console, name="console"),
    path("datasource/", include("datasource.urls")),
    path("instances/", include("instances.urls")),
    path("i18n/", include("django.conf.urls.i18n")),
    path("logs/", include("logs.urls")),
    path("jobs/", include("operations.urls")),
    path("notifications/", include("operations.notify_urls")),
    path("patches/", include("patches.urls")),
    path("power/", include("power.urls")),
    path("sw.js", webpush.worker, name="service_worker"),
    path("manifest.webmanifest", webpush.manifest, name="manifest"),
    path("push/", webpush.sign_up, name="push_sign_up"),
    path("push/<int:pk>/", webpush.change, name="push_device"),
    path("metrics", metrics, name="metrics"),
    path("healthz", operations_views.healthz, name="healthz"),
    path("backups/", include("vmbackups.urls")),
    path('api/v1/', include("molnheim.urls-api")),
    path("api-docs/", login_required(TemplateView.as_view(template_name="api_docs.html")), name="api_docs"),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    re_path(r"^swagger\.(?P<format>json|yaml)$", SpectacularAPIView.as_view(), name="schema-json"),
    path("swagger/", SpectacularSwaggerSplitView.as_view(url_name="schema"), name="schema-swagger-ui"),
    path("redoc/", SpectacularRedocView.as_view(url_name="schema"), name="schema-redoc"),
    re_path(r"^api/(?:.*/)?$", api_not_found),
]

# settings-dev installs the toolbar; MOLNHEIM_DEBUG alone does not
if "debug_toolbar" in settings.INSTALLED_APPS:
    import debug_toolbar

    urlpatterns += [path("__debug__/", include(debug_toolbar.urls))]

