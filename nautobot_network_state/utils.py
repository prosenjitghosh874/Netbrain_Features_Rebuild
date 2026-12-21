"""Small pure helpers for MAC, IP and interface handling. No Django imports, so they are cheap to unit test."""

import functools
import ipaddress
import re

from netutils.interface import canonical_interface_name

_HEX = re.compile(r"[^0-9a-f]")


def normalize_mac(value):
    """Return a MAC as 12 lowercase hex digits, or None if it is not a full MAC.

    Accepts any common format: aabb.ccdd.eeff, aa:bb:cc:dd:ee:ff, aa-bb-cc-dd-ee-ff, AABBCCDDEEFF.
    """
    if not value:
        return None
    digits = _HEX.sub("", str(value).lower())
    if len(digits) != 12:
        return None
    return digits


def mac_fragment(value):
    """Return the hex digits of a partial MAC search, e.g. 'cc:dd' -> 'ccdd'. Empty string if none."""
    return _HEX.sub("", str(value or "").lower())


def format_mac(mac, style="cisco"):
    """Format 12 hex digits for display."""
    if not mac or len(mac) != 12:
        return mac or ""
    if style == "colon":
        return ":".join(mac[i : i + 2] for i in range(0, 12, 2))
    if style == "dash":
        return "-".join(mac[i : i + 2] for i in range(0, 12, 2)).upper()
    return ".".join(mac[i : i + 4] for i in range(0, 12, 4))


def normalize_interface(name):
    """Expand a short interface name (Gi1/0/5) to the long form Nautobot uses (GigabitEthernet1/0/5)."""
    if not name:
        return ""
    name = str(name).strip()
    try:
        long_name = canonical_interface_name(name)
    except Exception:  # pylint: disable=broad-except
        return name
    # netutils expands "Vl20" to "VLAN20"; IOS and Nautobot use "Vlan20".
    if long_name.upper().startswith("VLAN") and long_name[4:].isdigit():
        long_name = "Vlan" + long_name[4:]
    return long_name


def looks_like_port(name):
    """True if the MAC table port column names a real interface (not CPU, Router, Drop, Sup-eth...)."""
    if not name:
        return False
    lowered = name.lower()
    if lowered in {"cpu", "router", "switch", "drop", "self", "local"} or lowered.startswith(("sup-", "vpc")):
        return False
    return any(ch.isdigit() for ch in name)


def ip_to_hex(ip):
    """Fixed-width hex of an address: 8 chars for IPv4, 32 for IPv6, so string order equals numeric order."""
    ip = ipaddress.ip_address(ip)
    width = 8 if ip.version == 4 else 32
    return format(int(ip), f"0{width}x")


def network_hex_range(network):
    """(start_hex, end_hex) of an ipaddress network."""
    width = 8 if network.version == 4 else 32
    return (
        format(int(network.network_address), f"0{width}x"),
        format(int(network.broadcast_address), f"0{width}x"),
    )


def parse_ip_query(value):
    """Parse a search box value into an ip_address or ip_network.

    "10.1.20.5" -> IPv4Address, "10.1.20.0/24" or "10.1.20.0 255.255.255.0" -> IPv4Network.
    Returns None if the text is not an address or prefix.
    """
    value = (value or "").strip()
    if not value:
        return None
    parts = value.split()
    if len(parts) == 2:
        value = f"{parts[0]}/{parts[1]}"
    try:
        if "/" in value:
            return ipaddress.ip_network(value, strict=False)
        return ipaddress.ip_address(value)
    except ValueError:
        return None


@functools.lru_cache(maxsize=65536)
def _oui_vendor(oui):
    from netaddr import EUI  # pylint: disable=import-outside-toplevel
    from netaddr.core import NotRegisteredError  # pylint: disable=import-outside-toplevel

    try:
        return EUI(oui + "000000").oui.registration().org
    except (NotRegisteredError, ValueError, IndexError, KeyError):
        return ""


def mac_vendor(mac):
    """Vendor name for a MAC from the IEEE OUI registry bundled with netaddr ("" if unknown or locally assigned)."""
    mac = normalize_mac(mac)
    if not mac:
        return ""
    if int(mac[1], 16) & 0x2:  # locally administered (randomized phone/laptop MACs, VRRP, etc.)
        return ""
    return _oui_vendor(mac[:6])
