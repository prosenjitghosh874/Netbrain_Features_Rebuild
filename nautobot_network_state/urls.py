"""UI URLs."""

from django.urls import path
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
    path("host-lookup/", views.HostLookupView.as_view(), name="host_lookup"),
    path("config-ip-search/", views.ConfigIPSearchView.as_view(), name="config_ip_search"),
    path("health-check/", views.HealthCheckView.as_view(), name="health_check"),
    path("health-check/runs/<uuid:pk>/", views.HealthCheckRunView.as_view(), name="health_check_run"),
    path("device/<uuid:pk>/network-state/", views.DeviceNetworkStateTabView.as_view(), name="device_tab"),
]
urlpatterns += router.urls
