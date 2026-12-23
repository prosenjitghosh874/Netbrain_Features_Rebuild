"""Health check parsers, checks and the plain-text request parser against captured Cisco output (no database)."""

from datetime import datetime, timedelta

from django.test import SimpleTestCase

from nautobot_network_state.health import checks as c
from nautobot_network_state.health import parsers as p
from nautobot_network_state.health.intent import parse_request

from .fixtures import COMMAND_FILES, fixture


def context(platform="cisco_xe", second=True, overrides=None, **kwargs):
    thresholds = dict(c.DEFAULT_THRESHOLDS)
    commands, _ = c.plan_commands(c.CHECKS, platform, thresholds)
    outputs = {cmd: fixture(COMMAND_FILES[cmd]) if cmd in COMMAND_FILES else "% Invalid input detected"
               for cmd in commands}
    outputs.update(overrides or {})
    sample = {c.SHOW_INTERFACES: fixture("hc_show_interfaces_2.txt"), c.QFP_DROPS: fixture("hc_qfp_2.txt")}
    return c.DeviceContext(name="AZ93-CEDGE", platform=platform, outputs=outputs, second=sample if second else {},
                           sample_seconds=31 if second else 0, thresholds=thresholds, **kwargs)


def run(check_id, ctx):
    return c.sort_findings(c.CHECKS_BY_ID[check_id].run(ctx))


def statuses(rows):
    return [row["status"] for row in rows]


class ParserTest(SimpleTestCase):
    def test_durations(self):
        self.assertEqual(p.parse_short_duration("7w2d"), timedelta(days=51))
        self.assertEqual(p.parse_short_duration("1d03h"), timedelta(days=1, hours=3))
        self.assertEqual(p.parse_short_duration("00:12:33"), timedelta(minutes=12, seconds=33))
        self.assertEqual(p.parse_short_duration("1:02:30:11"), timedelta(days=1, hours=2, minutes=30, seconds=11))
        self.assertIsNone(p.parse_short_duration("NA"))
        self.assertEqual(p.parse_uptime("120 day(s), 3 hour(s), 2 minute(s)"),
                         timedelta(days=120, hours=3, minutes=2))

    def test_version_reads_stack_serials_and_reload_reason(self):
        info = p.parse_version(fixture("hc_show_version.txt"))
        self.assertEqual(info["serials"], ["FDO2215B0Q6", "FDO2215B0QY"])
        self.assertEqual(info["uptime_text"], "42 weeks, 2 days, 11 hours, 2 minutes")
        self.assertEqual(info["reload_reason"], "Reload Command")

    def test_interfaces(self):
        rows = p.parse_interfaces(fixture("hc_show_interfaces.txt"))
        self.assertEqual(rows["GigabitEthernet0/0/3"]["crc"], 2)
        self.assertEqual(rows["GigabitEthernet0/0/3"]["in_bps"], 1838000)
        self.assertEqual(rows["GigabitEthernet1/0/16"]["output_drops"], 628)
        self.assertEqual(rows["GigabitEthernet0/0/1"]["status"], "down")

    def test_link_events_use_device_year(self):
        events = p.parse_link_events("Dec 31 23:59:00: %LINK-3-UPDOWN: Interface Gi1/0/1, changed state to down",
                                     datetime(2027, 1, 1, 0, 5))
        self.assertEqual(events[0]["time"].year, 2026)

    def test_nxos_resources(self):
        text = ("CPU states  :   3.50% user,   2.00% kernel,   94.50% idle\n"
                "Memory usage:   16400084K total,   7041532K used,   9358552K free\n")
        self.assertEqual(p.parse_cpu(text)["five_min"], 6)
        self.assertEqual(p.parse_memory(text)["percent"], 43)


class CheckTest(SimpleTestCase):
    def test_level1_healthy_parts(self):
        ctx = context()
        self.assertEqual(statuses(run("reboot", ctx)), ["ok"])
        self.assertEqual(statuses(run("cpu_memory", ctx)), ["ok", "ok"])
        self.assertEqual(statuses(run("internet_ping", ctx)), ["ok"])

    def test_recent_reboot_alerts(self):
        text = fixture("hc_show_version.txt").replace("42 weeks, 2 days, 11 hours, 2 minutes", "3 hours, 2 minutes")
        rows = run("reboot", context(overrides={c.SHOW_VERSION: text}))
        self.assertEqual(rows[0]["status"], "alert")
        self.assertIn("Rebooted 3h 2m ago", rows[0]["message"])
        self.assertIn("Last reload reason: Reload Command", rows[0]["details"])

    def test_high_cpu_lists_top_processes(self):
        text = fixture("hc_show_processes_cpu.txt").replace("one minute: 6%; five minutes: 5%",
                                                            "one minute: 95%; five minutes: 92%")
        rows = run("cpu_memory", context(overrides={c.SHOW_CPU: text}))
        self.assertEqual(rows[0]["status"], "alert")
        self.assertIn("Top process: IOSD ipc task (1.15% over 5 min)", rows[0]["details"])

    def test_wan_uses_description_and_circuit_commit_rate(self):
        rows = run("wan_bandwidth", context())
        self.assertEqual(rows[0]["status"], "alert")  # LTE backup link is down
        self.assertIn("GigabitEthernet0/0/1", rows[0]["message"])
        # A 50 Mbit circuit in Nautobot makes 45 Mbit/s on Gi1/0/16 a 90% alert.
        rows = run("wan_bandwidth", context(wan_interfaces={"GigabitEthernet1/0/16": 50000}))
        gi16 = [r for r in rows if "GigabitEthernet1/0/16" in r["message"]][0]
        self.assertEqual(gi16["status"], "alert")
        self.assertIn("90.0% of commit rate", gi16["message"])

    def test_config_change_and_unsaved(self):
        rows = run("config_change", context())
        self.assertEqual(statuses(rows), ["warning", "warning"])
        self.assertIn("by netadmin", rows[0]["message"])
        self.assertIn("unsaved", rows[1]["message"])
        rows = run("config_change", context(overrides={c.CONFIG_HEADER: "! No configuration change since last restart"}))
        self.assertEqual(statuses(rows), ["ok"])

    def test_interface_errors_live_sample(self):
        rows = run("interface_errors", context())
        self.assertEqual(statuses(rows), ["alert", "warning"])
        self.assertIn("GigabitEthernet0/0/3", rows[0]["message"])
        self.assertIn("CRC errors 2 to 4", rows[0]["message"])
        self.assertIn("Output drops 628 to 1077", rows[1]["message"])
        self.assertEqual(rows[0]["metrics"]["counters"]["GigabitEthernet1/0/16"]["output_drops"], 1077)

    def test_interface_errors_against_previous_run(self):
        previous = {"interface_errors": {"age": timedelta(hours=2), "metrics": {"counters": {
            "GigabitEthernet1/0/16": {"output_drops": 600}, "GigabitEthernet0/0/3": {"crc": 2, "input_errors": 2},
        }}}}
        rows = run("interface_errors", context(second=False, previous=previous))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "warning")
        self.assertIn("Output drops 600 to 628 since the last check 2h ago", rows[0]["message"])

    def test_interface_errors_first_run(self):
        rows = run("interface_errors", context(second=False))
        self.assertEqual(statuses(rows), ["ok"])
        self.assertIn("first run", rows[0]["message"])

    def test_stp_only_alerts_on_recent_changes(self):
        rows = run("stp", context())
        self.assertEqual(statuses(rows), ["alert"])
        self.assertIn("VLAN0020", rows[0]["message"])
        self.assertIn("from GigabitEthernet1/0/32", rows[0]["message"])

    def test_flaps_in_window(self):
        rows = run("flaps", context())
        self.assertEqual(statuses(rows), ["alert", "warning"])
        self.assertIn("GigabitEthernet1/0/32 - Security hardware went down 3 times", rows[0]["message"])
        self.assertNotIn("GigabitEthernet1/0/5", " ".join(r["message"] for r in rows))  # 10 days old

    def test_bfd_and_qfp(self):
        rows = run("bfd", context())
        self.assertEqual(statuses(rows), ["alert", "alert"])
        rows = run("qfp_drops", context())
        self.assertEqual(rows[0]["status"], "alert")
        self.assertEqual(rows[0]["details"][0], "TailDrop: +250 packets")
        ctx = context()
        ctx.thresholds["qfp_ignore_causes"] = ["TailDrop"]
        self.assertEqual(run("qfp_drops", ctx)[0]["status"], "warning")

    def test_switch_skips_sdwan_checks(self):
        ctx = context(platform="cisco_ios")
        self.assertEqual(statuses(run("bfd", ctx)), ["skipped"])
        self.assertEqual(statuses(run("qfp_drops", ctx)), ["skipped"])

    def test_unsupported_command_is_not_applicable(self):
        rows = run("bfd", context(overrides={c.BFD_SESSIONS: "% Invalid input detected at '^' marker."}))
        self.assertEqual(statuses(rows), ["skipped"])

    def test_changes_since_yesterday(self):
        from nautobot_network_state.collector.profiles import normalize_cdp, normalize_interfaces, parse

        cdp = normalize_cdp(parse("cisco_ios", "show cdp neighbors detail", fixture("show_cdp_neighbors_detail.txt")))
        intf = normalize_interfaces(parse("cisco_ios", "show interfaces status", fixture("show_interfaces_status.txt")))
        old_cdp = cdp + [{"local_port": "GigabitEthernet1/0/47", "neighbor": "old-sw", "neighbor_port": "Gi1/0/1",
                          "platform": "", "mgmt_ip": "", "capabilities": "Switch"}]
        old_intf = [dict(r, status="connected") for r in intf]
        then = datetime(2026, 12, 19, 14, 0)
        now_status = fixture("show_interfaces_status.txt").replace("Printer            connected ",
                                                                   "Printer            err-disabled")
        rows = run("changes", context(overrides={"show interfaces status": now_status}, history={"cdp": {"rows": old_cdp, "captured_at": then},
                                               "interfaces": {"rows": old_intf, "captured_at": then}}))
        self.assertEqual(rows[0]["status"], "alert")
        self.assertIn("old-sw", rows[0]["message"])
        self.assertIn("GigabitEthernet1/0/6 (Printer) was connected 24 hours ago and is now err-disabled.",
                      [r["message"] for r in rows])

    def test_plan_dedupes_commands_and_samples(self):
        commands, sampled = c.plan_commands(c.CHECKS, "cisco_ios", c.DEFAULT_THRESHOLDS)
        self.assertEqual(commands[0], "show clock")
        self.assertEqual(commands.count("show interfaces"), 1)
        self.assertEqual(sampled, ["show interfaces"])  # QFP is IOS-XE only
        self.assertNotIn(c.BFD_SESSIONS, commands)


LOCATIONS = [(1, "AZ93"), (2, "AZ94"), (3, "CA10 Fresno Office"), (4, "TX01"), (5, "TX01-Annex")]
DEVICES = [(11, "AZ93-CORE", 1), (12, "AZ93-ACCESS", 1), (13, "AZ93-CEDGE", 1), (21, "NV05-CORE", 6)]


class IntentTest(SimpleTestCase):
    def test_site_issue_runs_level1_with_escalation(self):
        req = parse_request("there seems to be a network issue in site AZ93", LOCATIONS, DEVICES)
        self.assertEqual(req.location_id, 1)
        self.assertEqual(req.levels, [1])
        self.assertTrue(req.escalate)

    def test_device_and_topic(self):
        req = parse_request("check STP on AZ93-CORE", LOCATIONS, DEVICES)
        self.assertEqual(req.device_ids, [11])
        self.assertEqual(req.check_ids, ["stp"])
        self.assertFalse(req.escalate)

    def test_level2(self):
        req = parse_request("level 2 at az93", LOCATIONS, DEVICES)
        self.assertEqual(req.levels, [1, 2])

    def test_multiword_site(self):
        req = parse_request("users at CA10 Fresno Office say wifi is slow", LOCATIONS, DEVICES)
        self.assertEqual(req.location_id, 3)
        # "wifi" and "slow" are symptoms: the checks that explain them, with Level 2 to follow.
        self.assertIn("flaps", req.check_ids)
        self.assertIn("wan_bandwidth", req.check_ids)
        self.assertTrue(req.escalate)

    def test_ambiguous_partial(self):
        req = parse_request("issue at tx0", LOCATIONS, DEVICES)
        self.assertFalse(req.resolved)
        self.assertEqual({pk for pk, _ in req.candidates}, {4, 5})

    def test_site_found_from_device_prefix(self):
        req = parse_request("NV05 is down", LOCATIONS, DEVICES)
        self.assertEqual(req.location_id, 6)

    def test_nothing_found(self):
        req = parse_request("everything is broken", LOCATIONS, DEVICES)
        self.assertFalse(req.resolved)
        self.assertTrue(req.error)


class SmarterIntentTest(SimpleTestCase):
    """Typos, spaced names, symptoms and interfaces, without any AI or outside service."""

    LOCS = [(1, "ZIN110"), (2, "ZIN111"), (3, "AZ93")]
    DEVS = [(11, "ZIN110-CORE", 1), (12, "ZIN110-ACCESS-01", 1), (21, "AZ93-CORE", 3), (22, "AZ93-ACCESS", 3)]

    def parse(self, text):
        return parse_request(text, self.LOCS, self.DEVS)

    def test_spaced_site_name(self):
        self.assertEqual(self.parse("network issue at zin 110").location_id, 1)

    def test_letter_o_for_zero(self):
        req = self.parse("issue at zin11O")
        self.assertEqual(req.location_id, 1)
        self.assertIn("Read 'zin11o' as site ZIN110.", req.notes)

    def test_close_names_are_not_guessed(self):
        # ZIN11 is as close to ZIN110 as to ZIN111: ask instead of guessing.
        self.assertFalse(self.parse("issue at zin11").location_id and not self.parse("issue at zin11").candidates)

    def test_device_typo_and_spaces(self):
        self.assertEqual(self.parse("check zin110 cor").device_ids, [11])
        self.assertEqual(self.parse("az93-acess errors").device_ids, [22])
        self.assertEqual(self.parse("cpu on zin110 core").device_ids, [11])

    def test_topic_typo(self):
        req = self.parse("spaning tree at AZ93")
        self.assertEqual(req.check_ids, ["stp"])

    def test_symptoms(self):
        req = self.parse("internet down at az93")
        self.assertIn("internet_ping", req.check_ids)
        self.assertIn("reboot", req.check_ids)
        self.assertTrue(req.escalate)
        self.assertIn("phones", " ".join(self.parse("phones choppy at AZ93").notes))

    def test_interface_on_device(self):
        req = self.parse("check utilization of Te1/1/1 on ZIN110-CORE")
        self.assertEqual(req.device_ids, [11])
        self.assertEqual(req.interfaces, ["TenGigabitEthernet1/1/1"])
        self.assertEqual(req.check_ids, ["interface_usage"])
        self.assertFalse(req.escalate)
        self.assertEqual(self.parse("check po101 and gi 1/0/48 on zin110 core").interfaces,
                         ["Port-channel101", "GigabitEthernet1/0/48"])

    def test_interface_without_device_asks(self):
        req = self.parse("check Te1/1/1 at ZIN110")
        self.assertIn("Which device", req.error)

    def test_not_interfaces(self):
        from nautobot_network_state.health.intent import find_interfaces  # pylint: disable=import-outside-toplevel

        self.assertEqual(find_interfaces("ap 3 at AZ93-CORE, level 2"), [])


class InterfaceUsageCheckTest(SimpleTestCase):
    def _ctx(self, targets, first, second=None):
        return c.DeviceContext(name="core", platform="cisco_ios", outputs={c.SHOW_INTERFACES: first},
                               second={c.SHOW_INTERFACES: second} if second else {}, sample_seconds=30,
                               targets=targets)

    def test_usage_and_errors(self):
        first = fixture("hc_show_interfaces.txt")
        second = fixture("hc_show_interfaces_2.txt")
        names = list(p.parse_interfaces(first))
        rows = c.CHECKS_BY_ID["interface_usage"].run(self._ctx([names[0], "Te9/9/9"], first, second))
        texts = " ".join(r["message"] for r in rows)
        self.assertIn(names[0], texts)
        self.assertIn("was not found on this device", texts)
        self.assertTrue(any("in " in r["message"] and "out " in r["message"] for r in rows))

    def test_abbreviation_matches(self):
        text = ("TenGigabitEthernet1/1/1 is up, line protocol is up (connected)\n"
                "  Description: to ACCESS-01\n  MTU 1500 bytes, BW 10000000 Kbit/sec, DLY 10 usec,\n"
                "  5 minute input rate 9500000000 bits/sec, 700000 packets/sec\n"
                "  5 minute output rate 1200000000 bits/sec, 100000 packets/sec\n")
        rows = c.CHECKS_BY_ID["interface_usage"].run(self._ctx(["Te1/1/1"], text))
        self.assertEqual(rows[0]["status"], "alert")  # 95% in
        self.assertIn("in 9.5 Gbit/s (95.0%)", rows[0]["message"])

    def test_not_in_levels(self):
        self.assertNotIn("interface_usage", [x.id for x in c.checks_for([1, 2])])
        self.assertIn("interface_usage", [x.id for x in c.checks_for([], ["interface_usage"])])
