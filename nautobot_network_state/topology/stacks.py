"""Fold switch stack members into one map node, and bundle port-channel member links into one link."""

import re

from nautobot.dcim.models import Device, Interface

from .graph import port_key, short_port

# Device names that onboarding gives extra stack members, e.g. "ZIN110-ACCESS-01-Stack4".
_STACK_NAME = re.compile(r"^(?P<base>.+?)[-_ ]?stack[-_ ]?\d+$", re.I)

_STATE_ORDER = ["mismatch", "down", "not_seen", "gone", "seen", "documented", "verified"]


def stack_aliases(device_ids):
    """{member device id: device id the stack is drawn as} for stacks touching device_ids.

    A stack is a Nautobot virtual chassis (drawn as its master, or else the member whose name has no "StackN"
    suffix, or else the lowest position), or devices named "<name>-StackN" next to a device called <name> at the
    same location. Members outside device_ids but in the same virtual chassis are included, so their cables and
    interfaces are read too.
    """
    from nautobot.dcim.models import VirtualChassis  # pylint: disable=import-outside-toplevel

    device_ids = set(device_ids)
    alias = {}
    vc_ids = set(Device.objects.filter(pk__in=device_ids, virtual_chassis__isnull=False)
                 .values_list("virtual_chassis_id", flat=True))
    if vc_ids:
        masters = dict(VirtualChassis.objects.filter(pk__in=vc_ids).values_list("pk", "master_id"))
        members = {}
        for row in Device.objects.filter(virtual_chassis_id__in=vc_ids).values("id", "name", "virtual_chassis_id",
                                                                                  "vc_position"):
            members.setdefault(row["virtual_chassis_id"], []).append(row)
        for vc_id, rows in members.items():
            primary = masters.get(vc_id)
            if primary not in {r["id"] for r in rows}:
                plain = [r for r in rows if not _STACK_NAME.match(r["name"] or "")]
                pick = sorted(plain or rows, key=lambda r: (r["vc_position"] is None, r["vc_position"] or 0,
                                                            r["name"] or ""))
                primary = pick[0]["id"]
            for row in rows:
                if row["id"] != primary:
                    alias[row["id"]] = primary

    rest = Device.objects.filter(pk__in=device_ids - set(alias)).values("id", "name", "location_id")
    candidates = {}
    for row in rest:
        match = _STACK_NAME.match(row["name"] or "")
        if match:
            candidates[row["id"]] = (match.group("base"), row["location_id"])
    if candidates:
        bases = Device.objects.filter(name__in={base for base, _ in candidates.values()}).values_list(
            "id", "name", "location_id")
        by_name = {(name, location): pk for pk, name, location in bases}
        for member, key in candidates.items():
            primary = by_name.get(key)
            if primary and primary != member:
                alias[member] = alias.get(primary, primary)
    return alias


def lag_map(device_ids, alias=None):
    """{device id (str, stack folded): {port_key: LAG name}} for member interfaces of port-channels."""
    alias = alias or {}
    out = {}
    for device_id, name, lag in Interface.objects.filter(device_id__in=list(device_ids), lag__isnull=False) \
            .values_list("device_id", "name", "lag__name"):
        out.setdefault(str(alias.get(device_id, device_id)), {})[port_key(name)] = lag
    return out


def bundle_lags(graph, lags):
    """Merge links whose ports belong to the same port-channel on the same pair of nodes into one link.

    Every link on a port-channel member gets "a_lag" / "b_lag"; a bundle keeps its members in "members", labels
    its ends with the port-channel, and takes the worst state of its members.
    """
    def lag_of(node, *ports):
        table = lags.get(node, {})
        for port in ports:
            if port and port_key(port) in table:
                return table[port_key(port)]
        return ""

    groups, order = {}, []
    for link in graph["links"]:
        link["a_lag"] = lag_of(link["a"], link["a_port"], link.get("seen_a_port"))
        link["b_lag"] = lag_of(link["b"], link["b_port"], link.get("seen_b_port"))
        if not (link["a_lag"] or link["b_lag"]):
            order.append([link])
            continue
        ends = sorted([(link["a"], link["a_lag"]), (link["b"], link["b_lag"])])
        key = (tuple(ends), link.get("changed") == "gone")
        if key not in groups:
            groups[key] = []
            order.append(groups[key])
        groups[key].append(link)

    merged = []
    for members in order:
        first = members[0]
        if not (first.get("a_lag") or first.get("b_lag")):
            merged.append(first)
            continue
        link = dict(first)
        # Orient every member like the first one.
        flipped = [m if m["a"] == first["a"] else _flip(m) for m in members]
        link["members"] = [{"a_port": m["a_port"], "b_port": m["b_port"], "state": m["state"]} for m in flipped]
        link["state"] = min((m["state"] for m in members),
                            key=lambda s: _STATE_ORDER.index(s) if s in _STATE_ORDER else len(_STATE_ORDER))
        link["sources"] = sorted({s for m in members for s in m["sources"]})
        link["seen_from"] = sorted({s for m in members for s in m["seen_from"]})
        link["matched_by"] = sorted({s for m in members for s in m.get("matched_by", [])})
        changes = {m.get("changed", "") for m in members}
        link["changed"] = changes.pop() if len(changes) == 1 else ""
        notes = []
        for m in members:
            notes.extend(n for n in m["notes"] if n not in notes)
        for end in ("a", "b"):
            lag = link[f"{end}_lag"]
            if lag:
                # Map labels stay short; the member ports are in the notes, the link panel and the table.
                link[f"{end}_short"] = short_port(lag)
                link[f"{end}_port"] = lag
        pairs = ", ".join(f"{short_port(m['a_port']) or '?'}\u2194{short_port(m['b_port']) or '?'}" for m in flipped)
        lag_names = " / ".join(x for x in (link["a_lag"], link["b_lag"]) if x)
        notes.append(f"Bundled as {lag_names}: {len(members)} member link{'s' if len(members) > 1 else ''} "
                     f"({pairs}).")
        link["notes"] = notes
        merged.append(link)

    graph["links"] = merged
    degree = {}
    for link in merged:
        degree[link["a"]] = degree.get(link["a"], 0) + 1
        degree[link["b"]] = degree.get(link["b"], 0) + 1
    for node in graph["nodes"]:
        node["degree"] = degree.get(node["id"], 0)
    for state in _STATE_ORDER:
        if state in graph["stats"] and state != "gone":
            graph["stats"][state] = sum(1 for l in merged if l["state"] == state)
    return graph


def _flip(link):
    out = dict(link)
    for left, right in (("a", "b"), ("a_port", "b_port"), ("a_short", "b_short"), ("a_lag", "b_lag"),
                        ("seen_a_port", "seen_b_port")):
        out[left], out[right] = link.get(right), link.get(left)
    return out
