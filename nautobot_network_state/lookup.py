"""Search logic for the One IP Table (host lookup) and Config IP Search pages, shared with the REST API."""

import ipaddress

from django.db.models import Q

from .models import ArpEntry, ConfigIPIndex, HostLocation
from .utils import ip_to_hex, mac_fragment, network_hex_range, normalize_mac, parse_ip_query

MAX_RESULTS = 500


def host_lookup(query):
    """Find where an IP or MAC was seen.

    Returns a dict with: kind ("ip", "mac", "partial_mac" or None), query, error, current (newest HostLocation
    or None), locations (HostLocation list, newest first), arp (ArpEntry list, newest first).
    """
    query = (query or "").strip()
    result = {"kind": None, "query": query, "error": "", "current": None, "locations": [], "arp": []}
    if not query:
        return result

    parsed = parse_ip_query(query)
    if isinstance(parsed, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        result["kind"] = "ip"
        arp = ArpEntry.objects.filter(ip_address=str(parsed))
        macs = set(arp.values_list("mac", flat=True))
        locations = HostLocation.objects.filter(mac__in=macs)
    elif parsed is not None:
        result["error"] = "Host lookup takes a single IP address or a MAC. Use Config IP Search for prefixes."
        return result
    elif normalize_mac(query):
        result["kind"] = "mac"
        mac = normalize_mac(query)
        arp = ArpEntry.objects.filter(mac=mac)
        locations = HostLocation.objects.filter(mac=mac)
    else:
        fragment = mac_fragment(query)
        if len(fragment) < 4 or len(fragment) != len(query.replace(":", "").replace("-", "").replace(".", "")):
            # Not a MAC: try it as a DNS name (filled in by Resolve DNS on the One-IP Table).
            arp = ArpEntry.objects.filter(dns_name__icontains=query)
            if not arp.exists():
                result["error"] = ("Enter an IP address, a MAC (full or at least 4 hex digits), or a DNS name "
                                   "that has been resolved in the One-IP Table.")
                return result
            result["kind"] = "dns"
            macs = set(arp.values_list("mac", flat=True)[:MAX_RESULTS])
            locations = HostLocation.objects.filter(mac__in=macs)
            fragment = None
    if result["kind"] is None:
        result["kind"] = "partial_mac"
        arp = ArpEntry.objects.filter(mac__contains=fragment)
        locations = HostLocation.objects.filter(mac__contains=fragment)

    result["arp"] = list(arp.select_related("device").order_by("-last_seen")[:MAX_RESULTS])
    result["locations"] = list(
        locations.select_related("device", "device__location", "interface").order_by("-last_seen")[:MAX_RESULTS]
    )
    # Prefer a real access port; a "possible" port (unmanaged switch or hub behind it) only when nothing better.
    result["current"] = next(
        (loc for loc in result["locations"] if loc.kind == "access"),
        result["locations"][0] if result["locations"] else None,
    )
    # Attach the IPs known for each MAC so the location table can show them.
    ips_by_mac = {}
    for entry in ArpEntry.objects.filter(mac__in={loc.mac for loc in result["locations"]}).order_by("-last_seen"):
        ips_by_mac.setdefault(entry.mac, [])
        if entry.ip_address not in ips_by_mac[entry.mac]:
            ips_by_mac[entry.mac].append(entry.ip_address)
    for location in result["locations"]:
        location.known_ips = ips_by_mac.get(location.mac, [])
    return result


def config_ip_search(query, include_containing=True):
    """Find config lines that mention an IP or any IP inside a prefix.

    include_containing: for a single IP, also return interface lines whose subnet covers it, such as
    "ip address 10.1.20.1 255.255.255.0" under interface Vlan20 for a search of 10.1.20.55.
    Returns (queryset, error).
    """
    parsed = parse_ip_query(query)
    if parsed is None:
        return ConfigIPIndex.objects.none(), "Enter an IP address (10.1.20.5) or prefix (10.1.20.0/24)."
    queryset = ConfigIPIndex.objects.filter(ip_version=parsed.version)
    if isinstance(parsed, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
        start, end = network_hex_range(parsed)
        queryset = queryset.filter(ip_hex__gte=start, ip_hex__lte=end)
    else:
        target = ip_to_hex(parsed)
        condition = Q(ip_hex=target)
        if include_containing:
            # Only interface subnets: ACL and route entries covering the IP would flood the results.
            condition |= Q(
                category="interface", prefix_length__gt=0, net_start_hex__lte=target, net_end_hex__gte=target
            )
        queryset = queryset.filter(condition)
    return queryset.select_related("device", "device__location").order_by("device__name", "line_number"), ""
