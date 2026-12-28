from virtsecrets.views import secrets

from admin.decorators import superuser_only
from django.urls import URLPattern, URLResolver, include, path
from interfaces.views import interface, interfaces
from networks.map import network_map
from networks.views import cluster_networks, network, networks
from nodedevs.views import nodedevs
from nwfilters.views import nwfilter, nwfilters
from storages.views import download_volume, get_volumes, storage, storages

from .apart import save_rule
from . import availability, cover, hostkeys, hostpower, live, lost, new_cluster, plan, plan_mail, pool, ready, redundancy, room, rounds, sensors, views, what_if


def superuser_only_patterns(patterns):
    """
    Wrap every view below these patterns with superuser_only. Everything under
    /computes/ is host administration, so the check is applied
    to the whole namespace instead of per view, and a view added here later
    cannot be exposed by forgetting a decorator.
    """
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            superuser_only_patterns(pattern.url_patterns)
        elif isinstance(pattern, URLPattern):
            pattern.callback = superuser_only(pattern.callback)
    return patterns


urlpatterns = [
    path("", views.computes, name="computes"),
    path("networks/", cluster_networks, name="cluster_networks"),
    path("network-map/", network_map, name="network_map"),
    path("balance/", views.balance, name="balance"),
    path("auto-balance/<int:cluster_id>/", views.auto_balance, name="auto_balance"),
    path("availability/", availability.page, name="availability"),
    path("start-order/", availability.start_order, name="start_order"),
    path("readiness/", ready.page, name="readiness"),
    path("resources/", pool.page, name="resources"),
    path("resources/<int:pk>/share/", pool.share, name="resource_share"),
    path("resources/<int:pk>/what-if/", what_if.page, name="resource_what_if"),
    path("resources/<int:pk>/vms/<slug:part>/", pool.vms, name="resource_vms"),
    path("resources/<int:pk>/", pool.settings, name="resource_settings"),
    path("recovery-plan/<int:pk>/mail/", plan_mail.edit, name="plan_mail"),
    path("recovery-plan/", plan.page, name="recovery_plan"),
    path("protection/", cover.page, name="protection"),
    path("protection/<int:pk>/<slug:kind>/", cover.add, name="cover_add"),
    path("restart-rule/<int:pk>/", availability.save_tag_rule, name="restart_rule"),
    path("cluster/new/", new_cluster.create, name="cluster_new"),
    path("keep-apart/<int:pk>/", save_rule, name="keep_apart"),
    path("redundancy/<int:pk>/", redundancy.edit, name="cluster_redundancy"),
    path("redundancy/<int:pk>/leave/<int:vm>/", redundancy.leave, name="redundancy_leave"),
    path("redundancy/<int:pk>/join/<int:vm>/", redundancy.join, name="redundancy_join"),
    path("redundancy/<int:pk>/others/", redundancy.others, name="redundancy_others"),
    path("maintenance/", rounds.cluster_maintenance, name="cluster_maintenance"),
    path("add/", views.compute_create, name="add_host"),
    path("key/", hostkeys.host_key, name="host_key"),
    path("bmc/", hostpower.try_bmc, name="try_bmc"),
    path("bmc/find/", hostpower.find_bmc, name="find_bmc"),
    path(
        "<int:compute_id>/",
        include(
            [
                path("", views.overview, name="overview"),
                path("live/", live.live, name="compute_live"),
                path("room/", room.room, name="host_room"),
                path("diagnostics/", views.overview, name="compute_diagnostics"),
                path("sensor/", sensors.sensor, name="compute_sensor"),
                path("update/", views.compute_update, name="compute_update"),
                path("delete/", views.compute_delete, name="compute_delete"),
                path("bring-back/", rounds.bring_back, name="bring_back"),
                path("maintenance/", views.maintenance, name="compute_maintenance"),
                path("statistics", views.compute_graph, name="compute_graph"),
                path("failure/", lost.failure, name="host_failure"),
                path("try-failover/", availability.try_failover, name="try_failover"),
                path("power/", hostpower.power, name="host_power"),
                path("capacity/", views.capacity, name="compute_capacity"),
                path("instances/", views.instances, name="instances"),
                path("bulk-migrate/", views.bulk_migrate, name="bulk_migrate"),
                path("nodedevs/", nodedevs, name="nodedevs"),
                path("storages/", storages, name="storages"),
                path("storage/<str:pool>/volumes/", get_volumes, name="volumes"),
                path("storage/<str:pool>/", storage, name="storage"),
                path("storage/<str:pool>/download/<str:vol>", download_volume, name="download_volume"),
                path("networks/", networks, name="networks"),
                path("network/<str:pool>/", network, name="network"),
                path("interfaces/", interfaces, name="interfaces"),
                path("interface/<str:iface>/", interface, name="interface"),
                path("nwfilters/", nwfilters, name="nwfilters"),
                path("nwfilter/<str:nwfltr>/", nwfilter, name="nwfilter"),
                path("virtsecrets/", secrets, name="virtsecrets"),
                path(
                    "archs/<str:arch>/machines",
                    views.get_compute_machine_types,
                    name="machines",
                ),
                path(
                    "archs/<str:arch>/machines/<str:machine>/disks/<str:disk>/buses",
                    views.get_compute_disk_buses,
                    name="buses",
                ),
            ]
        ),
    ),
]

superuser_only_patterns(urlpatterns)
