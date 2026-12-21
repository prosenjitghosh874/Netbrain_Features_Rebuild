"""Which show commands to run per platform, and how to turn TextFSM output into stored rows.

Everything here is pure Python (no Django), so parsing can be unit tested with captured device output.
"""

import ipaddress
import re

from ntc_templates.parse import parse_output

from ..utils import looks_like_port, normalize_interface, normalize_mac

# Data types the collector knows. Keys are stored in StateSnapshot.data_type.
DATA_TYPES = {
    "arp": "ARP table",
    "mac": "MAC address table",
    "interfaces": "Interface status",
    "cdp": "CDP neighbors",
    "lldp": "LLDP neighbors",
    "routes": "Routing table",
    "running_config": "Running config",
    "startup_config": "Startup config",
}

# Collected by default. Running config comes from Golden Config when it is installed, so it is opt-in here.
DEFAULT_DATA_TYPES = ["arp", "mac", "interfaces", "cdp", "lldp", "routes"]

# network_driver (Nautobot Platform) -> profile
PROFILES = {
    "cisco_ios": {
        "ntc_platform": "cisco_ios",
        "commands": {
            "arp": "show ip arp",
            "mac": "show mac address-table",
            "interfaces": "show interfaces status",
            "cdp": "show cdp neighbors detail",
            "lldp": "show lldp neighbors detail",
            "routes": "show ip route",
            "running_config": "show running-config",
            "startup_config": "show startup-config",
        },
        "vrf_list": "show vrf",
        "vrf_arp": "show ip arp vrf {vrf}",
    },
    "cisco_nxos": {
        "ntc_platform": "cisco_nxos",
        "commands": {
            "arp": "show ip arp detail vrf all",
            "mac": "show mac address-table",
            "interfaces": "show interface status",
            "cdp": "show cdp neighbors detail",
            "lldp": "show lldp neighbors detail",
            "routes": "show ip route",
            "running_config": "show running-config",
            "startup_config": "show startup-config",
        },
        "vrf_list": None,  # "vrf all" already covers every VRF
        "vrf_arp": None,
    },
}
# IOS-XE uses the IOS commands and templates.
PROFILES["cisco_xe"] = PROFILES["cisco_ios"]

# Palo Alto PAN-OS firewalls: ARP (IP to MAC behind the firewall) and routes only. Firewall ports are not
# access ports, so their MAC tables are not used for host locations. Interface names are kept as PAN-OS
# writes them (ethernet1/2.20), which is also how Nautobot names them.
PROFILES["paloalto_panos"] = {
    "ntc_platform": "paloalto_panos",
    "commands": {
        "arp": "show arp all",
        # Only answers when LLDP is enabled on the firewall's interfaces (Network > Network Profiles > LLDP).
        "lldp": "show lldp neighbors all",
        # Legacy routing engine. Firewalls on the Advanced Routing Engine reply with an error and are skipped.
        "routes": "show routing route",
    },
    "vrf_list": None,
    "vrf_arp": None,
    "raw_interface_names": True,
    "host_locations": False,
}

TEXT_TYPES = {"running_config", "startup_config"}


def get_profile(network_driver):
    """Profile for a Nautobot network_driver, or None if the platform is not supported yet."""
    return PROFILES.get(network_driver or "")


def parse(ntc_platform, command, output):
    """Run TextFSM on one command's output. Returns [] when the output is empty or has no template match."""
    if not output or not output.strip():
        return []
    return parse_output(platform=ntc_platform, command=command, data=output)


def _vlan(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def normalize_arp(rows, vrf="", raw_names=False):
    """[{ip, mac, interface, vrf, own}] from 'show ip arp' / 'show arp all' rows. Incomplete entries are dropped."""
    fix = (lambda name: (name or "").strip()) if raw_names else normalize_interface
    out = []
    for row in rows:
        mac = normalize_mac(row.get("mac_address"))
        ip = row.get("ip_address")
        if not mac or not ip:
            continue
        age = str(row.get("age", "")).strip()
        out.append(
            {
                "ip": ip,
                "mac": mac,
                "interface": fix(row.get("interface") or row.get("physical_interface")),
                "vrf": row.get("vrf") or vrf or "",
                # IOS shows "-" as the age of the device's own interface addresses.
                "own": age == "-",
            }
        )
    return out


def normalize_mac_table(rows):
    """[{mac, vlan, port, type}] from 'show mac address-table' rows (IOS and NX-OS)."""
    out = []
    for row in rows:
        mac = normalize_mac(row.get("destination_address") or row.get("mac_address"))
        ports = row.get("destination_port") or row.get("ports") or []
        if isinstance(ports, str):
            ports = [ports]
        if not mac:
            continue
        for port in ports:
            out.append(
                {
                    "mac": mac,
                    "vlan": _vlan(row.get("vlan_id")),
                    "port": normalize_interface(port) if looks_like_port(port) else port,
                    "type": str(row.get("type", "")).lower(),
                }
            )
    return out


def normalize_interfaces(rows):
    """[{port, description, status, vlan, duplex, speed, type}] from 'show interfaces status'."""
    return [
        {
            "port": normalize_interface(row.get("port")),
            "description": (row.get("name") or "").strip(),
            "status": row.get("status", ""),
            "vlan": str(row.get("vlan_id", "")).strip(),
            "duplex": row.get("duplex", ""),
            "speed": row.get("speed", ""),
            "type": (row.get("type") or "").strip(),
        }
        for row in rows
        if row.get("port")
    ]


def normalize_cdp(rows):
    """[{local_port, neighbor, neighbor_port, platform, mgmt_ip, capabilities}] from 'show cdp neighbors detail'."""
    return [
        {
            "local_port": normalize_interface(row.get("local_interface")),
            "neighbor": row.get("neighbor_name", ""),
            "neighbor_port": normalize_interface(row.get("neighbor_interface")),
            "platform": (row.get("platform") or "").strip(),
            "mgmt_ip": row.get("mgmt_address", ""),
            "capabilities": (row.get("capabilities") or "").strip(),
        }
        for row in rows
    ]


# LLDP capability codes (IEEE 802.1AB) as the words CDP uses, so one classifier serves both.
_LLDP_CAPS = {"B": "Switch", "R": "Router", "W": "Trans-Bridge", "T": "Phone", "S": "Host", "P": "Repeater",
              "C": "Docsis", "O": "Other"}
_LLDP_CAP_WORDS = {"bridge": "Switch", "router": "Router", "wlan-access-point": "Trans-Bridge",
                   "telephone": "Phone", "station-only": "Host", "repeater": "Repeater"}
_MAC_LIKE = re.compile(r"^[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}$|^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$|^[0-9a-f]{12}$", re.I)


def lldp_capabilities(value):
    """'B,R' (IOS) or 'bridge router' (PAN-OS) -> 'Switch Router'."""
    words = []
    for token in re.split(r"[\s,]+", (value or "").strip()):
        if not token:
            continue
        word = _LLDP_CAPS.get(token.upper()) if len(token) == 1 else _LLDP_CAP_WORDS.get(token.lower(), token)
        if word and word not in words:
            words.append(word)
    return " ".join(words)


def looks_like_interface(value):
    """True for 'Gi1/0/52', 'ethernet1/3', 'Port-channel1'; False for MAC addresses, empty text and sentences."""
    value = (value or "").strip()
    if not value or " " in value or _MAC_LIKE.match(value):
        return False
    return any(ch.isdigit() for ch in value) and any(ch.isalpha() for ch in value)


def normalize_lldp(rows, raw_names=False):
    """[{local_port, neighbor, neighbor_port, platform, mgmt_ip, capabilities, chassis_id}] from
    'show lldp neighbors detail' (IOS, NX-OS) or 'show lldp neighbors all' (PAN-OS). Same keys as CDP rows.

    The remote port is the LLDP port ID when it names an interface, else the port description when that does
    (some devices send their MAC as the port ID). Rows without a local interface (very old IOS) are dropped.
    """
    fix = (lambda name: (name or "").strip()) if raw_names else normalize_interface
    out = []
    for row in rows:
        local = (row.get("local_interface") or "").strip()
        if not local:
            continue
        port_id = (row.get("neighbor_port_id") or "").strip()
        port_desc = (row.get("neighbor_interface") or row.get("neighbor_interface_description") or "").strip()
        if looks_like_interface(port_id):
            remote_port = port_id
        elif looks_like_interface(port_desc):
            remote_port = port_desc
        else:
            remote_port = port_id or port_desc
        description = (row.get("neighbor_description") or "").strip().splitlines()
        out.append(
            {
                "local_port": fix(local),
                "neighbor": (row.get("neighbor_name") or "").strip(),
                "neighbor_port": normalize_interface(remote_port) if looks_like_interface(remote_port)
                else remote_port,
                "platform": (row.get("platform") or (description[0] if description else "")).strip()[:200],
                "mgmt_ip": (row.get("mgmt_address") or "").strip(),
                "capabilities": lldp_capabilities(row.get("capabilities")),
                "chassis_id": (row.get("chassis_id") or "").strip(),
            }
        )
    return out


def normalize_routes(rows, raw_names=False):
    """[{vrf, prefix, protocol, nexthop_ip, nexthop_if}] from 'show ip route'. Uptime is dropped so unchanged
    tables hash the same between runs."""
    fix = (lambda name: (name or "").strip()) if raw_names else normalize_interface
    out = []
    for row in rows:
        network = row.get("network")
        if not network:
            continue
        out.append(
            {
                "vrf": row.get("vrf", "") or "",
                "prefix": f"{network}/{row.get('prefix_length') or row.get('mask') or ''}".rstrip("/"),
                # PAN-OS has no protocol column; its flags (e.g. "A S") carry the same information.
                "protocol": row.get("protocol") or (row.get("flags") or "").strip(),
                "nexthop_ip": row.get("nexthop_ip", "") or "",
                "nexthop_if": fix(row.get("nexthop_if", "")),
            }
        )
    return out


NORMALIZERS = {
    "arp": normalize_arp,
    "mac": normalize_mac_table,
    "interfaces": normalize_interfaces,
    "cdp": normalize_cdp,
    "lldp": normalize_lldp,
    "routes": normalize_routes,
}

# Sort keys so the same table always serializes (and hashes) the same way.
SORT_KEYS = {
    "arp": lambda r: (r["vrf"], r["ip"], r["mac"]),
    "mac": lambda r: (r["vlan"] if r["vlan"] is not None else -1, r["mac"], r["port"]),
    "interfaces": lambda r: r["port"],
    "cdp": lambda r: (r["local_port"], r["neighbor"]),
    "lldp": lambda r: (r["local_port"], r["neighbor"], r["chassis_id"]),
    "routes": lambda r: (r["vrf"], r["prefix"], r["nexthop_ip"], r["nexthop_if"]),
}


def is_network_neighbor(capabilities):
    """True if a CDP neighbor is a switch or router (an uplink), not an AP, phone or host.

    IOS examples: "Router Switch IGMP" (switch), "Router Trans-Bridge" (AP), "Host Phone Two-port Mac Relay" (phone).
    """
    caps = (capabilities or "").lower()
    if "trans-bridge" in caps or "phone" in caps or "host" in caps.split():
        return False
    return "switch" in caps or "router" in caps


def classify_ports(mac_rows, interface_rows, cdp_rows, max_macs_per_port=0):
    """Return {port: "access" | "possible"} for ports whose MACs say where hosts are.

    Left out entirely: trunks (VLAN column "trunk" in show interfaces status) and ports where CDP sees a switch or
    router. AP and phone ports stay in. A port with more than max_macs_per_port MACs is "possible": it is not a
    trunk or a known uplink, so the host is somewhere behind it, most likely on an unmanaged switch or hub.
    """
    trunk_ports = {row["port"] for row in interface_rows if row["vlan"].lower() == "trunk"}
    uplinks = {row["local_port"] for row in cdp_rows if is_network_neighbor(row["capabilities"])}
    counts = {}
    for row in mac_rows:
        counts[row["port"]] = counts.get(row["port"], 0) + 1
    kinds = {}
    for port, count in counts.items():
        if not looks_like_port(port) or port in trunk_ports or port in uplinks:
            continue
        kinds[port] = "possible" if max_macs_per_port and count > max_macs_per_port else "access"
    return kinds


def access_port_filter(mac_rows, interface_rows, cdp_rows, max_macs_per_port=0):
    """The set of ports where a host's MAC counts as the host's location (see classify_ports)."""
    kinds = classify_ports(mac_rows, interface_rows, cdp_rows, max_macs_per_port)
    return {port for port, kind in kinds.items() if kind == "access"}


def connected_networks(route_rows):
    """[(ip_network, interface)] for connected subnets in a parsed routing table (IOS "C", PAN-OS "A C")."""
    networks = []
    for row in route_rows or []:
        flags = set(str(row.get("protocol", "")).split())
        if "C" not in flags and row.get("protocol") != "C":
            continue
        try:
            network = ipaddress.ip_network(row["prefix"], strict=False)
        except (KeyError, ValueError):
            continue
        if network.prefixlen < network.max_prefixlen:
            networks.append((network, row.get("nexthop_if", "")))
    return networks
