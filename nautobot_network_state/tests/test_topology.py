"""Topology map: LLDP parsing, neighbor matching, link merging and states, layout, and the page itself."""

from datetime import timedelta
from types import SimpleNamespace
import json
import unittest

from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from nautobot.apps.testing import TestCase
from nautobot.circuits.models import Circuit, CircuitTermination, CircuitType, Provider
from nautobot.dcim.models import Cable, Device, Interface, Location, LocationType
from nautobot.extras.models import Role, Status
from ntc_templates.parse import parse_output

from nautobot_network_state.collector import profiles as p
from nautobot_network_state.collector.runner import collect_device
from nautobot_network_state.collector.store import save_snapshot
from nautobot_network_state.topology.graph import (
    NeighborResolver, build_graph, compare_graphs, kind_from_text, split_neighbor_name,
)
from nautobot_network_state.topology.layout import layout

from .helpers import FakeConnection, fixture, make_device


def _parsed(platform, command, name):
    return parse_output(platform=platform, command=command, data=fixture(name))


class LLDPParsingTest(unittest.TestCase):
    def test_ios_lldp_detail(self):
        rows = p.normalize_lldp(_parsed("cisco_ios", "show lldp neighbors detail", "show_lldp_neighbors_detail.txt"))
        self.assertEqual(len(rows), 3)
        fw = rows[0]
        self.assertEqual(fw["local_port"], "GigabitEthernet1/0/47")
        self.assertEqual(fw["neighbor"], "AL13-FW-01.mot-solutions.com")
        self.assertEqual(fw["neighbor_port"], "ethernet1/3")  # PAN-OS spelling, as Nautobot has it
        self.assertEqual(fw["capabilities"], "Router")
        self.assertEqual(fw["mgmt_ip"], "10.0.0.2")
        self.assertEqual(fw["platform"], "Palo Alto Networks PA-440 firewall")
        sw = rows[1]
        # Port ID names the interface; the port description ("Uplink to ...") is not used for it.
        self.assertEqual(sw["neighbor_port"], "GigabitEthernet1/0/52")
        self.assertEqual(sw["capabilities"], "Switch")
        # A host that sends only its MAC keeps the MAC as its port.
        self.assertEqual(rows[2]["neighbor"], "")
        self.assertEqual(rows[2]["neighbor_port"], "00a0.c9aa.bb01")

    def test_panos_lldp(self):
        rows = p.normalize_lldp(_parsed("paloalto_panos", "show lldp neighbors all", "panos_show_lldp_neighbors_all.txt"),
                                raw_names=True)
        self.assertEqual(rows[0]["local_port"], "ethernet1/3")
        self.assertEqual(rows[0]["neighbor_port"], "GigabitEthernet1/0/47")
        self.assertEqual(rows[0]["capabilities"], "Switch Router")

    def test_lldp_uplinks_count_for_host_locations(self):
        lldp = p.normalize_lldp(_parsed("cisco_ios", "show lldp neighbors detail", "show_lldp_neighbors_detail.txt"))
        self.assertTrue(p.is_network_neighbor(lldp[0]["capabilities"]))
        self.assertFalse(p.is_network_neighbor(lldp[2]["capabilities"]))


def _fake_task(conn, platform="cisco_ios"):
    host = SimpleNamespace(platform=platform, name="sw", get_connection=lambda *a, **k: conn)
    return SimpleNamespace(host=host, nornir=SimpleNamespace(config=None))


class LLDPCollectTest(unittest.TestCase):
    def test_lldp_collected(self):
        result = collect_device(_fake_task(FakeConnection()), ["cdp", "lldp"]).result
        self.assertEqual(len(result["data"]["lldp"]), 3)

    def test_lldp_disabled_is_skipped(self):
        conn = FakeConnection({"show lldp neighbors detail": "% LLDP is not enabled"})
        result = collect_device(_fake_task(conn), ["cdp", "lldp"]).result
        self.assertIn("cdp", result["data"])
        self.assertNotIn("lldp", result["data"])
        self.assertIn("not enabled", result["skipped"]["lldp"])

    def test_unreadable_lldp_does_not_fail_the_device(self):
        conn = FakeConnection({"show lldp neighbors all": "ethernet1/3\n----\nsomething unexpected\n"})
        result = collect_device(_fake_task(conn, "paloalto_panos"), ["arp", "lldp"])
        self.assertFalse(result.failed)
        self.assertIn("arp", result.result["data"])
        self.assertIn("lldp", result.result["skipped"])

    def test_lldp_in_default_types(self):
        self.assertIn("lldp", p.DEFAULT_DATA_TYPES)


class ResolverTest(unittest.TestCase):
    def setUp(self):
        self.resolver = NeighborResolver(
            [{"id": 1, "name": "AL13-CORE-01", "serial": "FOX111"},
             {"id": 2, "name": "AL13-ACCESS-01", "serial": "FOC222"},
             {"id": 3, "name": "lab-sw.east.corp", "serial": ""},
             {"id": 4, "name": "lab-sw.west.corp", "serial": ""}],
            {"10.0.0.9": {2}},
        )

    def test_matches(self):
        self.assertEqual(self.resolver.resolve("AL13-CORE-01"), (1, "name"))
        self.assertEqual(self.resolver.resolve("al13-core-01.mot-solutions.com"), (1, "short name"))
        self.assertEqual(self.resolver.resolve("N9K(FOX111)"), (1, "serial"))
        self.assertEqual(self.resolver.resolve("unknown-name", "10.0.0.9"), (2, "management IP"))
        self.assertEqual(self.resolver.resolve("lab-sw.east.corp"), (3, "name"))

    def test_ambiguous_short_name_is_not_guessed(self):
        self.assertEqual(self.resolver.resolve("lab-sw"), (None, ""))
        self.assertEqual(self.resolver.resolve(""), (None, ""))

    def test_split_serial(self):
        self.assertEqual(split_neighbor_name("N9K-1(FOX1234ABC)"), ("N9K-1", "FOX1234ABC"))
        self.assertEqual(split_neighbor_name("sw1"), ("sw1", ""))


class KindTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(kind_from_text("Core Switch", "AL13-CORE-01"), "core")
        self.assertEqual(kind_from_text("", "AL13-ACCESS-01"), "switch")
        self.assertEqual(kind_from_text("", "AZ93-FW-01"), "firewall")
        self.assertEqual(kind_from_text("", "hq-something", "PA-440"), "firewall")
        self.assertEqual(kind_from_text("Access Point", "lobby"), "ap")
        self.assertEqual(kind_from_text("", "hardcore-lab", "", ""), "unknown")  # whole words only
        self.assertEqual(kind_from_text("", "AZ93-RTR-01", "C8300-1N1S-4T2X"), "router")


def _dev(i, name, in_scope=True, role=""):
    return {"id": i, "name": name, "role": role, "model": "", "platform": "", "location": "HQ", "in_scope": in_scope,
            "url": f"/dcim/devices/{i}/"}


def _obs(dev, local, neighbor, remote, protocol="cdp", caps="Switch IGMP", mgmt=""):
    return {"device_id": dev, "protocol": protocol, "local_port": local, "neighbor": neighbor,
            "neighbor_port": remote, "platform": "", "mgmt_ip": mgmt, "capabilities": caps, "chassis_id": ""}


class GraphTest(unittest.TestCase):
    def setUp(self):
        self.devices = {"c": _dev("c", "core-01", role="Core"), "a": _dev("a", "access-01", role="Access"),
                        "b": _dev("b", "access-02", role="Access")}
        self.resolver = NeighborResolver([{"id": k, "name": v["name"], "serial": ""} for k, v in self.devices.items()])

    def build(self, observations, cables=(), collected=None, port_status=None, endpoints=False):
        return build_graph(self.devices, observations, cables, port_status=port_status,
                           collected=collected or {}, resolver=self.resolver, include_endpoints=endpoints)

    def test_both_sides_is_one_verified_link(self):
        graph = self.build([
            _obs("a", "GigabitEthernet1/0/48", "core-01.corp", "TenGigabitEthernet1/1/1"),
            _obs("c", "Te1/1/1", "access-01", "Gi1/0/48"),
            _obs("a", "Gi1/0/48", "core-01", "Te1/1/1", protocol="lldp", caps="Switch Router"),
        ])
        self.assertEqual(len(graph["links"]), 1)
        link = graph["links"][0]
        self.assertEqual(link["state"], "verified")
        self.assertEqual(link["sources"], ["cdp", "lldp"])
        self.assertEqual(set(link["seen_from"]), {"core-01", "access-01"})

    def test_one_side_is_seen(self):
        graph = self.build([_obs("a", "Gi1/0/48", "core-01", "Te1/1/1")])
        self.assertEqual(graph["links"][0]["state"], "seen")

    def test_cable_plus_cdp_is_verified(self):
        cable = {"a_device": "a", "a_port": "GigabitEthernet1/0/48", "b_device": "c", "b_port": "TenGigabitEthernet1/1/1",
                 "b_kind": "device", "cable_id": "k1"}
        graph = self.build([_obs("a", "GigabitEthernet1/0/48", "core-01", "TenGigabitEthernet1/1/1")], [cable])
        self.assertEqual(len(graph["links"]), 1)
        self.assertEqual(graph["links"][0]["state"], "verified")

    def test_cable_to_other_device_is_mismatch(self):
        cable = {"a_device": "a", "a_port": "GigabitEthernet1/0/48", "b_device": "b", "b_port": "GigabitEthernet1/0/1",
                 "b_kind": "device", "cable_id": "k1"}
        graph = self.build([_obs("a", "GigabitEthernet1/0/48", "core-01", "TenGigabitEthernet1/1/1")], [cable])
        self.assertEqual(sorted(l["state"] for l in graph["links"]), ["mismatch", "mismatch"])
        self.assertIn("Nautobot cable goes to access-02", graph["links"][0]["notes"][0])

    def test_cable_to_wrong_port_is_mismatch(self):
        cable = {"a_device": "a", "a_port": "GigabitEthernet1/0/48", "b_device": "c", "b_port": "TenGigabitEthernet1/1/2",
                 "b_kind": "device", "cable_id": "k1"}
        graph = self.build([_obs("a", "Gi1/0/48", "core-01", "Te1/1/1")], [cable])
        self.assertEqual(len(graph["links"]), 1)
        self.assertEqual(graph["links"][0]["state"], "mismatch")
        self.assertIn("Te1/1/2", graph["links"][0]["notes"][0])

    def test_cable_on_other_local_port_is_mismatch(self):
        # Cable on access-01 Gi1/0/47, CDP sees the same core port from Gi1/0/48.
        cable = {"a_device": "a", "a_port": "GigabitEthernet1/0/47", "b_device": "c", "b_port": "TenGigabitEthernet1/1/1",
                 "b_kind": "device", "cable_id": "k1"}
        observations = [_obs("a", "GigabitEthernet1/0/48", "core-01", "TenGigabitEthernet1/1/1")]
        graph = self.build(observations, [cable])
        self.assertEqual([l["state"] for l in graph["links"]], ["mismatch"])
        self.assertIn("Gi1/0/48", graph["links"][0]["notes"][0])
        # Comparing with a date when CDP said the same thing: nothing changed, so nothing is new or gone.
        result = compare_graphs(graph, self.build(observations))
        self.assertEqual((result["stats"]["new"], result["stats"]["gone"]), (0, 0))
        self.assertEqual([l["state"] for l in result["links"]], ["mismatch"])

    def test_cable_only_states(self):
        cable = {"a_device": "a", "a_port": "GigabitEthernet1/0/48", "b_device": "c", "b_port": "TenGigabitEthernet1/1/1",
                 "b_kind": "device", "cable_id": "k1"}
        self.assertEqual(self.build([], [cable])["links"][0]["state"], "documented")
        both = {"a": {"cdp"}, "c": {"cdp"}}
        self.assertEqual(self.build([], [cable], collected=both)["links"][0]["state"], "not_seen")
        down = {"a": {"gigabitethernet1/0/48": "notconnect"}}
        self.assertEqual(self.build([], [cable], collected=both, port_status=down)["links"][0]["state"], "down")

    def test_circuit_cable(self):
        cable = {"a_device": "c", "a_port": "GigabitEthernet0/0/0", "b_device": None, "b_kind": "circuit",
                 "b_label": "CID-123 (Lumen)", "b_port": "Term A", "cable_id": "k9"}
        graph = self.build([], [cable], collected={"c": {"cdp"}})
        circuit = [n for n in graph["nodes"] if n["kind"] == "circuit"][0]
        self.assertEqual(circuit["name"], "CID-123 (Lumen)")
        self.assertEqual(graph["links"][0]["state"], "documented")

    def test_endpoints_hidden_and_unknown_neighbors_kept(self):
        observations = [
            _obs("a", "Gi1/0/10", "AP-Lobby", "Gi0", caps="Router Trans-Bridge"),
            _obs("a", "Gi1/0/11", "SEP001122334455", "Port 1", caps="Host Phone Two-port Mac Relay"),
            _obs("c", "Gi0/0/0", "isp-router", "Gi0/1", caps="Router"),
        ]
        graph = self.build(observations)
        names = {n["name"] for n in graph["nodes"]}
        self.assertIn("isp-router", names)
        self.assertNotIn("AP-Lobby", names)
        self.assertEqual(graph["stats"]["hidden"], {"ap": 1, "phone": 1})
        with_endpoints = self.build(observations, endpoints=True)
        self.assertIn("AP-Lobby", {n["name"] for n in with_endpoints["nodes"]})

    def test_parallel_links_kept_apart(self):
        graph = self.build([_obs("a", "Gi1/0/47", "core-01", "Te1/1/1"), _obs("a", "Gi1/0/48", "core-01", "Te1/1/2")])
        self.assertEqual(len(graph["links"]), 2)

    def test_compare(self):
        now = self.build([_obs("a", "Gi1/0/48", "core-01", "Te1/1/1")])
        before = self.build([_obs("b", "Gi1/0/48", "core-01", "Te1/1/2")])
        result = compare_graphs(now, before)
        self.assertEqual(result["stats"]["new"], 1)
        self.assertEqual(result["stats"]["gone"], 1)
        self.assertIn("gone", {l["state"] for l in result["links"]})

    def test_compare_needs_data_on_both_dates(self):
        now = self.build([_obs("a", "Gi1/0/48", "core-01", "Te1/1/1")])
        before = self.build([_obs("b", "Gi1/0/48", "core-01", "Te1/1/2")])
        # access-01 had no data before and access-02 has none now: neither change can be shown.
        result = compare_graphs(now, before, reporters_now={"access-01"}, reporters_then={"access-02"})
        self.assertEqual((result["stats"]["new"], result["stats"]["gone"], result["stats"]["not_comparable"]), (0, 0, 2))

    def test_layout_tiers(self):
        self.devices["f"] = _dev("f", "hq-fw-01")
        self.resolver = NeighborResolver([{"id": k, "name": v["name"], "serial": ""} for k, v in self.devices.items()])
        graph = self.build([
            _obs("a", "Gi1/0/48", "core-01", "Te1/1/1"), _obs("b", "Gi1/0/48", "core-01", "Te1/1/2"),
            _obs("c", "Gi1/0/1", "hq-fw-01", "ethernet1/1"),
        ])
        layout(graph)
        y = {n["name"]: n["y"] for n in graph["nodes"]}
        self.assertLess(y["hq-fw-01"], y["core-01"])
        self.assertLess(y["core-01"], y["access-01"])
        self.assertEqual(y["access-01"], y["access-02"])
        again = self.build([
            _obs("a", "Gi1/0/48", "core-01", "Te1/1/1"), _obs("b", "Gi1/0/48", "core-01", "Te1/1/2"),
            _obs("c", "Gi1/0/1", "hq-fw-01", "ethernet1/1"),
        ])
        layout(again)
        self.assertEqual([(n["x"], n["y"]) for n in graph["nodes"]], [(n["x"], n["y"]) for n in again["nodes"]])

    def test_layout_without_role_hints(self):
        self.devices = {k: dict(v, role="") for k, v in self.devices.items()}
        self.devices["c"]["name"] = "x1"
        self.devices["a"]["name"] = "x2"
        self.devices["b"]["name"] = "x3"
        resolver = NeighborResolver([{"id": k, "name": v["name"], "serial": ""} for k, v in self.devices.items()])
        graph = build_graph(self.devices, [_obs("a", "p1", "x1", "q1"), _obs("b", "p1", "x1", "q2")], resolver=resolver)
        layout(graph)
        y = {n["name"]: n["y"] for n in graph["nodes"]}
        self.assertLess(y["x1"], y["x2"])  # the hub goes on top


@override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
class TopologyViewTest(TestCase):
    user_permissions = ["dcim.view_device", "nautobot_network_state.view_statesnapshot", "dcim.view_location"]

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.core = make_device("HQ-CORE-01", with_interfaces=False)
        self.access = make_device("HQ-ACCESS-01")
        self.access2 = make_device("HQ-ACCESS-02")
        status = Status.objects.get(name="Active")
        for model in (Cable, CircuitTermination, Circuit):
            status.content_types.add(ContentType.objects.get_for_model(model))
        self.te1 = Interface.objects.create(device=self.core, name="TenGigabitEthernet1/1/1", type="10gbase-x-sfpp", status=status)
        self.te2 = Interface.objects.create(device=self.core, name="TenGigabitEthernet1/1/2", type="10gbase-x-sfpp", status=status)
        wan = Interface.objects.create(device=self.core, name="GigabitEthernet0/0/0", type="1000base-t", status=status)
        up1 = Interface.objects.create(device=self.access, name="GigabitEthernet1/0/48", type="1000base-t", status=status)
        up2 = Interface.objects.create(device=self.access2, name="GigabitEthernet1/0/48", type="1000base-t", status=status)
        Cable.objects.create(termination_a=up1, termination_b=self.te1, status=status)
        Cable.objects.create(termination_a=up2, termination_b=self.te2, status=status)
        provider = Provider.objects.create(name="Lumen")
        circuit = Circuit.objects.create(cid="CID-123", provider=provider,
                                         circuit_type=CircuitType.objects.create(name="Internet"), status=status)
        term = CircuitTermination.objects.create(circuit=circuit, term_side="A", location=self.core.location)
        Cable.objects.create(termination_a=wan, termination_b=term, status=status)

        self.then = timezone.now() - timedelta(days=3)
        now = timezone.now()
        save_snapshot(self.access, "cdp", [{"local_port": "GigabitEthernet1/0/48", "neighbor": "HQ-CORE-01.corp",
                                            "neighbor_port": "TenGigabitEthernet1/1/1", "platform": "cisco C9500",
                                            "mgmt_ip": "", "capabilities": "Router Switch IGMP"}], self.then)
        save_snapshot(self.core, "cdp", [{"local_port": "TenGigabitEthernet1/1/1", "neighbor": "HQ-ACCESS-01",
                                          "neighbor_port": "GigabitEthernet1/0/48", "platform": "cisco C9300",
                                          "mgmt_ip": "", "capabilities": "Switch IGMP"},
                                         {"local_port": "TenGigabitEthernet1/1/2", "neighbor": "HQ-ACCESS-01",
                                          "neighbor_port": "GigabitEthernet1/0/47", "platform": "cisco C9300",
                                          "mgmt_ip": "", "capabilities": "Switch IGMP"}], now)
        self.url = reverse("plugins:nautobot_network_state:topology_map")

    def _graph(self, response):
        self.assertEqual(response.status_code, 200, response.content[:2000])
        start = response.content.decode().index('id="topo-data"')
        body = response.content.decode()[start:]
        return json.loads(body[body.index(">") + 1 : body.index("</script>")])

    def test_empty_form(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Draw map")

    def test_site_map(self):
        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk}))
        names = {n["id"]: n["name"] for n in graph["nodes"]}
        states = {(names[l["a"]], l["a_port"], names[l["b"]], l["b_port"]): l["state"] for l in graph["links"]}
        # Cable and CDP from both sides agree.
        self.assertIn("verified", [s for k, s in states.items() if "HQ-ACCESS-01" in k and "HQ-CORE-01" in k
                                   and "GigabitEthernet1/0/48" in k])
        # Core sees HQ-ACCESS-01 on Te1/1/2, but the cable on Te1/1/2 goes to HQ-ACCESS-02.
        self.assertEqual(graph["stats"]["mismatch"], 2)
        self.assertIn("CID-123 (Lumen)", names.values())
        self.assertTrue(all("x" in n and "y" in n for n in graph["nodes"]))
        # HQ-ACCESS-02 was never collected.
        self.assertTrue(any("HQ-ACCESS-02" in w for w in graph["warnings"]))

    def test_past_date_has_no_cables(self):
        when = (self.then + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk, "as_of": when}))
        self.assertEqual(len(graph["links"]), 1)
        self.assertEqual(graph["links"][0]["state"], "seen")
        self.assertTrue(any("no history of cables" in w for w in graph["warnings"]))

    def test_compare(self):
        when = (self.then + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        # Core had no neighbor data back then, so its new sighting cannot be called new.
        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk, "compare_to": when}))
        self.assertEqual(graph["stats"]["new"], 0)
        self.assertEqual(graph["stats"]["not_comparable"], 1)
        save_snapshot(self.core, "cdp", [{"local_port": "TenGigabitEthernet1/1/1", "neighbor": "HQ-ACCESS-01",
                                          "neighbor_port": "GigabitEthernet1/0/48", "platform": "cisco C9300",
                                          "mgmt_ip": "", "capabilities": "Switch IGMP"}], self.then)
        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk, "compare_to": when}))
        self.assertEqual(graph["stats"]["new"], 1)

    def test_device_neighborhood(self):
        other = LocationType.objects.get(name="Site")
        branch = Location.objects.create(name="Branch", location_type=other, status=Status.objects.get(name="Active"))
        far = make_device("BR-RTR-01", with_interfaces=False)
        far.location = branch
        far.save()
        save_snapshot(self.core, "lldp", [{"local_port": "GigabitEthernet0/0/1", "neighbor": "BR-RTR-01",
                                           "neighbor_port": "GigabitEthernet0/0/0", "platform": "", "mgmt_ip": "",
                                           "capabilities": "Router", "chassis_id": ""}], timezone.now())
        graph = self._graph(self.client.get(self.url, {"device": self.access.pk, "hops": 2}))
        names = {n["name"] for n in graph["nodes"]}
        self.assertIn("BR-RTR-01", names)
        self.assertTrue([n for n in graph["nodes"] if n["name"] == "HQ-ACCESS-01"][0]["highlight"])

    def test_buttons_on_device_and_location(self):
        response = self.client.get(self.core.get_absolute_url())
        self.assertContains(response, "Topology map")
        response = self.client.get(self.core.location.get_absolute_url())
        self.assertContains(response, "Topology map")

    def test_too_big_or_empty(self):
        empty = Location.objects.create(name="Empty", location_type=LocationType.objects.get(name="Site"),
                                        status=Status.objects.get(name="Active"))
        response = self.client.get(self.url, {"location": empty.pk})
        self.assertContains(response, "No devices found")


class DeviceKindFromNautobotTest(TestCase):
    def test_role_used(self):
        device = make_device("anything-01")
        device.role = Role.objects.get_or_create(name="Core Switch")[0]
        device.role.content_types.add(ContentType.objects.get_for_model(Device))
        device.save()
        self.assertEqual(kind_from_text(device.role.name, device.name), "core")


class TopologyZin110FixesTest(TopologyViewTest):
    """As-of 'now' keeps cables, stack members fold into one switch, port-channel members bundle into one link."""

    def test_as_of_now_or_future_keeps_cables(self):
        for when in (timezone.now(), timezone.now() + timedelta(hours=5, minutes=30)):
            graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk,
                                                           "as_of": when.strftime("%Y-%m-%dT%H:%M")}))
            self.assertTrue(any("cable" in l["sources"] for l in graph["links"]))
            self.assertTrue(any("'As of' was now or later" in w for w in graph["warnings"]))
            self.assertFalse(any("no history of cables" in w for w in graph["warnings"]))

    def test_compare_keeps_current_cables(self):
        when = (self.then + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk, "compare_to": when}))
        self.assertTrue(any("cable" in l["sources"] for l in graph["links"]))

    def test_stack_members_drawn_as_one_switch(self):
        from nautobot.dcim.models import VirtualChassis  # pylint: disable=import-outside-toplevel

        status = Status.objects.get(name="Active")
        vc = VirtualChassis.objects.create(name="HQ-CORE-01")
        self.core.virtual_chassis, self.core.vc_position = vc, 1
        self.core.save()
        member = make_device("HQ-CORE-01-Stack2", with_interfaces=False)
        member.virtual_chassis, member.vc_position = vc, 2
        member.save()
        vc.master = self.core
        vc.save()
        # A cable on the member's port (Gi2/0/48) to HQ-ACCESS-02 belongs to the stack.
        port = Interface.objects.create(device=member, name="GigabitEthernet2/0/48", type="1000base-t", status=status)
        far = Interface.objects.create(device=self.access2, name="GigabitEthernet1/0/1", type="1000base-t", status=status)
        Cable.objects.create(termination_a=port, termination_b=far, status=status)
        # A "-StackN" device that is not in a virtual chassis.
        make_device("HQ-ACCESS-01-Stack3", with_interfaces=False)

        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk}))
        names = {n["id"]: n["name"] for n in graph["nodes"]}
        self.assertFalse([n for n in names.values() if "Stack" in n])
        core = [n for n in graph["nodes"] if n["name"] == "HQ-CORE-01"][0]
        self.assertEqual(core["stack_members"], ["HQ-CORE-01-Stack2"])
        self.assertIn("stack of 2", core["model"])
        self.assertTrue(any({names[l["a"]], names[l["b"]]} == {"HQ-CORE-01", "HQ-ACCESS-02"}
                            and "GigabitEthernet2/0/48" in (l["a_port"], l["b_port"]) for l in graph["links"]))
        access = [n for n in graph["nodes"] if n["name"] == "HQ-ACCESS-01"][0]
        self.assertEqual(access["stack_members"], ["HQ-ACCESS-01-Stack3"])

    def test_port_channel_members_bundled(self):
        status = Status.objects.get(name="Active")
        po_core = Interface.objects.create(device=self.core, name="Port-channel103", type="lag", status=status)
        po_acc = Interface.objects.create(device=self.access2, name="Port-channel1", type="lag", status=status)
        for core_port, acc_port in (("TenGigabitEthernet1/1/3", "TenGigabitEthernet1/1/3"),
                                    ("TenGigabitEthernet1/1/4", "TenGigabitEthernet1/1/4")):
            a = Interface.objects.create(device=self.core, name=core_port, type="10gbase-x-sfpp", status=status,
                                         lag=po_core)
            b = Interface.objects.create(device=self.access2, name=acc_port, type="10gbase-x-sfpp", status=status,
                                         lag=po_acc)
            Cable.objects.create(termination_a=a, termination_b=b, status=status)
        graph = self._graph(self.client.get(self.url, {"location": self.core.location.pk}))
        names = {n["id"]: n["name"] for n in graph["nodes"]}
        bundles = [l for l in graph["links"] if l.get("members")]
        self.assertEqual(len(bundles), 1)
        link = bundles[0]
        self.assertEqual(len(link["members"]), 2)
        ends = {names[link["a"]]: link["a_short"], names[link["b"]]: link["b_short"]}
        self.assertEqual(ends["HQ-CORE-01"], "Po103")
        self.assertEqual(ends["HQ-ACCESS-02"], "Po1")
        self.assertIn("Bundled as Port-channel103 / Port-channel1: 2 member links", " ".join(link["notes"]))
