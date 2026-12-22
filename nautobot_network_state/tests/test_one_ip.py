"""The One-IP Table: LAN segment, vendor, possible ports, search, unknown-only filter, DNS, export."""

from unittest import mock

from constance.test import override_config
from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from nautobot.apps.testing import TestCase, TransactionTestCase, create_job_result_and_run_job
from nautobot.extras.models import Status
from nautobot.ipam.models import IPAddress, Namespace, Prefix

from nautobot_network_state.collector import profiles as p
from nautobot_network_state.collector.store import update_arp_entries, update_host_locations
from nautobot_network_state.models import ArpEntry, HostLocation
from nautobot_network_state.utils import mac_vendor

from .helpers import fixture, make_device

ROUTES = p.normalize_routes(p.parse("cisco_ios", "show ip route", fixture("show_ip_route.txt")))


class PureTest(SimpleTestCase):
    def test_vendor(self):
        self.assertEqual(mac_vendor("00ea.bdaa.735d"), "Cisco Systems, Inc")
        self.assertEqual(mac_vendor("0004.f22e.1589"), "Polycom")
        self.assertEqual(mac_vendor("da:a1:19:00:00:01"), "")  # randomized (locally administered)

    def test_possible_ports(self):
        mac = [{"mac": f"{i:012x}", "vlan": 20, "port": "GigabitEthernet1/0/7", "type": "dynamic"} for i in range(60)]
        mac.append({"mac": "001122334455", "vlan": 20, "port": "GigabitEthernet1/0/5", "type": "dynamic"})
        kinds = p.classify_ports(mac, [], [], 50)
        self.assertEqual(kinds, {"GigabitEthernet1/0/7": "possible", "GigabitEthernet1/0/5": "access"})

    def test_connected_networks(self):
        self.assertEqual([str(n) for n, _ in p.connected_networks(ROUTES)], ["10.1.20.0/24"])
        panos = [{"vrf": "", "prefix": "10.20.0.0/24", "protocol": "A C", "nexthop_ip": "", "nexthop_if": "e1/2"}]
        self.assertEqual([str(n) for n, _ in p.connected_networks(panos)], ["10.20.0.0/24"])


def _ipam(address):
    status, _ = Status.objects.get_or_create(name="Active", defaults={"color": "4caf50"})
    status.content_types.add(ContentType.objects.get_for_model(IPAddress), ContentType.objects.get_for_model(Prefix))
    namespace, _ = Namespace.objects.get_or_create(name="Global")
    Prefix.objects.get_or_create(prefix="10.1.20.0/24", namespace=namespace, defaults={"status": status})
    IPAddress.objects.create(address=address, status=status, namespace=namespace)


def _populate(device):
    now = timezone.now()
    arp = [
        {"ip": "10.1.20.55", "mac": "00eabdaa735d", "interface": "Vlan20", "vrf": "", "own": False},
        {"ip": "10.1.20.56", "mac": "0004f22e1589", "interface": "Vlan20", "vrf": "", "own": False},
        {"ip": "10.1.20.57", "mac": "b4a9fc16eba9", "interface": "Vlan20", "vrf": "", "own": False},
    ]
    update_arp_entries(device, arp, now, route_rows=ROUTES)
    update_host_locations(
        device,
        [{"mac": "00eabdaa735d", "vlan": 20, "port": "GigabitEthernet1/0/5"},
         {"mac": "b4a9fc16eba9", "vlan": 20, "port": "GigabitEthernet1/0/7"}],
        {"GigabitEthernet1/0/5": "access", "GigabitEthernet1/0/7": "possible"},
        [{"port": "GigabitEthernet1/0/5", "description": "Desk 12"}],
        now,
    )


class StoreTest(TestCase):
    def test_arp_rows_get_segment_vendor_and_ipam_flag(self):
        device = make_device()
        _ipam("10.1.20.56/24")
        _populate(device)
        row = ArpEntry.objects.get(ip_address="10.1.20.55")
        self.assertEqual(row.lan_segment, "10.1.20.0/24")
        self.assertEqual(row.vendor, "Cisco Systems, Inc")
        self.assertFalse(row.in_nautobot)
        self.assertTrue(ArpEntry.objects.get(ip_address="10.1.20.56").in_nautobot)
        self.assertEqual(row.gateway, "access-sw-01.Vlan20")
        self.assertEqual(HostLocation.objects.get(mac="b4a9fc16eba9").kind, "possible")


@override_settings(EXEMPT_VIEW_PERMISSIONS=["*"])
class OneIPViewTest(TestCase):
    user_permissions = ["nautobot_network_state.view_arpentry", "nautobot_network_state.view_hostlocation"]

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.device = make_device()
        _ipam("10.1.20.56/24")
        _populate(self.device)
        ArpEntry.objects.filter(ip_address="10.1.20.57").update(dns_name="zpt05-vrcq74.ea.example.com")
        self.url = reverse("plugins:nautobot_network_state:arpentry_list")

    def _ips(self, **params):
        # Nautobot 3 loads list tables over HTMX; a plain GET renders the page shell with an empty table.
        response = self.client.get(self.url, {"per_page": 100, **params}, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        return {ip for ip in ("10.1.20.55", "10.1.20.56", "10.1.20.57") if f">{ip}<" in content}, content

    def test_page_buttons(self):
        content = self.client.get(self.url).content.decode()
        for text in ("Resolve All DNS", "Show Unknown End System Only", "Export CSV",
                     "Search by IP / MAC / LAN / DNS Name"):
            self.assertIn(text, content)

    def test_columns(self):
        _, content = self._ips()
        for text in ("LAN Segment", "Possible Switch Port", "Data Retrieved", "10.1.20.0/24", "Cisco Systems, Inc", "Polycom",
                     "access-sw-01.GigabitEthernet1/0/5", "access-sw-01.GigabitEthernet1/0/7",
                     "access-sw-01.Vlan20", "Desk 12", "ARP Table", "Resolve DNS"):
            self.assertIn(text, content)

    def test_search(self):
        self.assertEqual(self._ips(q="10.1.20.55")[0], {"10.1.20.55"})
        self.assertEqual(self._ips(q="10.1.20.0/24")[0], {"10.1.20.55", "10.1.20.56", "10.1.20.57"})
        self.assertEqual(self._ips(q="10.1.20.")[0], {"10.1.20.55", "10.1.20.56", "10.1.20.57"})
        self.assertEqual(self._ips(q="10.1.20.5")[0], set())
        self.assertEqual(self._ips(q="00:EA:BD:AA:73:5D")[0], {"10.1.20.55"})
        self.assertEqual(self._ips(q="f22e")[0], {"10.1.20.56"})
        self.assertEqual(self._ips(q="zpt05")[0], {"10.1.20.57"})

    def test_unknown_only(self):
        self.assertEqual(self._ips(unknown_only="true")[0], {"10.1.20.55", "10.1.20.57"})

    def test_export(self):
        response = self.client.get(reverse("plugins:nautobot_network_state:one_ip_export"),
                                   {"unknown_only": "true"})
        self.assertEqual(response.status_code, 200)
        lines = b"".join(response.streaming_content).decode().splitlines()
        self.assertTrue(lines[0].startswith("IP Address,LAN Segment,MAC Address,Vendor,Switch Port"))
        self.assertEqual(len(lines), 3)  # header + the two IPs not in IPAM
        self.assertIn("access-sw-01.GigabitEthernet1/0/5", lines[1])
        self.assertIn("10.1.20.0/24", lines[1])

    def test_resolve_one(self):
        entry = ArpEntry.objects.get(ip_address="10.1.20.55")
        with mock.patch("nautobot_network_state.dnslookup.lookup_ptr", return_value=("pc-12.example.com", "")):
            response = self.client.post(
                reverse("plugins:nautobot_network_state:one_ip_resolve_dns", kwargs={"pk": entry.pk}),
                {"return_url": self.url + "?q=10.1.20.55"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.url + "?q=10.1.20.55")
        entry.refresh_from_db()
        self.assertEqual(entry.dns_name, "pc-12.example.com")
        self.assertIsNotNone(entry.dns_resolved_at)


class ResolveJobTest(TransactionTestCase):
    databases = ("default", "job_logs")

    def test_resolve_all(self):
        device = make_device()
        _populate(device)
        names = {"10.1.20.55": "pc-55.example.com", "10.1.20.56": "", "10.1.20.57": "pc-57.example.com"}
        with mock.patch("nautobot_network_state.dnslookup.resolve_many", side_effect=lambda ips, *a, **k: {
                ip: names[ip] for ip in ips}):
            job_result = create_job_result_and_run_job("nautobot_network_state.jobs", "ResolveDNSNames")
        self.assertEqual(job_result.status, "SUCCESS", job_result.result)
        self.assertEqual(ArpEntry.objects.get(ip_address="10.1.20.57").dns_name, "pc-57.example.com")
        self.assertIn("3 IPs looked up, 2 have a DNS name", job_result.result)


class DnsPlaceholderTest(TestCase):
    """Cloud placeholder names (ip-10-225-111-250.ec2.internal) are never stored, and the page says why."""

    user_permissions = ["nautobot_network_state.view_arpentry"]

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        _populate(make_device())
        self.entry = ArpEntry.objects.get(ip_address="10.1.20.55")
        self.url = reverse("plugins:nautobot_network_state:one_ip_resolve_dns", kwargs={"pk": self.entry.pk})

    def test_placeholder_detection(self):
        from nautobot_network_state.dnslookup import is_placeholder  # pylint: disable=import-outside-toplevel

        for name in ("ip-10-225-111-250.ec2.internal", "ip-10-1-2-3.eu-west-1.compute.internal",
                     "ec2-3-4-5-6.compute-1.amazonaws.com", "vm1.internal.cloudapp.net", "x.c.my-proj.internal"):
            self.assertTrue(is_placeholder(name), name)
        for name in ("nsg-static-85.75.75.182-airtel.com", "zin110-core.mot-solutions.com", ""):
            self.assertFalse(is_placeholder(name), name)

    def test_lookup_drops_placeholder(self):
        from nautobot_network_state.dnslookup import lookup_ptr  # pylint: disable=import-outside-toplevel

        resolver = mock.Mock()
        resolver.resolve.return_value = [mock.Mock(target="ip-10-1-20-55.ec2.internal.")]
        self.assertEqual(lookup_ptr("10.1.20.55", resolver=resolver), ("", "placeholder"))

    def test_dns_servers_used_and_string_accepted(self):
        from nautobot_network_state.dnslookup import _resolver, dns_servers  # pylint: disable=import-outside-toplevel

        self.assertEqual(dns_servers({"dns_servers": "10.9.9.9, 10.9.9.10"}), ["10.9.9.9", "10.9.9.10"])
        self.assertEqual(dns_servers({"dns_servers": ["10.9.9.9"]}), ["10.9.9.9"])
        self.assertEqual(dns_servers({}), ["10.9.9.9"])  # Configuration page default
        self.assertEqual(_resolver(["10.9.9.9"]).nameservers, ["10.9.9.9"])

    def test_resolve_one_placeholder_not_stored_and_explained(self):
        with mock.patch("nautobot_network_state.dnslookup.lookup_ptr", return_value=("", "placeholder")), \
                override_config(nautobot_network_state__dns_servers=""):
            response = self.client.post(self.url)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.dns_name, "")
        from django.contrib.messages import get_messages  # pylint: disable=import-outside-toplevel

        text = " ".join(str(m) for m in get_messages(response.wsgi_request))
        self.assertIn("cloud placeholder name", text)
        self.assertIn("no DNS servers are set", text)
        self.assertIn("Admin > Configuration", text)

    def test_list_banner_when_dns_servers_missing(self):
        url = reverse("plugins:nautobot_network_state:arpentry_list")
        with override_config(nautobot_network_state__dns_servers=""):
            self.assertContains(self.client.get(url), "no DNS servers are set")
        response = self.client.get(url)
        self.assertNotContains(response, "no DNS servers are set")
        self.assertContains(response, "Resolve DNS asks 10.9.9.9.")

    def test_dns_servers_default_config_and_override(self):
        from nautobot_network_state.dnslookup import dns_servers  # pylint: disable=import-outside-toplevel

        self.assertEqual(dns_servers(), ["10.9.9.9"])
        with override_config(nautobot_network_state__dns_servers="10.1.1.1, 10.1.1.2"):
            self.assertEqual(dns_servers(), ["10.1.1.1", "10.1.1.2"])
            cfg = {"nautobot_network_state": {"dns_servers": ["10.2.2.2"]}}
            with override_settings(PLUGINS_CONFIG=cfg):
                self.assertEqual(dns_servers(), ["10.2.2.2"])
            self.assertEqual(dns_servers({"dns_servers": []}), ["10.1.1.1", "10.1.1.2"])

    def test_clear_placeholders(self):
        from nautobot_network_state.dnslookup import clear_placeholders  # pylint: disable=import-outside-toplevel

        ArpEntry.objects.filter(pk=self.entry.pk).update(dns_name="ip-10-1-20-55.ec2.internal")
        self.assertEqual(clear_placeholders(), 1)
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.dns_name, "")


class ResolveJobServersTest(TransactionTestCase):
    databases = ("default", "job_logs")

    def test_job_form_servers_win(self):
        _populate(make_device())
        seen = {}

        def fake(ips, servers, *args, **kwargs):
            seen["servers"] = servers
            return {ip: "" for ip in ips}

        with mock.patch("nautobot_network_state.dnslookup.resolve_many", side_effect=fake):
            create_job_result_and_run_job("nautobot_network_state.jobs", "ResolveDNSNames", dns_servers="10.3.3.3")
        self.assertEqual(seen["servers"], ["10.3.3.3"])
        with mock.patch("nautobot_network_state.dnslookup.resolve_many", side_effect=fake):
            create_job_result_and_run_job("nautobot_network_state.jobs", "ResolveDNSNames", only_missing=False,
                                          older_than_days=0)
        self.assertEqual(seen["servers"], ["10.9.9.9"])
