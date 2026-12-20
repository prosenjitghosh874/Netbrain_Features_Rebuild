"""Parsing and access-port logic against captured Cisco IOS output (no database)."""

from django.test import SimpleTestCase

from nautobot_network_state.collector import profiles as p
from nautobot_network_state.collector.runner import clean_config

from .helpers import fixture


def _parsed(command, name):
    return p.parse("cisco_ios", command, fixture(name))


class ParsingTest(SimpleTestCase):
    def setUp(self):
        self.mac = p.normalize_mac_table(_parsed("show mac address-table", "show_mac_address_table.txt"))
        self.intf = p.normalize_interfaces(_parsed("show interfaces status", "show_interfaces_status.txt"))
        self.cdp = p.normalize_cdp(_parsed("show cdp neighbors detail", "show_cdp_neighbors_detail.txt"))

    def test_arp_drops_incomplete_and_flags_own_addresses(self):
        rows = p.normalize_arp(_parsed("show ip arp", "show_ip_arp.txt"))
        self.assertEqual([r["ip"] for r in rows], ["10.1.20.1", "10.1.20.55", "10.1.20.56"])
        self.assertTrue(rows[0]["own"])
        self.assertEqual(rows[1]["mac"], "aabbccddeeff")
        self.assertEqual(rows[1]["interface"], "Vlan20")

    def test_mac_table_expands_port_names(self):
        ports = {r["port"] for r in self.mac}
        self.assertIn("GigabitEthernet1/0/5", ports)
        self.assertIn("TenGigabitEthernet1/1/1", ports)

    def test_access_ports_exclude_trunks_and_switch_neighbors_but_keep_aps(self):
        ports = p.access_port_filter(self.mac, self.intf, self.cdp, 50)
        self.assertEqual(ports, {"GigabitEthernet1/0/5", "GigabitEthernet1/0/6", "GigabitEthernet1/0/10"})

    def test_too_many_macs_marks_port_as_uplink(self):
        rows = self.mac + [{"mac": f"{i:012x}", "vlan": 20, "port": "GigabitEthernet1/0/6", "type": "dynamic"}
                           for i in range(60)]
        ports = p.access_port_filter(rows, self.intf, self.cdp, 50)
        self.assertNotIn("GigabitEthernet1/0/6", ports)

    def test_cdp_capability_rules(self):
        self.assertTrue(p.is_network_neighbor("Router Switch IGMP"))
        self.assertTrue(p.is_network_neighbor("Switch IGMP"))
        self.assertFalse(p.is_network_neighbor("Router Trans-Bridge"))
        self.assertFalse(p.is_network_neighbor("Host Phone Two-port Mac Relay"))

    def test_routes(self):
        rows = p.normalize_routes(_parsed("show ip route", "show_ip_route.txt"))
        self.assertIn({"vrf": "", "prefix": "10.2.0.0/16", "protocol": "O", "nexthop_ip": "10.0.0.1",
                       "nexthop_if": "TenGigabitEthernet1/1/1"}, rows)

    def test_clean_config_removes_volatile_header(self):
        text = clean_config(fixture("running_config.txt"))
        self.assertNotIn("Current configuration", text)
        self.assertNotIn("Last configuration change", text)
        self.assertIn("hostname access-sw-01", text)
