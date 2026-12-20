"""Find every IP address in a Cisco-style running config, with its line, parent block and a category.

Pure Python with no Django imports, so it can be tested on its own. Used by the indexing step of the
collector to fill ConfigIPIndex (F4: IP search across configs).
"""

import ipaddress
import re

from .utils import network_hex_range

IPV4_RE = re.compile(r"(?<![\w.:/])(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?(?![\w.])")
IPV6_RE = re.compile(r"(?<![\w:.])([0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7})(?:/(\d{1,3}))?(?![\w:])")

# Order matters: first match wins. Each entry is (category, prefixes matched against the line, then the parent).
CATEGORY_RULES = (
    ("acl", ("access-list", "ip access-list", "ipv6 access-list", "object-group", "permit", "deny", "remark")),
    ("route", ("ip route", "ipv6 route")),
    ("nat", ("ip nat",)),
    ("snmp", ("snmp-server", "snmp ")),
    ("aaa", ("tacacs", "radius", "aaa ", "tacacs-server", "radius-server", "ip tacacs", "ip radius")),
    ("routing", ("router ", "address-family", "neighbor ", "network ")),
    ("services", ("ntp ", "logging ", "ip name-server", "ip domain", "ip dhcp", "ip helper", "ip ftp", "ip tftp", "ip http")),
)

CATEGORY_LABELS = {
    "interface": "Interface",
    "acl": "ACL",
    "route": "Static route",
    "nat": "NAT",
    "snmp": "SNMP",
    "aaa": "TACACS / RADIUS / AAA",
    "routing": "Routing protocol",
    "services": "NTP / logging / DNS / DHCP",
    "other": "Other",
}

# Lines that change every capture or carry no useful addresses.
_SKIP_PREFIXES = ("!", "Building configuration", "Current configuration", "ntp clock-period")


def _is_mask(ip):
    """True for a contiguous netmask (255.255.255.0) or wildcard mask (0.0.0.255)."""
    value = int(ip)
    inverted = value ^ 0xFFFFFFFF
    is_netmask = (inverted & (inverted + 1)) == 0
    is_wildcard = (value & (value + 1)) == 0
    return is_netmask or is_wildcard


def _prefixlen_from_mask(ip):
    """Prefix length for a netmask or wildcard mask."""
    value = int(ip)
    if value == 0:  # "0.0.0.0" after an address is an ACL wildcard for a single host
        return 32
    inverted = value ^ 0xFFFFFFFF
    if (inverted & (inverted + 1)) == 0:  # netmask, e.g. 255.255.255.0
        return bin(value).count("1")
    return 32 - bin(value).count("1")  # wildcard, e.g. 0.0.0.255


def categorize(line, parent):
    """Pick the category for a hit from its line and parent block."""
    if parent.lower().startswith("interface "):
        return "interface"
    for text in (line.lower(), parent.lower()):
        for category, prefixes in CATEGORY_RULES:
            if text.startswith(prefixes):
                return category
    return "other"


def _hits_in_line(line):
    """Yield (ip, prefix_length or None) for each address on one config line, skipping masks."""
    found = []
    for match in IPV4_RE.finditer(line):
        try:
            ip = ipaddress.IPv4Address(match.group(1))
        except ValueError:
            continue
        found.append((match.start(), ip, int(match.group(2)) if match.group(2) else None))
    for match in IPV6_RE.finditer(line):
        text = match.group(1)
        if text.count(":") < 2:
            continue
        try:
            ip = ipaddress.IPv6Address(text)
        except ValueError:
            continue
        plen = int(match.group(2)) if match.group(2) else None
        found.append((match.start(), ip, plen if plen is not None and plen <= 128 else None))
    found.sort(key=lambda item: item[0])

    results = []
    for _, ip, plen in found:
        if ip.version == 4 and results and results[-1][0].version == 4 and _is_mask(ip) and results[-1][1] is None:
            # "10.1.1.1 255.255.255.0" or ACL "10.1.0.0 0.0.255.255": attach mask to previous address.
            results[-1] = (results[-1][0], _prefixlen_from_mask(ip))
            continue
        if ip.version == 4 and (int(ip) == 0 or int(ip) == 0xFFFFFFFF):
            continue
        if ip.version == 6 and int(ip) == 0:
            continue
        results.append((ip, plen))
    return results


def extract_config_ips(config_text):
    """Return a list of dicts, one per address found in the config.

    Each dict has: ip, version, prefix_length, net_start_hex, net_end_hex, line, parent, category, line_number.
    The parent is the closest less-indented line above (e.g. "interface Vlan20"); top-level lines have parent "".
    """
    hits = []
    if not config_text:
        return hits
    stack = []  # list of (indent, text)
    for number, raw in enumerate(config_text.splitlines(), start=1):
        if not raw.strip():
            continue
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[0][1] if stack else ""
        stack.append((indent, stripped))
        if stripped.startswith(_SKIP_PREFIXES):
            continue
        for ip, plen in _hits_in_line(stripped):
            start_hex = end_hex = ""
            if plen is not None:
                try:
                    network = ipaddress.ip_network(f"{ip}/{plen}", strict=False)
                    start_hex, end_hex = network_hex_range(network)
                except ValueError:
                    plen = None
            hits.append(
                {
                    "ip": str(ip),
                    "version": ip.version,
                    "prefix_length": plen,
                    "net_start_hex": start_hex,
                    "net_end_hex": end_hex,
                    "line": stripped[:500],
                    "parent": parent[:255],
                    "category": categorize(stripped, parent),
                    "line_number": number,
                }
            )
    return hits
