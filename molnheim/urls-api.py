from molnheim import client_api as client, features
from django.urls import include, path
from accounts import devices
from rest_framework_nested import routers

from computes.api.redundancy import RedundancyViewSet
from computes.api.viewsets import ComputeArchitecturesView, ComputeViewSet
from networks.api.viewsets import NetworkViewSet
from interfaces.api.viewsets import InterfaceViewSet
from operations.api.viewsets import OperationViewSet
from vmbackups.api import BackupViewSet
from storages.api.viewsets import StorageViewSet, VolumeViewSet
from instances.api.viewsets import FlavorViewSet, \
                                    InstancesViewSet, \
                                    InstanceViewSet, \
                                    MigrateViewSet, \
                                    CreateInstanceViewSet


router = routers.SimpleRouter(use_regex_path=False)
router.register(r'computes', ComputeViewSet)
router.register(r'migrate', MigrateViewSet, basename='instance-migrate')
router.register(r'flavor', FlavorViewSet, basename='instance-flavor')
router.register(r'instances', InstancesViewSet, basename='instance')
router.register(r'operations', OperationViewSet, basename='operation')
router.register(r'backups', BackupViewSet, basename='backup')
router.register(r'redundancy', RedundancyViewSet, basename='redundancy')

compute_router = routers.NestedSimpleRouter(router, r'computes', lookup='compute', use_regex_path=False)
compute_router.register(r'instances', InstanceViewSet, basename='compute-instance')
compute_router.register('instances/create/<str:arch>/<str:machine>', CreateInstanceViewSet, basename='instance-create')
compute_router.register(r'networks', NetworkViewSet, basename='compute-network')
compute_router.register(r'interfaces', InterfaceViewSet, basename='compute-interface')
compute_router.register(r'storages', StorageViewSet, basename='compute-storage')
compute_router.register(r'archs', ComputeArchitecturesView, basename='compute-archs')

storage_router = routers.NestedSimpleRouter(compute_router, r'storages', lookup='storage', use_regex_path=False)
storage_router.register(r'volumes', VolumeViewSet, basename='compute-storage-volumes')


urlpatterns = [
    path("features/", features.Features.as_view(), name="client-features"),
    path("features/<path:route>", features.Feature.as_view(), name="client-feature"),
    path("dashboard/", client.Dashboard.as_view(), name="client-dashboard"),
    path("usage/", client.Usage.as_view(), name="client-usage"),
    path("services/", client.Services.as_view(), name="client-services"),
    path("diagnostics/", client.Diagnostics.as_view(), name="client-diagnostics"),
    path("computes/<int:compute_id>/history/", client.History.as_view(), name="client-history"),
    path("computes/<int:compute_id>/hardware/", client.Hardware.as_view(), name="client-hardware"),
    path("computes/<int:compute_id>/live/", client.Live.as_view(), name="client-live"),
    path("instances/<int:pk>/access/", client.Access.as_view(), name="client-access"),
    path("instances/<int:pk>/statistics/", client.Statistics.as_view(), name="client-statistics"),
    path("instances/<int:pk>/management/", client.Management.as_view(), name="client-management"),
    path("auth/login/", devices.NativeLogin.as_view(), name="native-login"),
    path("auth/device/", devices.StartPairing.as_view(), name="pair-start"),
    path("auth/device/token/", devices.CompletePairing.as_view(), name="pair-token"),
    path("auth/me/", devices.ClientIdentity.as_view(), name="client-me"),
    path('', include(router.urls)),
    path('', include(compute_router.urls)),
    path('', include(storage_router.urls)),
]
