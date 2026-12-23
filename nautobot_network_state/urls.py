"""UI URLs."""

from django.urls import path
from django.views.generic import RedirectView
from nautobot.apps.urls import NautobotUIViewSetRouter

from . import views

app_name = "nautobot_network_state"
router = NautobotUIViewSetRouter()
router.register("host-locations", views.HostLocationUIViewSet)
router.register("arp-entries", views.ArpEntryUIViewSet)
router.register("config-ip-index", views.ConfigIPIndexUIViewSet)
router.register("state-snapshots", views.StateSnapshotUIViewSet)
router.register("collection-status", views.DeviceCollectionStatusUIViewSet)

urlpatterns = [
    path("one-ip-table/", RedirectView.as_view(pattern_name="plugins:nautobot_network_state:arpentry_list",
                                                query_string=True), name="one_ip_table"),
    path("one-ip-table/export/", views.OneIPExportView.as_view(), name="one_ip_export"),
    path("one-ip-table/<uuid:pk>/resolve-dns/", views.OneIPResolveDNSView.as_view(), name="one_ip_resolve_dns"),
    path("host-lookup/", views.HostLookupView.as_view(), name="host_lookup"),
    path("config-ip-search/", views.ConfigIPSearchView.as_view(), name="config_ip_search"),
    path("health-check/", views.HealthCheckView.as_view(), name="health_check"),
    path("health-check/runs/<uuid:pk>/", views.HealthCheckRunView.as_view(), name="health_check_run"),
    path("topology/", views.TopologyMapView.as_view(), name="topology_map"),
    path("topology/save/", views.SaveTopologyMapView.as_view(), name="save_map"),
    path("topology/maps/", views.SavedTopologyMapListView.as_view(), name="saved_maps"),
    path("topology/maps/<uuid:pk>/delete/", views.SavedTopologyMapDeleteView.as_view(), name="delete_map"),
    path("device/<uuid:pk>/network-state/", views.DeviceNetworkStateTabView.as_view(), name="device_tab"),
]
urlpatterns += router.urls
