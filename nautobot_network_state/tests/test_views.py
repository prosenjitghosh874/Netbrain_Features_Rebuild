"""UI pages and REST endpoints render for a user with permissions."""

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from nautobot.apps.testing import TestCase

from nautobot_network_state.collector.store import index_device_config, save_snapshot
from nautobot_network_state.models import ArpEntry, HostLocation

from .helpers import fixture, make_device


@override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
class ViewsTest(TestCase):
    user_permissions = [
        "nautobot_network_state.view_hostlocation",
        "nautobot_network_state.view_arpentry",
        "nautobot_network_state.view_configipindex",
        "nautobot_network_state.view_statesnapshot",
        "nautobot_network_state.view_devicecollectionstatus",
        "dcim.view_device",
    ]

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.device = make_device()
        now = timezone.now()
        HostLocation.objects.create(mac="aabbccddeeff", vlan=20, device=self.device,
                                    interface_name="GigabitEthernet1/0/5", first_seen=now, last_seen=now)
        ArpEntry.objects.create(ip_address="10.1.20.55", mac="aabbccddeeff", device=self.device,
                                interface_name="Vlan20", first_seen=now, last_seen=now)
        save_snapshot(self.device, "arp", [{"vrf": "", "ip": "10.1.20.55", "mac": "aabbccddeeff"}], now)
        index_device_config(self.device, fixture("running_config.txt"), "golden_config", now)

    def test_host_lookup_page(self):
        response = self.client.get(reverse("plugins:nautobot_network_state:host_lookup"), {"q": "10.1.20.55"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "GigabitEthernet1/0/5")
        self.assertContains(response, "aabb.ccdd.eeff")

    def test_config_search_page(self):
        response = self.client.get(reverse("plugins:nautobot_network_state:config_ip_search"),
                                   {"q": "10.1.20.55", "containing": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "interface Vlan20")
        self.assertContains(response, "permit ip host 10.1.20.55 any")

    def test_list_and_detail_views(self):
        for name in ("hostlocation", "arpentry", "configipindex", "statesnapshot", "devicecollectionstatus"):
            response = self.client.get(reverse(f"plugins:nautobot_network_state:{name}_list"))
            self.assertEqual(response.status_code, 200, name)
        location = HostLocation.objects.first()
        self.assertEqual(self.client.get(location.get_absolute_url()).status_code, 200)

    def test_device_tab(self):
        response = self.client.get(reverse("plugins:nautobot_network_state:device_tab", kwargs={"pk": self.device.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hosts on access ports")
        detail = self.client.get(self.device.get_absolute_url())
        self.assertContains(detail, "Network State")

    def test_api_endpoints(self):
        response = self.client.get("/api/plugins/network-state/host-locations/lookup/", {"q": "aabbccddeeff"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["current"]["interface_name"], "GigabitEthernet1/0/5")
        response = self.client.get("/api/plugins/network-state/config-ip-index/search/", {"q": "10.9.9.0/24"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["count"], 6)
        response = self.client.get("/api/plugins/network-state/config-ip-index/search/", {"q": "bad"})
        self.assertEqual(response.status_code, 400)
