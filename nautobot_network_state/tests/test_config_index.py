"""IP extraction from running configs (no database)."""

from django.test import SimpleTestCase

from nautobot_network_state.config_index import extract_config_ips
from nautobot_network_state.utils import format_mac, normalize_interface, normalize_mac, parse_ip_query

from .helpers import fixture


class ConfigIndexTest(SimpleTestCase):
    def setUp(self):
        self.hits = extract_config_ips(fixture("running_config.txt"))
        self.by_ip = {}
        for hit in self.hits:
            self.by_ip.setdefault(hit["ip"], []).append(hit)

    def test_interface_address_with_mask(self):
        hit = self.by_ip["10.1.20.1"][0]
        self.assertEqual(hit["category"], "interface")
        self.assertEqual(hit["parent"], "interface Vlan20")
        self.assertEqual(hit["prefix_length"], 24)
        self.assertEqual((hit["net_start_hex"], hit["net_end_hex"]), ("0a011400", "0a0114ff"))

    def test_masks_and_default_route_are_not_indexed(self):
        for skipped in ("255.255.255.0", "0.0.0.255", "0.0.0.0", "255.255.0.0", "0.0.255.255"):
            self.assertNotIn(skipped, self.by_ip)

    def test_categories(self):
        self.assertEqual(self.by_ip["10.0.0.2"][0]["category"], "route")
        self.assertEqual(self.by_ip["10.1.20.55"][0]["category"], "acl")
        self.assertEqual(self.by_ip["10.9.9.20"][0]["category"], "snmp")
        self.assertEqual(self.by_ip["10.9.9.30"][0]["category"], "aaa")
        self.assertEqual(self.by_ip["10.9.9.40"][0]["category"], "services")
        self.assertEqual(self.by_ip["10.1.20.0"][0]["category"], "routing")

    def test_ipv6_and_oids(self):
        self.assertEqual(self.by_ip["2001:db8:20::1"][0]["prefix_length"], 64)
        self.assertFalse([ip for ip in self.by_ip if ip.startswith(("1.3.6", "3.6.1", "6.1.4"))])

    def test_acl_wildcards(self):
        self.assertEqual(self.by_ip["10.9.0.0"][0]["prefix_length"], 16)
        self.assertEqual(extract_config_ips(" permit ip 10.1.1.1 0.0.0.0 any")[0]["prefix_length"], 32)


class UtilsTest(SimpleTestCase):
    def test_mac_formats(self):
        for value in ("aabb.ccdd.eeff", "AA:BB:CC:DD:EE:FF", "aa-bb-cc-dd-ee-ff", "AABBCCDDEEFF"):
            self.assertEqual(normalize_mac(value), "aabbccddeeff")
        self.assertIsNone(normalize_mac("aabb.ccdd"))
        self.assertEqual(format_mac("aabbccddeeff"), "aabb.ccdd.eeff")
        self.assertEqual(format_mac("aabbccddeeff", "colon"), "aa:bb:cc:dd:ee:ff")

    def test_interface_names(self):
        self.assertEqual(normalize_interface("Gi1/0/5"), "GigabitEthernet1/0/5")
        self.assertEqual(normalize_interface("Vl20"), "Vlan20")

    def test_ip_query(self):
        self.assertEqual(str(parse_ip_query("10.1.20.0 255.255.255.0")), "10.1.20.0/24")
        self.assertEqual(str(parse_ip_query("10.1.20.5")), "10.1.20.5")
        self.assertIsNone(parse_ip_query("not an ip"))
