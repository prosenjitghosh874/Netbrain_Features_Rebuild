"""Level 3 (device deep-dive) checks, the routing diagnosis with follow-up commands, and the read-only guard."""

from datetime import datetime

from django.test import SimpleTestCase

from nautobot_network_state import sshutil
from nautobot_network_state.health import checks as c
from nautobot_network_state.health.intent import parse_request

from .fixtures import COMMAND_FILES, fixture
from .test_health_checks import DEVICES, LOCATIONS, context, run, statuses

PEER_ROUTE = "show ip route 10.255.1.2"
OLD_ROUTES = {"captured_at": datetime(2026, 12, 19, 14, 0), "rows": [
    {"vrf": "", "prefix": "0.0.0.0/0", "protocol": "B", "nexthop_ip": "10.255.1.2", "nexthop_if": ""},
    {"vrf": "", "prefix": "10.50.0.0/16", "protocol": "B", "nexthop_ip": "10.255.1.2", "nexthop_if": ""},
    {"vrf": "", "prefix": "10.60.0.0/16", "protocol": "B", "nexthop_ip": "10.255.3.2", "nexthop_if": ""},
]}


def routing_context(**kwargs):
    overrides = {PEER_ROUTE: fixture("hc_route_bgp_peer.txt"), c.SHOW_IP_ROUTE: fixture("hc_show_ip_route_now.txt")}
    overrides.update(kwargs.pop("overrides", {}))
    kwargs.setdefault("history", {"routes": OLD_ROUTES})
    return context(overrides=overrides, **kwargs)


class DeepDiveChecksTest(SimpleTestCase):
    def test_level3_is_its_own_level(self):
        level3 = {check.id for check in c.checks_for([3])}
        self.assertEqual(level3, {"hardware", "stack", "err_disabled", "log_errors", "routing", "ntp", "duplex",
                                  "poe", "stp_inconsistent"})
        self.assertFalse(level3 & {check.id for check in c.checks_for([1, 2])})

    def test_hardware(self):
        rows = run("hardware", context())
        self.assertEqual(rows[0]["status"], c.ALERT)
        self.assertTrue(any("No Input Power" in line for line in rows[0]["details"]))
        self.assertFalse(any("Threshold" in line for line in rows[0]["details"]))
        healthy = fixture("hc_environment.txt").replace("No Input Power   Bad      Bad", "OK               Good  "
                                                        "   Good").replace("1B  Not Present\n", "")
        self.assertEqual(statuses(run("hardware", context(overrides={"show environment all": healthy}))), [c.OK])

    def test_stack_member_removed(self):
        rows = run("stack", context())
        self.assertEqual(rows[0]["status"], c.ALERT)
        self.assertIn("switch 3 is Removed", rows[0]["message"])

    def test_err_disabled(self):
        rows = run("err_disabled", context())
        self.assertEqual(rows[0]["status"], c.ALERT)
        self.assertIn("Gi1/0/16 - Printer-2F: bpduguard", rows[0]["details"])

    def test_log_errors_last_24h_only(self):
        rows = run("log_errors", context())
        self.assertEqual(rows[0]["status"], c.ALERT)  # a severity 2 message
        text = " ".join(rows[0]["details"])
        self.assertIn("PLATFORM-2-PS_FAIL", text)
        self.assertIn("BGP-3-NOTIFICATION", text)
        self.assertNotIn("CPUHOG", text)  # two days ago
        self.assertNotIn("UPDOWN", text)  # covered by the flaps check
        self.assertNotIn("ADJCHANGE", text)  # severity 5

    def test_ntp_duplex_poe_stp(self):
        self.assertEqual(statuses(run("ntp", context())), [c.OK])
        self.assertEqual(statuses(run("duplex", context())), [c.OK])
        half = fixture("hc_show_interfaces.txt").replace("Full Duplex", "Half-duplex").replace(
            "Full-duplex", "Half-duplex")
        self.assertEqual(run("duplex", context(overrides={c.SHOW_INTERFACES: half}))[0]["status"], c.WARNING)
        poe = run("poe", context())
        self.assertEqual(statuses(poe), [c.ALERT, c.WARNING])
        self.assertIn("Gi1/0/2: faulty", poe[0]["details"])
        self.assertIn("Gi2/0/1: power-deny - C9130AXI-B", poe[0]["details"])
        rows = run("stp_inconsistent", context())
        self.assertEqual(rows[0]["status"], c.ALERT)
        self.assertIn("Gi1/0/48 (VLAN0020): Root Inconsistent", rows[0]["details"])


class RoutingDiagnosisTest(SimpleTestCase):
    def test_followup_asks_for_route_to_bad_peers(self):
        ctx = context()
        commands = c.followup_commands(["routing"], "cisco_xe", ctx.outputs, ctx.thresholds)
        self.assertIn(PEER_ROUTE, commands)
        self.assertIn("show ip route 10.1.99.3", commands)  # OSPF neighbour stuck in INIT
        self.assertEqual(commands[-1], c.SHOW_IP_ROUTE)

    def test_no_followup_when_all_up(self):
        outputs = {c.BGP_SUMMARY: fixture("hc_bgp_summary.txt").split("10.255.1.2")[0],
                   c.OSPF_NEIGHBORS: fixture("hc_ospf.txt").replace("INIT/DROTHER", "FULL/BDR")}
        self.assertEqual(c.followup_commands(["routing"], "cisco_xe", outputs, c.DEFAULT_THRESHOLDS), [])

    def test_bgp_down_says_why_which_interface_and_new_path(self):
        rows = run("routing", routing_context())
        bgp = next(r for r in rows if "BGP 10.255.1.2" in r["message"])
        self.assertEqual(bgp["status"], c.ALERT)
        self.assertIn("is Idle", bgp["message"])
        text = "\n".join(bgp["details"])
        self.assertIn("description 'ISP-A primary internet'", text)
        self.assertIn("Down for 00:17:49", text)
        self.assertIn("hold time expired", text)
        self.assertIn("dropped 4 times", text)
        self.assertIn("via connected on GigabitEthernet0/0/1", text)
        self.assertIn("Interface GigabitEthernet0/0/1 'LTE backup | MSI-WAN' is down, line protocol down", text)
        self.assertIn("2 route(s) used 10.255.1.2 24 h ago", text)
        self.assertIn("0.0.0.0/0: now 0.0.0.0/0 via 10.255.3.2", text)
        self.assertIn("10.50.0.0/16: no longer in the table, so it follows the default route 0.0.0.0/0 via "
                      "10.255.3.2", text)
        ospf = next(r for r in rows if "OSPF" in r["message"])
        self.assertEqual(ospf["status"], c.ALERT)
        self.assertIn("on Vlan99 stuck in INIT/DROTHER", ospf["message"])
        info = rows[-1]
        self.assertEqual(info["status"], c.INFO)
        self.assertEqual(len(info["metrics"]["peers"]), 5)

    def test_neighbour_that_disappeared_is_reported(self):
        previous = {"routing": {"metrics": {"peers": [
            {"proto": "OSPF", "vrf": "", "neighbor": "10.0.0.99", "address": "10.1.97.2", "interface": "Vlan97"},
        ]}, "age": None}}
        rows = run("routing", routing_context(previous=previous))
        gone = next(r for r in rows if "10.0.0.99" in r["message"])
        self.assertEqual(gone["status"], c.ALERT)
        self.assertIn("on Vlan97 is no longer listed", gone["message"])
        self.assertIn("Interface Vlan97 (not found in 'show interfaces').", gone["details"])
        commands = c.followup_commands(["routing"], "cisco_xe", {c.OSPF_NEIGHBORS: ""}, c.DEFAULT_THRESHOLDS,
                                       previous)
        self.assertIn("show ip route 10.1.97.2", commands)

    def test_no_route_to_peer(self):
        rows = run("routing", routing_context(overrides={PEER_ROUTE: "% Network not in table"}))
        bgp = next(r for r in rows if "BGP 10.255.1.2" in r["message"])
        self.assertIn("No route to 10.255.1.2 now, so the session cannot come up.", bgp["details"])

    def test_without_history(self):
        rows = run("routing", routing_context(history={}))
        bgp = next(r for r in rows if "BGP 10.255.1.2" in r["message"])
        self.assertTrue(any("Routes from 24 h ago are not available" in line for line in bgp["details"]))

    def test_all_up(self):
        overrides = {c.BGP_SUMMARY: fixture("hc_bgp_summary.txt").split("10.255.1.2")[0],
                     c.BGP_NEIGHBORS: "", c.OSPF_NEIGHBORS: fixture("hc_ospf.txt").replace("INIT/", "FULL/")}
        rows = run("routing", context(overrides=overrides))
        self.assertEqual(statuses(rows), [c.OK])
        self.assertIn("All 3 routing neighbour(s) are up.", rows[0]["message"])  # 2 OSPF, 1 EIGRP


class ReadOnlyGuardTest(SimpleTestCase):
    def test_every_planned_command_is_read_only(self):
        for platform in ("cisco_ios", "cisco_xe", "cisco_nxos"):
            commands, _ = c.plan_commands(c.CHECKS, platform, c.DEFAULT_THRESHOLDS)
            for command in commands:
                self.assertTrue(sshutil.is_read_only(command), command)
        for command in COMMAND_FILES:
            self.assertTrue(sshutil.is_read_only(command), command)

    def test_blocks_anything_else(self):
        for command in ("configure terminal", "conf t", "write memory", "copy run start", "reload", "clear counters",
                        "debug all", "show run | redirect flash:x", "show run | tee flash:x", "show ver > flash:x",
                        "show clock\nreload", "ping 8.8.8.8; reload", "delete flash:x", "  interface Gi1/0/1"):
            self.assertFalse(sshutil.is_read_only(command), command)

    def test_send_refuses_without_touching_the_device(self):
        class Conn:
            sent = []

            def send_command(self, command, **_):
                self.sent.append(command)

        conn = Conn()
        output, error = sshutil.send(conn, "configure terminal", 10)
        self.assertIsNone(output)
        self.assertIn("only show, ping and traceroute", error)
        self.assertEqual(conn.sent, [])


class AllChecksIntentTest(SimpleTestCase):
    def test_all_checks_on_a_device(self):
        for text in ("run all checks on az93 core", "troubleshoot AZ93-CORE, run everything",
                     "all possible checks on az93-core", "full check of az93 core"):
            req = parse_request(text, LOCATIONS, DEVICES)
            self.assertEqual(req.device_ids, [11], text)
            self.assertEqual(req.levels, [1, 2, 3], text)
            self.assertFalse(req.escalate, text)

    def test_level3_and_topics(self):
        self.assertEqual(parse_request("deep dive on az93 core", LOCATIONS, DEVICES).levels, [3])
        self.assertEqual(parse_request("check bgp on az93 cedge", LOCATIONS, DEVICES).check_ids, ["routing"])
        self.assertEqual(parse_request("power supply on az93 core", LOCATIONS, DEVICES).check_ids, ["hardware"])
        self.assertEqual(parse_request("err-disabled ports at az93", LOCATIONS, DEVICES).check_ids,
                         ["err_disabled"])
        self.assertEqual(parse_request("power cycle at az93", LOCATIONS, DEVICES).check_ids, ["reboot"])
