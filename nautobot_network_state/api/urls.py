"""REST API URLs."""

from nautobot.apps.api import OrderedDefaultRouter

from . import views

router = OrderedDefaultRouter()
router.register("host-locations", views.HostLocationViewSet)
router.register("arp-entries", views.ArpEntryViewSet)
router.register("config-ip-index", views.ConfigIPIndexViewSet)
router.register("state-snapshots", views.StateSnapshotViewSet)
router.register("collection-status", views.DeviceCollectionStatusViewSet)

app_name = "nautobot_network_state-api"
urlpatterns = router.urls
