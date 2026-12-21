"""Database writes for collected state. Called from the job's main thread after each Nornir batch finishes."""

import hashlib
import ipaddress
import json

from django.db import transaction
from nautobot.dcim.models import Interface
from nautobot.ipam.models import IPAddress

from ..config_index import extract_config_ips
from ..models import ArpEntry, ConfigIPIndex, HostLocation, StateSnapshot
from ..utils import ip_to_hex, mac_vendor
from .profiles import SORT_KEYS, TEXT_TYPES, connected_networks


def content_hash(data):
    """Stable SHA-256 of parsed rows or config text."""
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def save_snapshot(device, data_type, data, now):
    """Write a new snapshot if the content changed, otherwise extend the last one. Returns True if new."""
    if data_type not in TEXT_TYPES and data_type in SORT_KEYS:
        data = sorted(data, key=SORT_KEYS[data_type])
    digest = content_hash(data)
    latest = (
        StateSnapshot.objects.filter(device=device, data_type=data_type)
        .order_by("-captured_at")
        .only("id", "data_hash")
        .first()
    )
    if latest and latest.data_hash == digest:
        StateSnapshot.objects.filter(pk=latest.pk).update(last_confirmed=now)
        return False
    StateSnapshot.objects.create(
        device=device,
        data_type=data_type,
        data=data,
        data_hash=digest,
        row_count=len(data) if isinstance(data, list) else len(data.splitlines()),
        captured_at=now,
        last_confirmed=now,
    )
    return True


def update_host_locations(device, mac_rows, port_kinds, interface_rows, now):
    """Upsert HostLocation rows for MACs learned on access (or possible) ports. Returns (created, updated).

    port_kinds is {port: "access" | "possible"} from classify_ports; a plain set of ports means all access.
    """
    if not isinstance(port_kinds, dict):
        port_kinds = {port: "access" for port in port_kinds}
    descriptions = {row["port"]: row["description"] for row in interface_rows}
    interface_ids = dict(Interface.objects.filter(device=device).values_list("name", "id"))
    wanted = {}
    for row in mac_rows:
        if row["port"] not in port_kinds:
            continue
        wanted[(row["mac"], row["vlan"], row["port"])] = row

    existing = {
        (obj.mac, obj.vlan, obj.interface_name): obj
        for obj in HostLocation.objects.filter(device=device, mac__in={key[0] for key in wanted})
    }
    to_create, to_update = [], []
    for key, row in wanted.items():
        obj = existing.get(key)
        description = descriptions.get(row["port"], "")[:255]
        if obj:
            obj.last_seen = now
            obj.port_description = description
            obj.interface_id = interface_ids.get(row["port"])
            obj.kind = port_kinds[row["port"]]
            to_update.append(obj)
        else:
            to_create.append(
                HostLocation(
                    mac=row["mac"],
                    vlan=row["vlan"],
                    device=device,
                    interface_name=row["port"][:100],
                    interface_id=interface_ids.get(row["port"]),
                    port_description=description,
                    kind=port_kinds[row["port"]],
                    first_seen=now,
                    last_seen=now,
                )
            )
    with transaction.atomic():
        HostLocation.objects.bulk_create(to_create, batch_size=1000)
        HostLocation.objects.bulk_update(
            to_update, ["last_seen", "port_description", "interface", "kind"], batch_size=1000
        )
    return len(to_create), len(to_update)


def lan_segment_finder(device, route_rows=None):
    """Return a function ip -> subnet string, from the device's connected routes, else its indexed config."""
    networks = connected_networks(route_rows)
    if not networks:
        latest = (
            StateSnapshot.objects.filter(device=device, data_type="routes").order_by("-captured_at").first()
        )
        networks = connected_networks(latest.data if latest else [])
    if not networks:
        for ip, plen in ConfigIPIndex.objects.filter(
            device=device, category="interface", prefix_length__isnull=False
        ).values_list("ip_address", "prefix_length"):
            try:
                networks.append((ipaddress.ip_network(f"{ip}/{plen}", strict=False), ""))
            except ValueError:
                continue
    # Most specific first.
    networks.sort(key=lambda item: item[0].prefixlen, reverse=True)

    def find(ip):
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return ""
        for network, _ in networks:
            if address.version == network.version and address in network and network.prefixlen > 0:
                return str(network)
        return ""

    return find


def update_arp_entries(device, arp_rows, now, route_rows=None):
    """Upsert ArpEntry rows. The device's own interface addresses are skipped. Returns (created, updated).

    Each row also gets its LAN segment (subnet of the gateway interface), the MAC vendor, and whether the IP is
    already recorded in Nautobot IPAM.
    """
    wanted = {}
    for row in arp_rows:
        if row.get("own"):
            continue
        wanted[(row["ip"], row["mac"], row["vrf"])] = row
    ips = {key[0] for key in wanted}
    known = {str(host) for host in IPAddress.objects.filter(host__in=ips).values_list("host", flat=True)}
    segment_of = lan_segment_finder(device, route_rows)
    existing = {
        (obj.ip_address, obj.mac, obj.vrf): obj
        for obj in ArpEntry.objects.filter(device=device, ip_address__in=ips)
    }
    to_create, to_update = [], []
    for key, row in wanted.items():
        obj = existing.get(key)
        fields = {
            "interface_name": row["interface"][:100],
            "lan_segment": segment_of(row["ip"]),
            "vendor": mac_vendor(row["mac"])[:100],
            "in_nautobot": row["ip"] in known,
        }
        if obj:
            obj.last_seen = now
            for name, value in fields.items():
                setattr(obj, name, value)
            to_update.append(obj)
        else:
            to_create.append(
                ArpEntry(
                    ip_address=row["ip"],
                    mac=row["mac"],
                    device=device,
                    vrf=row["vrf"][:100],
                    first_seen=now,
                    last_seen=now,
                    **fields,
                )
            )
    with transaction.atomic():
        ArpEntry.objects.bulk_create(to_create, batch_size=1000)
        ArpEntry.objects.bulk_update(
            to_update, ["last_seen", "interface_name", "lan_segment", "vendor", "in_nautobot"], batch_size=1000
        )
    return len(to_create), len(to_update)


def index_device_config(device, config_text, source, config_date):
    """Replace the device's ConfigIPIndex rows with the addresses found in config_text. Returns the row count."""
    rows = [
        ConfigIPIndex(
            device=device,
            ip_address=hit["ip"],
            ip_version=hit["version"],
            ip_hex=ip_to_hex(hit["ip"]),
            prefix_length=hit["prefix_length"],
            net_start_hex=hit["net_start_hex"],
            net_end_hex=hit["net_end_hex"],
            line=hit["line"],
            parent=hit["parent"],
            category=hit["category"],
            line_number=hit["line_number"],
            config_source=source,
            config_date=config_date,
        )
        for hit in extract_config_ips(config_text)
    ]
    with transaction.atomic():
        ConfigIPIndex.objects.filter(device=device).delete()
        ConfigIPIndex.objects.bulk_create(rows, batch_size=2000)
    return len(rows)
