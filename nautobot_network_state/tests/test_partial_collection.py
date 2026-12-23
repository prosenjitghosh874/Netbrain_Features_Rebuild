"""One slow or failing command must not lose the rest of a device, errors must name the command, and devices
left out of a job must be logged with the reason."""

from unittest import mock

from django.test import TestCase
from netmiko.exceptions import ReadTimeout

from nautobot_network_state.collector.runner import collect_device
from nautobot_network_state.health.checks import CHECKS_BY_ID, WARNING, DeviceContext
from nautobot_network_state.health.runner import run_device_commands
from nautobot_network_state.jobs import exclusion_reason, log_excluded
from nautobot_network_state.sshutil import error_summary, first_line

from .helpers import FakeConnection, make_device
from .test_collector import fake_task

NETMIKO_TIMEOUT = ReadTimeout("\n\nPattern not detected: 'ZIN110\\\\-CORE\\\\#' in output.\n\nThings you might try...\n")


class ErrorTextTest(TestCase):
    def test_error_summary_skips_netmiko_blank_lines(self):
        self.assertEqual(error_summary(NETMIKO_TIMEOUT),
                         "ReadTimeout: Pattern not detected: 'ZIN110\\\\-CORE\\\\#' in output.")
        self.assertEqual(error_summary(ReadTimeout("")), "ReadTimeout")

    def test_first_line(self):
        self.assertEqual(first_line("\n\n  hello\nworld"), "hello")
        self.assertEqual(first_line(None), "")


class PartialCollectionTest(TestCase):
    def test_timeout_loses_only_that_command(self):
        conn = FakeConnection({"show mac address-table": NETMIKO_TIMEOUT})
        result = collect_device(fake_task(conn), ["arp", "mac", "interfaces", "cdp"], collect_vrf_arp=False)
        self.assertFalse(result.failed)
        self.assertEqual(set(result.result["data"]), {"arp", "interfaces", "cdp"})
        error = result.result["errors"]["mac"]
        self.assertIn("'show mac address-table' on cisco_ios failed after", error)
        self.assertIn("Pattern not detected", error)

    def test_dead_session_marks_the_rest_not_run(self):
        conn = FakeConnection({"show mac address-table": NETMIKO_TIMEOUT}, prompt_ok=False)
        result = collect_device(fake_task(conn), ["arp", "mac", "interfaces"], collect_vrf_arp=False)
        self.assertEqual(set(result.result["data"]), {"arp"})
        self.assertIn("stopped responding after 'show mac address-table'", result.result["errors"]["interfaces"])
        self.assertNotIn("show interfaces status", conn.sent)

    def test_nothing_collected_fails_with_the_command_named(self):
        conn = FakeConnection({"show ip arp": NETMIKO_TIMEOUT}, prompt_ok=False)
        result = collect_device(fake_task(conn), ["arp", "mac"], collect_vrf_arp=False)
        self.assertTrue(result.failed)
        self.assertIn("'show ip arp' on cisco_ios", result.result)

    def test_login_failure_is_named(self):
        task = fake_task(FakeConnection())
        task.host.hostname = "10.225.8.2"
        task.host.get_connection = mock.Mock(side_effect=NETMIKO_TIMEOUT)
        result = collect_device(task, ["arp"])
        self.assertTrue(result.failed)
        self.assertIn("Could not open SSH to 10.225.8.2 (cisco_ios): ReadTimeout: Pattern not detected", result.result)


class HealthPartialTest(TestCase):
    def test_health_runner_keeps_other_commands(self):
        conn = FakeConnection({"show version": NETMIKO_TIMEOUT})
        task = fake_task(conn)
        plans = {task.host.name: (["show version", "show clock"], [])}
        result = run_device_commands(task, plans, sample_seconds=0)
        self.assertFalse(result.failed)
        self.assertIn("show clock", result.result["outputs"])
        self.assertIn("'show version' on cisco_ios", result.result["errors"]["show version"])

    def test_check_with_failed_command_warns_instead_of_guessing(self):
        check = CHECKS_BY_ID["reboot"]
        commands = check.commands_for("cisco_ios", {})
        ctx = DeviceContext(name="x", platform="cisco_ios", outputs={}, errors={commands[0]: "timed out"})
        rows = check.run(ctx)
        self.assertEqual(rows[0]["status"], WARNING)
        self.assertIn(commands[0], rows[0]["message"])
        self.assertEqual(rows[0]["details"], ["timed out"])


class ExclusionReasonTest(TestCase):
    def setUp(self):
        super().setUp()
        self.device = make_device("ZIN110-ACCESS-01", with_interfaces=False)

    def test_no_primary_ip(self):
        self.assertIn("no primary IP", exclusion_reason(self.device))

    def test_unsupported_driver(self):
        other = make_device("ZIN110-AP", driver="cisco_wlc", with_interfaces=False)
        self.assertIn("'cisco_wlc', which the collector does not support", exclusion_reason(other))

    def test_status_not_active(self):
        from nautobot.extras.models import Status  # pylint: disable=import-outside-toplevel
        from nautobot.ipam.models import IPAddress, Namespace, Prefix  # pylint: disable=import-outside-toplevel

        status = Status.objects.get(name="Active")
        namespace, _ = Namespace.objects.get_or_create(name="Global")
        Prefix.objects.create(prefix="10.225.8.0/24", namespace=namespace, status=status)
        ip = IPAddress.objects.create(address="10.225.8.10/24", namespace=namespace, status=status)
        self.device.primary_ip4 = ip
        planned, _ = Status.objects.get_or_create(name="Planned")
        self.device.status = planned
        self.device.save()
        self.assertIn("status is Planned, not Active", exclusion_reason(self.device))

    def test_log_excluded_names_each_picked_device(self):
        logger = mock.Mock()
        count = log_excluded(logger, [], devices=[self.device])
        self.assertEqual(count, 1)
        args, kwargs = logger.warning.call_args
        self.assertIn("no primary IP", args[1])
        self.assertEqual(kwargs["extra"]["object"], self.device)


class ReadTimeoutOverrideTest(TestCase):
    def test_netmiko_internal_waits_follow_the_job_timeout(self):
        conn = FakeConnection()
        conn.read_timeout_override = None
        collect_device(fake_task(conn), ["arp"], collect_vrf_arp=False, read_timeout=300)
        self.assertEqual(conn.read_timeout_override, 300)
