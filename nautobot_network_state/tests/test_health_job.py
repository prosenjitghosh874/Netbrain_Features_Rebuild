"""Site Health Check job end to end (Nornir replaced by a fake connection) and its pages."""

from types import SimpleNamespace
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from nautobot.apps.testing import TestCase, TransactionTestCase, create_job_result_and_run_job
from nautobot.dcim.models import Device

from nautobot_network_state.health.runner import run_device_commands
from nautobot_network_state.models import HealthCheckResult, HealthCheckRun

from .helpers import FakeConnection, fixture, make_device

SECOND = {"show interfaces": "hc_show_interfaces_2.txt",
          "show platform hardware qfp active statistics drop": "hc_qfp_2.txt"}


class SampledConnection(FakeConnection):
    """Answers the second run of a counter command with the later capture."""

    def send_command(self, command, **kwargs):
        if command in SECOND and command in self.sent:
            self.sent.append(command)
            return fixture(SECOND[command])
        return super().send_command(command, **kwargs)


class _Multi(list):
    def __init__(self, result, exception=None):
        super().__init__([SimpleNamespace(result=result.result if result else "", exception=exception)])
        self.failed = exception is not None


def fake_batch(unreachable=()):
    def _run(queryset, plans, sample_seconds, read_timeout, thresholds=None):  # pylint: disable=unused-argument
        results = {}
        for device in queryset:
            if device.name in unreachable:
                results[device.name] = _Multi(None, TimeoutError("TCP connection to device failed."))
                continue
            host = SimpleNamespace(name=device.name, platform=device.platform.network_driver,
                                   get_connection=lambda *a, **k: SampledConnection())
            task = SimpleNamespace(host=host, nornir=SimpleNamespace(config=None))
            results[device.name] = _Multi(run_device_commands(task, plans, sample_seconds=0.01,
                                                                 thresholds=thresholds))
        return results
    return _run


class SiteHealthCheckJobTest(TransactionTestCase):
    databases = ("default", "job_logs")

    def setUp(self):
        super().setUp()
        self.edge = make_device("AZ93-CEDGE", driver="cisco_xe", with_interfaces=False)
        self.switch = make_device("AZ93-ACCESS", driver="cisco_ios", with_interfaces=False)
        self.firewall = make_device("AZ93-FW", driver="paloalto_panos", with_interfaces=False)
        self.location = self.edge.location

    def _run_job(self, unreachable=(), **kwargs):
        with mock.patch("nautobot_network_state.jobs.device_scope") as scope, \
                mock.patch("nautobot_network_state.health.runner.run_health_batch", side_effect=fake_batch(unreachable)):
            scope.return_value = Device.objects.filter(pk__in=[self.edge.pk, self.switch.pk, self.firewall.pk]) \
                .select_related("platform").order_by("name")
            return create_job_result_and_run_job("nautobot_network_state.jobs", "SiteHealthCheck",
                                                 location=self.location.pk, **kwargs)

    def test_level1_escalates_to_level2(self):
        job_result = self._run_job(levels=["1"], escalate=True)
        self.assertEqual(job_result.status, "SUCCESS",
                         [entry.message for entry in job_result.job_log_entries.all()] + [job_result.traceback])
        run = HealthCheckRun.objects.get()
        self.assertEqual(run.status, "completed")
        self.assertTrue(run.escalated)
        self.assertEqual(run.device_count, 3)
        results = HealthCheckResult.objects.filter(run=run)
        self.assertTrue(results.filter(device=self.edge, check_id="interface_errors", status="alert").exists())
        self.assertTrue(results.filter(device=self.edge, check_id="bfd", status="alert").exists())
        self.assertTrue(results.filter(device=self.switch, check_id="bfd", status="skipped").exists())
        self.assertTrue(results.filter(device=self.firewall, check_id="platform", status="skipped").exists())
        self.assertGreater(run.summary["alert"], 0)

    def test_no_escalation_when_asked_not_to(self):
        self._run_job(levels=["1"], escalate=False)
        run = HealthCheckRun.objects.get()
        self.assertFalse(run.escalated)
        self.assertFalse(run.results.filter(level=2).exists())

    def test_unreachable_device_is_an_alert_and_others_still_run(self):
        job_result = self._run_job(unreachable=("AZ93-ACCESS",), checks=["reboot"], levels=[])
        self.assertEqual(job_result.status, "SUCCESS",
                         [entry.message for entry in job_result.job_log_entries.all()][-3:])
        run = HealthCheckRun.objects.get()
        row = run.results.get(device=self.switch)
        self.assertEqual((row.check_id, row.status), ("reachability", "alert"))
        self.assertIn("TCP connection to device failed.", row.details[0])
        self.assertTrue(run.results.filter(device=self.edge, check_id="reboot", status="ok").exists())

    def test_second_run_compares_with_first(self):
        self._run_job(checks=["stp"], levels=[], escalate=False)
        self._run_job(checks=["stp"], levels=[], escalate=False)
        latest = HealthCheckRun.objects.order_by("-created").first()
        self.assertTrue(latest.results.filter(device=self.edge, check_id="stp").exclude(metrics={}).exists())


@override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
class HealthCheckViewsTest(TestCase):
    user_permissions = ["nautobot_network_state.view_healthcheckrun", "nautobot_network_state.add_healthcheckrun",
                        "nautobot_network_state.view_hostlocation", "dcim.view_device", "dcim.view_location"]

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.device = make_device("AZ93-CORE")

    def test_page_renders(self):
        response = self.client.get(reverse("plugins:nautobot_network_state:health_check"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Or pick a site and devices")

    def test_text_request_shows_what_was_understood_then_runs(self):
        from nautobot.extras.models import Job as JobModel  # pylint: disable=import-outside-toplevel

        JobModel.objects.filter(job_class_name="SiteHealthCheck").update(enabled=True)
        url = reverse("plugins:nautobot_network_state:health_check")
        response = self.client.post(url, {"query": "network issue at HQ"})
        self.assertContains(response, "This is what I understood")
        self.assertContains(response, "every device at HQ")
        self.assertFalse(HealthCheckRun.objects.exists())
        with mock.patch("nautobot_network_state.views.JobResult.enqueue_job") as enqueue:
            enqueue.return_value = None
            response = self.client.post(url, {"query": "network issue at HQ", "location": self.device.location.pk,
                                              "levels": ["1"], "escalate": "on", "interfaces": "",
                                              "confirm": "True"})
        run = HealthCheckRun.objects.get()
        self.assertRedirects(response, run.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(run.location, self.device.location)
        self.assertEqual(run.levels, [1])
        self.assertTrue(run.escalate)
        kwargs = enqueue.call_args.kwargs["job_kwargs"]
        self.assertEqual(kwargs["run_id"], str(run.pk))

    def test_interface_request(self):
        from nautobot.extras.models import Job as JobModel  # pylint: disable=import-outside-toplevel

        JobModel.objects.filter(job_class_name="SiteHealthCheck").update(enabled=True)
        url = reverse("plugins:nautobot_network_state:health_check")
        response = self.client.post(url, {"query": "check utilization of Te1/1/1 on az93 core"})
        self.assertContains(response, "TenGigabitEthernet1/1/1")
        self.assertContains(response, "Interface usage, errors and drops")
        with mock.patch("nautobot_network_state.views.JobResult.enqueue_job", return_value=None):
            self.client.post(url, {"query": "x", "devices": [self.device.pk], "check_ids": ["interface_usage"],
                                   "interfaces": "TenGigabitEthernet1/1/1", "confirm": "True"})
        run = HealthCheckRun.objects.get()
        self.assertEqual(run.interfaces, ["TenGigabitEthernet1/1/1"])
        self.assertEqual(run.check_ids, ["interface_usage"])
        self.assertFalse(run.escalate)

    def test_unknown_site_shows_message(self):
        response = self.client.post(reverse("plugins:nautobot_network_state:health_check"),
                                    {"query": "everything is broken"})
        self.assertContains(response, "could not find a site")
        self.assertFalse(HealthCheckRun.objects.exists())

    def test_disabled_job_is_explained(self):
        from nautobot.extras.models import Job as JobModel  # pylint: disable=import-outside-toplevel

        JobModel.objects.filter(job_class_name="SiteHealthCheck").update(enabled=False)
        response = self.client.post(reverse("plugins:nautobot_network_state:health_check"),
                                    {"location": self.device.location.pk}, follow=True)
        self.assertContains(response, "not enabled")

    def test_results_page_and_text_report(self):
        run = HealthCheckRun.objects.create(location=self.device.location, levels=[1], status="completed")
        HealthCheckResult.objects.create(run=run, device=self.device, device_name="AZ93-CORE", check_id="stp",
                                         check_name="Spanning tree topology changes", level=2, status="alert",
                                         message="VLAN0020: topology change 00:12:33 ago from Gi1/0/32 (45 total).")
        HealthCheckResult.objects.create(run=run, device=self.device, device_name="AZ93-CORE", check_id="reboot",
                                         check_name="Power cycle check", level=1, status="ok",
                                         message="Not rebooted in the last 24 hours.")
        response = self.client.get(run.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Needs attention")
        self.assertContains(response, "[ALERT] AZ93-CORE - VLAN0020")
        self.assertContains(response, "[OK] AZ93-CORE - Not rebooted")
        self.assertContains(response, "Copy for Google Chat")


class WanCircuitsTest(TestCase):
    """WAN interfaces come from cables to circuits, read without the legacy Cable.termination_a lookups."""

    def setUp(self):
        super().setUp()
        from django.contrib.contenttypes.models import ContentType  # pylint: disable=import-outside-toplevel
        from nautobot.circuits.models import Circuit, CircuitTermination, CircuitType, Provider  # pylint: disable=import-outside-toplevel
        from nautobot.dcim.models import Cable, Interface  # pylint: disable=import-outside-toplevel
        from nautobot.extras.models import Status  # pylint: disable=import-outside-toplevel

        self.edge = make_device("ZIN110-CEDGE", driver="cisco_xe", with_interfaces=False)
        status = Status.objects.get(name="Active")
        for model in (Cable, CircuitTermination, Circuit):
            status.content_types.add(ContentType.objects.get_for_model(model))
        wan = Interface.objects.create(device=self.edge, name="GigabitEthernet0/0/0", type="1000base-t", status=status)
        lan = Interface.objects.create(device=self.edge, name="GigabitEthernet0/0/1", type="1000base-t", status=status)
        other = make_device("ZIN110-ACCESS", with_interfaces=False)
        uplink = Interface.objects.create(device=other, name="GigabitEthernet1/0/48", type="1000base-t", status=status)
        circuit = Circuit.objects.create(cid="CID-ZIN110", provider=Provider.objects.create(name="Lumen"),
                                         circuit_type=CircuitType.objects.create(name="Internet"), status=status,
                                         commit_rate=50000)
        term = CircuitTermination.objects.create(circuit=circuit, term_side="A", location=self.edge.location)
        Cable.objects.create(termination_a=term, termination_b=wan, status=status)
        Cable.objects.create(termination_a=lan, termination_b=uplink, status=status)

    def test_circuit_found(self):
        from nautobot_network_state.health.engine import wan_circuits  # pylint: disable=import-outside-toplevel

        self.assertEqual(wan_circuits(self.edge), {"GigabitEthernet0/0/0": 50000})

    def test_does_not_query_cable_by_termination_a(self):
        """Nautobot Cloud 3.2.9 rejects Cable.objects.filter(termination_a_id=...) with a FieldError."""
        from django.core.exceptions import FieldError  # pylint: disable=import-outside-toplevel
        from nautobot.dcim.models import Cable  # pylint: disable=import-outside-toplevel

        from nautobot_network_state.health.engine import wan_circuits  # pylint: disable=import-outside-toplevel

        with mock.patch.object(type(Cable.objects), "filter", side_effect=FieldError("termination_a_id")):
            self.assertEqual(wan_circuits(self.edge), {"GigabitEthernet0/0/0": 50000})

    def test_lookup_error_does_not_stop_the_check(self):
        from nautobot_network_state.health import engine  # pylint: disable=import-outside-toplevel

        with mock.patch.object(engine, "_circuit_links", side_effect=RuntimeError("boom")):
            self.assertEqual(engine.wan_circuits(self.edge), {})
