"""Collector task with a fake SSH connection, storage dedupe, lookups, and the jobs end to end."""

from types import SimpleNamespace
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from nautobot.apps.testing import TransactionTestCase, create_job_result_and_run_job

from nautobot_network_state.collector.runner import collect_device
from nautobot_network_state.collector.store import index_device_config, save_snapshot
from nautobot_network_state.lookup import config_ip_search, host_lookup
from nautobot_network_state.models import ArpEntry, ConfigIPIndex, DeviceCollectionStatus, HostLocation, StateSnapshot

from .helpers import FakeConnection, fixture, make_device

ALL_TYPES = ["arp", "mac", "interfaces", "cdp", "routes", "running_config"]


def fake_task(conn, platform="cisco_ios", name="access-sw-01"):
    host = SimpleNamespace(platform=platform, name=name, get_connection=lambda *a, **k: conn)
    return SimpleNamespace(host=host, nornir=SimpleNamespace(config=None))


class CollectTaskTest(TestCase):
    def test_collects_all_types_including_vrf_arp(self):
        conn = FakeConnection()
        result = collect_device(fake_task(conn), ALL_TYPES, collect_vrf_arp=True).result
        self.assertEqual(set(result["data"]), set(ALL_TYPES))
        self.assertIn("show ip arp vrf MGMT", conn.sent)
        self.assertIn({"ip": "192.168.0.10", "mac": "005056000010", "interface": "GigabitEthernet0/0",
                       "vrf": "MGMT", "own": False}, result["data"]["arp"])

    def test_unsupported_command_is_skipped_not_stored_empty(self):
        conn = FakeConnection({"show interfaces status": "% Invalid input detected at '^' marker."})
        result = collect_device(fake_task(conn), ["interfaces"]).result
        self.assertNotIn("interfaces", result["data"])
        self.assertIn("interfaces", result["skipped"])

    def test_unsupported_platform_fails(self):
        result = collect_device(fake_task(FakeConnection(), platform="juniper_junos"), ["arp"])
        self.assertTrue(result.failed)


class StoreAndLookupTest(TestCase):
    def setUp(self):
        self.device = make_device()

    def test_snapshot_written_only_on_change(self):
        now = timezone.now()
        self.assertTrue(save_snapshot(self.device, "arp", [{"vrf": "", "ip": "1.1.1.1", "mac": "aabbccddeeff"}], now))
        self.assertFalse(save_snapshot(self.device, "arp", [{"vrf": "", "ip": "1.1.1.1", "mac": "aabbccddeeff"}], now))
        self.assertTrue(save_snapshot(self.device, "arp", [{"vrf": "", "ip": "1.1.1.2", "mac": "aabbccddeeff"}], now))
        self.assertEqual(StateSnapshot.objects.filter(device=self.device).count(), 2)

    def test_config_ip_search(self):
        index_device_config(self.device, fixture("running_config.txt"), "golden_config", timezone.now())
        queryset, error = config_ip_search("10.1.20.55")
        self.assertEqual(error, "")
        lines = {hit.line for hit in queryset}
        # The ACL that names the host, and the interface whose subnet contains it.
        self.assertIn("permit ip host 10.1.20.55 any", lines)
        self.assertIn("ip address 10.1.20.1 255.255.255.0", lines)
        exact, _ = config_ip_search("10.1.20.55", include_containing=False)
        self.assertEqual({hit.line for hit in exact}, {"permit ip host 10.1.20.55 any"})
        prefix, _ = config_ip_search("10.9.9.0/24")
        self.assertEqual(len({hit.ip_address for hit in prefix}), 6)
        _, error = config_ip_search("hello")
        self.assertTrue(error)


class CollectorJobTest(TransactionTestCase):
    """Runs the real Job with Nornir replaced by the fake connection."""

    databases = ("default", "job_logs")

    def setUp(self):
        super().setUp()
        self.device = make_device()

    def _fake_run_batch(self, queryset, data_types, collect_vrf_arp, read_timeout):  # pylint: disable=unused-argument
        results = {}
        for device in queryset:
            result = collect_device(fake_task(FakeConnection(), name=device.name), data_types, collect_vrf_arp)
            results[device.name] = _Multi(result)
        return results

    def test_collect_job_end_to_end(self):
        with mock.patch("nautobot_network_state.jobs.device_scope") as scope, \
                mock.patch("nautobot_network_state.collector.runner.run_batch", side_effect=self._fake_run_batch):
            from nautobot.dcim.models import Device  # pylint: disable=import-outside-toplevel

            scope.return_value = Device.objects.filter(pk=self.device.pk)
            job_result = create_job_result_and_run_job(
                "nautobot_network_state.jobs", "CollectNetworkState", data_types=ALL_TYPES
            )
        self.assertEqual(job_result.status, "SUCCESS", job_result.result)
        self.assertEqual(HostLocation.objects.count(), 3)
        self.assertEqual(ArpEntry.objects.count(), 3)  # 2 global (own address skipped) + 1 in VRF MGMT
        self.assertTrue(ConfigIPIndex.objects.filter(device=self.device).exists())
        self.assertIsNotNone(DeviceCollectionStatus.objects.get(device=self.device).last_success)

        found = host_lookup("10.1.20.55")
        self.assertEqual(found["current"].interface_name, "GigabitEthernet1/0/5")
        self.assertEqual(found["current"].vlan, 20)
        self.assertIsNotNone(found["current"].interface)
        self.assertEqual(found["current"].port_description, "Desk 12")
        self.assertEqual(host_lookup("AA:BB:CC:DD:EE:FF")["current"].interface_name, "GigabitEthernet1/0/5")
        self.assertEqual(len(host_lookup("ccdd")["locations"]), 2)
        # Uplink MACs are never a host location.
        self.assertIsNone(host_lookup("1111.2222.3333")["current"])

        # Second run with nothing changed: no new snapshots, last_seen moves forward.
        before = StateSnapshot.objects.count()
        with mock.patch("nautobot_network_state.jobs.device_scope") as scope, \
                mock.patch("nautobot_network_state.collector.runner.run_batch", side_effect=self._fake_run_batch):
            from nautobot.dcim.models import Device  # pylint: disable=import-outside-toplevel

            scope.return_value = Device.objects.filter(pk=self.device.pk)
            create_job_result_and_run_job("nautobot_network_state.jobs", "CollectNetworkState", data_types=ALL_TYPES)
        self.assertEqual(StateSnapshot.objects.count(), before)
        self.assertEqual(HostLocation.objects.count(), 3)

    def test_purge_job(self):
        old = timezone.now() - timezone.timedelta(days=120)
        HostLocation.objects.create(mac="aabbccddeeff", vlan=1, device=self.device, interface_name="Gi1",
                                    first_seen=old, last_seen=old)
        save_snapshot(self.device, "arp", [{"vrf": "", "ip": "10.0.0.1", "mac": "aabbccddeeff"}], old)
        save_snapshot(self.device, "arp", [{"vrf": "", "ip": "10.0.0.2", "mac": "aabbccddeeff"}], old)
        job_result = create_job_result_and_run_job("nautobot_network_state.jobs", "PurgeOldState")
        self.assertEqual(job_result.status, "SUCCESS", job_result.result)
        self.assertEqual(HostLocation.objects.count(), 0)
        self.assertEqual(StateSnapshot.objects.count(), 1)  # newest kept as a baseline


class _Multi(list):
    """Minimal stand-in for a Nornir MultiResult."""

    def __init__(self, result):
        super().__init__([result])
        self.failed = result.failed
