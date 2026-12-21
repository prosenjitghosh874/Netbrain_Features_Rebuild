"""Build a topology graph from Nautobot cables and CDP / LLDP neighbor tables. Pure Python (no Django), so the
merging rules can be unit tested with plain data.

Inputs are plain dicts (see build_graph). The output is {"nodes": [...], "links": [...], "warnings": [...],
"stats": {...}}, ready for layout.py and the map page.

How a link's state is decided (shown as its colour on the map):

* verified: both ends report each other over CDP/LLDP, or one end does and a Nautobot cable agrees.
* seen: one end reports the other over CDP/LLDP and nothing contradicts it (the far end was not collected, or
  does not run CDP/LLDP on that port).
* mismatch: a Nautobot cable and CDP/LLDP disagree about what is on the other end of a port.
* not_seen: a Nautobot cable joins two devices whose neighbor tables were collected, and neither reports it.
* down: a Nautobot cable whose port the device reports as down (notconnect, disabled, err-disabled).
* documented: only a Nautobot cable, and the far end cannot speak CDP/LLDP or was never collected (circuits,
  patch panels, firewalls without LLDP).
"""

import re

from ..collector.profiles import is_network_neighbor
from ..utils import normalize_interface

try:  # netutils is a dependency; the fallback only keeps this module importable in odd environments.
    from netutils.interface import abbreviated_interface_name
except ImportError:  # pragma: no cover
    def abbreviated_interface_name(name):
        return name

LINK_STATES = {
    "verified": "Verified: both ends agree (CDP/LLDP from both sides, or CDP/LLDP plus a Nautobot cable)",
    "seen": "Seen by CDP/LLDP from one end only",
    "mismatch": "Nautobot cable and CDP/LLDP disagree",
    "not_seen": "Cabled in Nautobot, but neither end reports it over CDP/LLDP",
    "down": "Cabled in Nautobot, port reported down",
    "documented": "Cabled in Nautobot only (far end has no CDP/LLDP data)",
    "gone": "Seen on the comparison date, not now",
}

STATE_LABELS = {"verified": "verified", "seen": "seen one side", "mismatch": "mismatch", "not_seen": "not seen",
                "down": "down", "documented": "cable only", "gone": "gone"}

DOWN_STATUSES = {"notconnect", "disabled", "err-disabled", "down", "inactive", "suspended", "sfpabsent", "xcvrabsen"}

_SERIAL_SUFFIX = re.compile(r"^(?P<name>.*?)\s*\((?P<serial>[^)]*)\)\s*$")
_IPV4 = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


# --------------------------------------------------------------------------------------------- names and ports


def split_neighbor_name(raw):
    """'N9K-1(FOX1234ABC)' -> ('N9K-1', 'FOX1234ABC'); 'sw1.corp.com' -> ('sw1.corp.com', '')."""
    raw = (raw or "").strip()
    match = _SERIAL_SUFFIX.match(raw)
    if match and match.group("name"):
        return match.group("name").strip(), match.group("serial").strip()
    return raw, ""


def name_keys(name):
    """Lookup keys for a host name: the full name and the part before the first dot, both lower case."""
    name = (name or "").strip().lower().rstrip(".")
    if not name:
        return []
    keys = [name]
    if not _IPV4.match(name) and "." in name:
        short = name.split(".", 1)[0]
        if short and short not in keys:
            keys.append(short)
    return keys


def port_key(name):
    """Comparable form of an interface name: 'Gi1/0/1', 'GigabitEthernet1/0/1' and 'gi1/0/1' are equal."""
    if not name:
        return ""
    return normalize_interface(name).lower()


def short_port(name):
    """Abbreviated interface name for map labels (GigabitEthernet1/0/48 -> Gi1/0/48)."""
    if not name:
        return ""
    try:
        return abbreviated_interface_name(name)
    except Exception:  # pylint: disable=broad-except
        return name


class NeighborResolver:
    """Match a CDP/LLDP neighbor to a Nautobot device by name, serial number or management IP.

    A short name (before the first dot) is used only when exactly one device has it, so two "core-01" devices
    in different domains are never confused. Every match records how it was made.
    """

    def __init__(self, devices, ip_owners=None):
        """devices: iterable of {"id", "name", "serial"}; ip_owners: {ip: set(device ids)}."""
        self._full, self._short, self._serial = {}, {}, {}
        for device in devices:
            name = (device.get("name") or "").strip().lower()
            if not name:
                continue
            self._full.setdefault(name, set()).add(device["id"])
            for key in name_keys(name)[1:]:
                self._short.setdefault(key, set()).add(device["id"])
            serial = (device.get("serial") or "").strip().lower()
            if serial:
                self._serial.setdefault(serial, set()).add(device["id"])
        self._ips = {ip: set(owners) for ip, owners in (ip_owners or {}).items()}

    @staticmethod
    def _one(candidates):
        return next(iter(candidates)) if candidates and len(candidates) == 1 else None

    def resolve(self, neighbor, mgmt_ip=""):
        """Return (device_id or None, how). how is 'name', 'short name', 'serial', 'management IP' or ''."""
        name, serial = split_neighbor_name(neighbor)
        keys = name_keys(name)
        if keys:
            found = self._one(self._full.get(keys[0]))
            if found:
                return found, "name"
            # Neighbor sent "sw1.corp.com" and Nautobot has "sw1", or the other way round.
            for key in keys:
                candidates = set(self._full.get(key, set())) | set(self._short.get(key, set()))
                found = self._one(candidates)
                if found:
                    return found, "short name"
        if serial:
            found = self._one(self._serial.get(serial.lower()))
            if found:
                return found, "serial"
        if mgmt_ip:
            found = self._one(self._ips.get(mgmt_ip.strip()))
            if found:
                return found, "management IP"
        return None, ""


# ---------------------------------------------------------------------------------------------------- kinds


# Words in a device's role or name, matched as whole tokens ("core" matches "AL13-CORE-01", not "hardcore").
_TOKEN_RULES = (
    ("firewall", re.compile(r"firewall|fw\d*|ngfw|panorama")),
    ("router", re.compile(r"router|rtr\d*|wan|edge|sdwan|cedge|vedge|gw|isr\d*|asr\d*")),
    ("core", re.compile(r"core|spine|cs\d*|collapsed")),
    ("distribution", re.compile(r"distribution|dist|ds\d*|agg|aggregation")),
    ("ap", re.compile(r"ap\d*|wap\d*|wifi|wireless")),
    ("phone", re.compile(r"phone|sep[0-9a-f]{12}")),
    ("switch", re.compile(r"switch|sw\d*|access|as\d*|acc\d*|idf\d*|mdf\d*|stack|leaf|tor")),
)
# Hardware model prefixes.
_MODEL_RULES = (
    ("firewall", ("pa-", "pa4", "pa5", "pa7", "asa", "fpr", "firepower", "fortigate", "fg-", "srx")),
    ("router", ("isr", "asr", "c8", "c11", "vedge", "cedge", "mx", "ir1")),
    ("ap", ("air-", "c91", "cw91", "mr", "aironet")),
    ("switch", ("ws-c", "c9", "n9k", "n3k", "n5k", "n7k", "c2960", "c3850", "c3650", "ie-", "ms")),
)


def _tokens(text):
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t]


def kind_from_text(role="", name="", model="", platform=""):
    """Kind of a Nautobot device from its role, then its name, then its model and platform, or 'unknown'."""
    for text in (role, name):
        lowered = (text or "").lower()
        if "access point" in lowered or "access-point" in lowered:
            return "ap"
        tokens = _tokens(text)
        for kind, rule in _TOKEN_RULES:
            if any(rule.fullmatch(token) for token in tokens):
                return kind
    for text in (model, platform):
        lowered = (text or "").lower().strip()
        if "panos" in lowered or "palo" in lowered:
            return "firewall"
        for kind, prefixes in _MODEL_RULES:
            if lowered.startswith(prefixes):
                return kind
    return "unknown"


# Vertical order of the map: upstream (WAN, firewalls) on top, end devices at the bottom.
KIND_TIER = {"cloud": 0, "circuit": 0, "router": 1, "firewall": 2, "core": 3, "distribution": 4, "switch": 5,
             "unknown": 5, "ap": 6, "phone": 6, "host": 6}
ENDPOINT_KINDS = {"ap", "phone", "host"}


def kind_from_capabilities(capabilities, platform=""):
    """Kind of an unknown neighbor from CDP/LLDP capabilities (and platform text)."""
    caps = (capabilities or "").lower()
    plat = (platform or "").lower()
    if "trans-bridge" in caps or "air-" in plat or "access point" in plat:
        return "ap"
    if "phone" in caps:
        return "phone"
    if "palo alto" in plat or "firewall" in plat:
        return "firewall"
    if is_network_neighbor(capabilities):
        return "router" if "router" in caps and "switch" not in caps else "switch"
    if "host" in caps.split() or not caps:
        return "host"
    return "unknown"


# ------------------------------------------------------------------------------------------------ the graph


class _Link:
    __slots__ = ("a", "a_port", "b", "b_port", "sources", "cable", "observers", "notes", "notes_info", "how", "seen_ports")

    def __init__(self, a, a_port, b, b_port):
        self.a, self.a_port, self.b, self.b_port = a, a_port or "", b, b_port or ""
        self.sources = set()  # "cable", "cdp", "lldp"
        self.cable = None  # {"id", "url", "status", "label"}
        self.observers = {}  # node id -> set of protocols it reported this link with
        self.notes = []  # problems; any note makes the link a mismatch
        self.notes_info = []  # explanations that are not problems
        self.how = set()  # how neighbors were matched to devices
        self.seen_ports = {}  # node -> port as CDP/LLDP reports it (may differ from the cable record)

    def port_of(self, node):
        return self.a_port if node == self.a else self.b_port

    def other(self, node):
        return self.b if node == self.a else self.a

    def set_port(self, node, port):
        if node == self.a and not self.a_port:
            self.a_port = port
        elif node == self.b and not self.b_port:
            self.b_port = port


def build_graph(devices, observations, cables=(), port_status=None, collected=None, resolver=None,
                include_endpoints=False):
    """Merge cables and CDP/LLDP observations into nodes and links.

    devices: {device_id: {"id", "name", "role", "model", "platform", "location", "in_scope", "url", ...}} for
        every Nautobot device that may appear (scope devices plus already-resolved neighbors).
    observations: [{"device_id", "protocol": "cdp"|"lldp", "local_port", "neighbor", "neighbor_port",
        "platform", "mgmt_ip", "capabilities", "chassis_id"}] from in-scope devices' latest snapshots.
    cables: [{"a_device", "a_port", "b_device" or None, "b_port", "b_label", "b_kind": "device"|"circuit"|"other",
        "cable_id", "cable_url", "status", "label"}] for cabled interfaces of in-scope devices.
    port_status: {device_id: {port_key: status text}} from "show interfaces status".
    collected: {device_id: set of protocols whose neighbor table exists for the map's date}.
    resolver: NeighborResolver for neighbor names; neighbors it cannot match become "external" nodes.
    """
    port_status = port_status or {}
    collected = collected or {}
    nodes = {}
    for device_id, info in devices.items():
        node = dict(info)
        node.setdefault("kind", kind_from_text(info.get("role"), info.get("name"), info.get("model"),
                                               info.get("platform")))
        node["type"] = "device"
        nodes[device_id] = node

    links = []
    by_endpoint = {}  # (node, port_key) -> [links]

    def index(link):
        for node, port in ((link.a, link.a_port), (link.b, link.b_port)):
            if port:
                by_endpoint.setdefault((node, port_key(port)), []).append(link)

    def find(node, port, other):
        for link in by_endpoint.get((node, port_key(port)), []) if port else []:
            if link.other(node) == other:
                return link
        return None

    # 1. Cables (what Nautobot says is plugged in).
    cabled_ports = {}  # (device, port_key) -> link
    for cable in cables:
        a = cable["a_device"]
        if a not in nodes:
            continue
        if cable.get("b_kind") == "device" and cable.get("b_device") in nodes:
            b, b_port = cable["b_device"], cable.get("b_port", "")
        else:
            b = "x:" + (cable.get("b_kind") or "other") + ":" + (cable.get("b_label") or cable.get("cable_id") or "?")
            b_port = cable.get("b_port", "")
            nodes.setdefault(b, {"id": b, "name": cable.get("b_label") or "Unknown", "type": "external",
                                 "kind": "circuit" if cable.get("b_kind") == "circuit" else "unknown",
                                 "in_scope": False, "url": cable.get("b_url", ""),
                                 "detail": cable.get("b_detail", "")})
        link = find(a, cable["a_port"], b) or find(b, b_port, a)
        if link is None:
            link = _Link(a, cable["a_port"], b, b_port)
            links.append(link)
            index(link)
        link.sources.add("cable")
        link.cable = {"id": cable.get("cable_id"), "url": cable.get("cable_url", ""),
                      "status": cable.get("status", ""), "label": cable.get("label", "")}
        cabled_ports[(a, port_key(cable["a_port"]))] = link
        if b in devices and b_port:
            cabled_ports[(b, port_key(b_port))] = link

    # 2. CDP, then LLDP. A neighbor reported by both protocols on the same port is one link.
    unresolved_names = {}
    for obs in sorted(observations, key=lambda o: (o["protocol"] != "cdp", str(o["device_id"]), o["local_port"])):
        a = obs["device_id"]
        if a not in nodes:
            continue
        b, how = (resolver.resolve(obs.get("neighbor"), obs.get("mgmt_ip")) if resolver else (None, ""))
        if b is not None and b not in nodes:
            # Matched a Nautobot device the caller did not describe; should not happen, keep it safe.
            b = None
        if b is None:
            name, _serial = split_neighbor_name(obs.get("neighbor"))
            label = name or obs.get("chassis_id") or obs.get("mgmt_ip") or "Unknown neighbor"
            key = (name_keys(name) or [str(label).lower()])[-1] if name else str(label).lower()
            b = "x:nbr:" + key
            unresolved_names.setdefault(b, label)
            node = nodes.setdefault(b, {"id": b, "name": label, "type": "external", "in_scope": False, "url": "",
                                        "kind": kind_from_capabilities(obs.get("capabilities"), obs.get("platform")),
                                        "platform": obs.get("platform", ""), "mgmt_ip": obs.get("mgmt_ip", ""),
                                        "detail": ""})
            if not node.get("platform") and obs.get("platform"):
                node["platform"] = obs["platform"]
            if not node.get("mgmt_ip") and obs.get("mgmt_ip"):
                node["mgmt_ip"] = obs["mgmt_ip"]
        if b == a:
            continue  # a stack or VSS reporting itself
        local, remote = obs.get("local_port", ""), obs.get("neighbor_port", "")
        cabled = cabled_ports.get((a, port_key(local)))
        if cabled is not None and nodes[cabled.other(a)].get("kind") == "circuit" and cabled.other(a) != b:
            # The port is cabled to a circuit and CDP/LLDP sees the provider's (or far site's) device through it:
            # draw device -- circuit -- neighbor instead of calling it a mismatch.
            circuit = cabled.other(a)
            link = next((l for l in links if {l.a, l.b} == {circuit, b}), None)
            if link is None:
                link = _Link(circuit, "", b, remote)
                links.append(link)
                index(link)
            link.sources.add(obs["protocol"])
            link.observers.setdefault(a, set()).add(obs["protocol"])
            note = f"Reported by {nodes[a]['name']} {short_port(local)} through circuit {nodes[circuit]['name']}."
            if note not in link.notes_info:
                link.notes_info.append(note)
            if how:
                link.how.add(how)
            continue
        link = find(a, local, b) or (find(b, remote, a) if b in devices else None)
        if link is None:
            # Same local port, same far device, but the far port is unknown on one side (e.g. LLDP sent a MAC).
            for candidate in by_endpoint.get((a, port_key(local)), []):
                if candidate.other(a) == b and (not remote or not candidate.port_of(b)):
                    link = candidate
                    break
        if link is None:
            link = _Link(a, local, b, remote)
            links.append(link)
            index(link)
        else:
            near_known = link.port_of(a)
            if local and near_known and port_key(near_known) != port_key(local) and "cable" in link.sources:
                # Found through the far end: the cable lands on another local port than CDP/LLDP reports.
                link.notes.append(f"Nautobot cable is on {nodes[a]['name']} {short_port(near_known)}, but "
                                  f"{obs['protocol'].upper()} reports this neighbor on {short_port(local)}.")
            far_known = link.port_of(b)
            if remote and far_known and port_key(far_known) != port_key(remote):
                if "cable" in link.sources and link.observers.get(b) is None:
                    link.notes.append(f"Nautobot cable ends on {short_port(far_known)}, but "
                                      f"{obs['protocol'].upper()} on {nodes[a]['name']} reports "
                                      f"{short_port(remote)}.")
            link.set_port(a, local)
            link.set_port(b, remote)
            for node, port in ((link.a, link.a_port), (link.b, link.b_port)):
                bucket = by_endpoint.setdefault((node, port_key(port)), []) if port else None
                if bucket is not None and link not in bucket:
                    bucket.append(link)
        link.sources.add(obs["protocol"])
        link.observers.setdefault(a, set()).add(obs["protocol"])
        if local:
            link.seen_ports.setdefault(a, local)
        if remote:
            link.seen_ports.setdefault(b, remote)
        if how:
            link.how.add(how)
        # A cable on this port that leads somewhere else is a mismatch on both links.
        if cabled is not None and cabled is not link:
            text = (f"{nodes[a]['name']} {short_port(local)}: {obs['protocol'].upper()} sees "
                    f"{nodes[b]['name']}, but the Nautobot cable goes to {nodes[cabled.other(a)]['name']}.")
            for item in (cabled, link):
                if text not in item.notes:
                    item.notes.append(text)

    # 3. States.
    out_links = []
    for link in links:
        state = _link_state(link, nodes, collected, port_status)
        out_links.append({
            "id": f"l{len(out_links)}",
            "a": link.a, "a_port": link.a_port, "a_short": short_port(link.a_port),
            "b": link.b, "b_port": link.b_port, "b_short": short_port(link.b_port),
            "sources": sorted(link.sources),
            "seen_from": sorted(nodes[n]["name"] for n in link.observers),
            "cable": link.cable,
            "state": state,
            "notes": link.notes + link.notes_info,
            "matched_by": sorted(link.how),
            # Ports as CDP/LLDP reports them, used to compare dates (cables have no history).
            "seen_a_port": link.seen_ports.get(link.a, ""), "seen_b_port": link.seen_ports.get(link.b, ""),
        })

    # 4. Filter end devices (APs, phones, hosts) unless asked for.
    hidden = {}
    if not include_endpoints:
        for node_id, node in list(nodes.items()):
            if node.get("in_scope") and node["type"] == "device":
                continue
            if node.get("kind") in ENDPOINT_KINDS:
                hidden[node["kind"]] = hidden.get(node["kind"], 0) + 1
                del nodes[node_id]
        out_links = [l for l in out_links if l["a"] in nodes and l["b"] in nodes]

    # Neighbors only matter if something links to them.
    linked = {l["a"] for l in out_links} | {l["b"] for l in out_links}
    for node_id in [n for n, node in nodes.items() if not node.get("in_scope") and n not in linked]:
        del nodes[node_id]

    degree = {}
    for link in out_links:
        degree[link["a"]] = degree.get(link["a"], 0) + 1
        degree[link["b"]] = degree.get(link["b"], 0) + 1
    for node_id, node in nodes.items():
        node["degree"] = degree.get(node_id, 0)

    stats = {state: sum(1 for l in out_links if l["state"] == state) for state in LINK_STATES}
    stats["hidden"] = hidden
    stats["unmatched_neighbors"] = sum(1 for n in nodes.values() if n["type"] == "external"
                                       and n["id"].startswith("x:nbr:"))
    return {"nodes": list(nodes.values()), "links": out_links, "stats": stats}


def _link_state(link, nodes, collected, port_status):
    if link.notes:
        return "mismatch"
    protocol_sides = set(link.observers)
    if link.observers:
        if len(protocol_sides) >= 2 or "cable" in link.sources:
            return "verified"
        return "seen"
    # Cable only.
    for node, port in ((link.a, link.a_port), (link.b, link.b_port)):
        status = port_status.get(node, {}).get(port_key(port), "").lower()
        if status and status.replace(" ", "") in DOWN_STATUSES:
            link.notes.append(f"{nodes[node]['name']} reports {short_port(port)} as {status}.")
            return "down"
    a_has = bool(collected.get(link.a))
    b_has = bool(collected.get(link.b))
    if a_has and b_has:
        return "not_seen"
    return "documented"


# ------------------------------------------------------------------------------------------------- compare


def link_signature(link, nodes_by_id):
    """Identity of a link across two dates: both device names with their ports, order-free."""
    a = (nodes_by_id[link["a"]]["name"].lower(), port_key(link.get("seen_a_port") or link["a_port"]))
    b = (nodes_by_id[link["b"]]["name"].lower(), port_key(link.get("seen_b_port") or link["b_port"]))
    return tuple(sorted((a, b)))


def compare_graphs(current, earlier, reporters_now=None, reporters_then=None):
    """Mark links in current that were not in earlier as new, and add earlier-only links as state 'gone'.

    Only links seen over CDP/LLDP are compared (cables have no history in Nautobot). reporters_now and
    reporters_then are the names of devices that had neighbor data on each date: a link only counts as new if the
    devices reporting it had data on the earlier date too (otherwise nobody could have seen it then), and as gone
    only if the devices that reported it then still have data now. None means "assume everyone had data".
    """
    cur_nodes = {n["id"]: n for n in current["nodes"]}
    old_nodes = {n["id"]: n for n in earlier["nodes"]}

    def comparable(link, reporters):
        return reporters is None or all(name in reporters for name in link["seen_from"])

    seen_old = {link_signature(l, old_nodes): l for l in earlier["links"] if set(l["sources"]) & {"cdp", "lldp"}}
    seen_new = set()
    skipped = 0
    for link in current["links"]:
        if not set(link["sources"]) & {"cdp", "lldp"}:
            continue
        sig = link_signature(link, cur_nodes)
        seen_new.add(sig)
        if sig not in seen_old:
            if comparable(link, reporters_then):
                link["changed"] = "new"
            else:
                skipped += 1
    added = 0
    for sig, link in seen_old.items():
        if sig in seen_new:
            continue
        if not comparable(link, reporters_now):
            skipped += 1
            continue
        for end in ("a", "b"):
            if link[end] not in cur_nodes:
                node = dict(old_nodes[link[end]])
                node["degree"] = 0
                current["nodes"].append(node)
                cur_nodes[node["id"]] = node
        gone = dict(link, state="gone", changed="gone", id=f"g{added}")
        current["links"].append(gone)
        added += 1
    current["stats"]["gone"] = added
    current["stats"]["new"] = sum(1 for l in current["links"] if l.get("changed") == "new")
    current["stats"]["not_comparable"] = skipped
    return current
