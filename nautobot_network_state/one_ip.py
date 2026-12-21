"""The One-IP Table: one row per IP, MAC and gateway (ARP entry), joined by MAC to the switch port the host is on.

Mirrors NetBrain's One-IP Table columns: IP Address, LAN Segment, MAC Address, Vendor, Switch Port, Possible Switch
Port, VLAN ID, DNS Name, Gateway, Description, Data Source and Data Retrieved.
"""

import ipaddress
import re

from django.db import connection
from django.db.models import OuterRef, Q, Subquery

from .models import HostLocation
from .utils import mac_fragment, normalize_mac, parse_ip_query

_PARTIAL_IP = re.compile(r"^\d{1,3}(\.\d{1,3}){0,2}\.?$")
_HEXISH = re.compile(r"^[0-9a-fA-F.:\-]+$")


def annotate_one_ip(queryset):
    """Add the switch-port columns: the newest access-port location of the MAC, and the newest possible port."""
    access = HostLocation.objects.filter(mac=OuterRef("mac"), kind="access").order_by("-last_seen")
    possible = HostLocation.objects.filter(mac=OuterRef("mac"), kind="possible").order_by("-last_seen")
    return queryset.select_related("device", "device__location").annotate(
        switch_name=Subquery(access.values("device__name")[:1]),
        switch_port=Subquery(access.values("interface_name")[:1]),
        port_vlan=Subquery(access.values("vlan")[:1]),
        port_description=Subquery(access.values("port_description")[:1]),
        possible_switch=Subquery(possible.values("device__name")[:1]),
        possible_port=Subquery(possible.values("interface_name")[:1]),
    )


def search_one_ip(queryset, value):
    """Filter by IP, partial IP, subnet (LAN segment), MAC in any format or partial, or DNS name."""
    value = (value or "").strip()
    if not value:
        return queryset
    parsed = parse_ip_query(value)
    if isinstance(parsed, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return queryset.filter(ip_address=str(parsed))
    if parsed is not None:  # subnet
        if connection.vendor == "postgresql":
            table = queryset.model._meta.db_table
            return queryset.extra(where=[f'"{table}"."ip_address" <<= %s::inet'], params=[str(parsed)])
        return queryset.filter(lan_segment=str(parsed))
    if _PARTIAL_IP.match(value):
        if connection.vendor == "postgresql":  # inet column: compare its text form
            table = queryset.model._meta.db_table
            return queryset.extra(where=[f'host("{table}"."ip_address") LIKE %s'], params=[value + "%"])
        return queryset.filter(ip_address__startswith=value)
    condition = Q(dns_name__icontains=value) | Q(device__name__icontains=value)
    mac = normalize_mac(value)
    if mac:
        return queryset.filter(mac=mac)
    if _HEXISH.match(value) and len(mac_fragment(value)) >= 4:
        condition |= Q(mac__contains=mac_fragment(value))
    return queryset.filter(condition)


def vlan_for(row):
    """VLAN of the host: from its switch port, else from a VLAN gateway interface such as Vlan20."""
    if getattr(row, "port_vlan", None) is not None:
        return row.port_vlan
    match = re.match(r"^vlan\.?(\d+)$", row.interface_name or "", re.I)
    return int(match.group(1)) if match else None


EXPORT_COLUMNS = (
    ("IP Address", lambda r: r.ip_address),
    ("LAN Segment", lambda r: r.lan_segment),
    ("MAC Address", lambda r: r.mac_display),
    ("Vendor", lambda r: r.vendor),
    ("Switch Port", lambda r: f"{r.switch_name}.{r.switch_port}" if r.switch_port else ""),
    ("Possible Switch Port", lambda r: f"{r.possible_switch}.{r.possible_port}" if r.possible_port else ""),
    ("VLAN ID", lambda r: vlan_for(r) if vlan_for(r) is not None else ""),
    ("DNS Name", lambda r: r.dns_name),
    ("Gateway", lambda r: r.gateway),
    ("Description", lambda r: r.port_description or ""),
    ("Data Source", lambda r: "ARP Table"),
    ("VRF", lambda r: r.vrf),
    ("Location", lambda r: r.device.location.name if r.device.location else ""),
    ("In Nautobot IPAM", lambda r: "yes" if r.in_nautobot else "no"),
    ("First Seen", lambda r: r.first_seen.isoformat()),
    ("Data Retrieved", lambda r: r.last_seen.isoformat()),
)
