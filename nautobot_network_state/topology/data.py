"""Read what the map needs from the database: devices in scope, their latest CDP / LLDP / interface snapshots
(as of a date), and the cables Nautobot has for their interfaces. Then build and lay out the graph."""

import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from nautobot.dcim.models import Device, Interface

from ..models import DeviceCollectionStatus, StateSnapshot
from ..sshutil import first_line
from .graph import NeighborResolver, build_graph, compare_graphs, port_key
from .layout import layout
from .stacks import bundle_lags, lag_map, stack_aliases

logger = logging.getLogger(__name__)

MAX_DEVICES = 400  # in scope; bigger maps are unreadable and slow to draw
NEIGHBOR_TYPES = ("cdp", "lldp")


def topology_settings():
    cfg = settings.PLUGINS_CONFIG.get("nautobot_network_state", {})
    return {"stale_hours": int(cfg.get("topology_stale_hours", 72))}


def _url(name, pk):
    try:
        return reverse(name, kwargs={"pk": pk})
    except NoReverseMatch:  # pragma: no cover
        return ""


# ------------------------------------------------------------------------------------------------- snapshots


def load_neighbor_state(device_ids, as_of=None):
    """Newest CDP, LLDP and interface snapshot per device at as_of (or now).

    Returns (observations, port_status, collected, freshness):
      observations: rows for build_graph; port_status: {device: {port_key: status}};
      collected: {device: set of protocols}; freshness: {device: {"captured", "confirmed"}} (neighbor tables).
    """
    queryset = StateSnapshot.objects.filter(device_id__in=list(device_ids),
                                            data_type__in=NEIGHBOR_TYPES + ("interfaces",))
    if as_of is not None:
        queryset = queryset.filter(captured_at__lte=as_of)
    queryset = (queryset.order_by("device_id", "data_type", "-captured_at")
                .distinct("device_id", "data_type")
                .values("device_id", "data_type", "data", "captured_at", "last_confirmed"))
    observations, port_status, collected, freshness = [], {}, {}, {}
    for snap in queryset:
        device_id, data_type, rows = snap["device_id"], snap["data_type"], snap["data"] or []
        if not isinstance(rows, list):
            continue
        if data_type == "interfaces":
            port_status[device_id] = {port_key(r.get("port")): str(r.get("status", "")) for r in rows
                                      if isinstance(r, dict) and r.get("port")}
            continue
        collected.setdefault(device_id, set()).add(data_type)
        fresh = freshness.setdefault(device_id, {"captured": snap["captured_at"], "confirmed": snap["last_confirmed"]})
        fresh["confirmed"] = max(fresh["confirmed"], snap["last_confirmed"])
        for row in rows:
            if not isinstance(row, dict) or not row.get("local_port"):
                continue
            observations.append({
                "device_id": device_id,
                "protocol": data_type,
                "local_port": row.get("local_port", ""),
                "neighbor": row.get("neighbor", ""),
                "neighbor_port": row.get("neighbor_port", ""),
                "platform": row.get("platform", ""),
                "mgmt_ip": row.get("mgmt_ip", ""),
                "capabilities": row.get("capabilities", ""),
                "chassis_id": row.get("chassis_id", ""),
            })
    return observations, port_status, collected, freshness


def make_resolver(user, observations):
    """NeighborResolver over every device the user may see, plus owners of the management IPs reported."""
    from nautobot.ipam.models import IPAddressToInterface  # pylint: disable=import-outside-toplevel

    devices = Device.objects.restrict(user, "view") if user is not None else Device.objects.all()
    rows = [{"id": pk, "name": name, "serial": serial} for pk, name, serial in devices.values_list("id", "name", "serial")]
    allowed = {row["id"] for row in rows}
    ips = {obs["mgmt_ip"] for obs in observations if obs.get("mgmt_ip")}
    owners = {}
    if ips:
        for host, device_id in IPAddressToInterface.objects.filter(
            ip_address__host__in=ips, interface__isnull=False
        ).values_list("ip_address__host", "interface__device_id"):
            if device_id in allowed:
                owners.setdefault(str(host), set()).add(device_id)
        for host, device_id in devices.filter(primary_ip4__host__in=ips).values_list("primary_ip4__host", "id"):
            owners.setdefault(str(host), set()).add(device_id)
    return NeighborResolver(rows, owners)


# ---------------------------------------------------------------------------------------------------- cables


def load_cables(device_ids, warnings):
    """Cables on the interfaces of the given devices, traced end to end (through patch panels and circuits).

    Any error here is reported as a warning and the map is drawn from CDP/LLDP alone.
    """
    try:
        return _load_cables(device_ids)
    except Exception as err:  # pylint: disable=broad-except
        logger.exception("Could not read cables for the topology map")
        warnings.append(f"Nautobot cables could not be read ({type(err).__name__}: {err}); the map shows CDP/LLDP "
                        f"only.")
        return []


def _load_cables(device_ids):
    from nautobot.circuits.models import CircuitTermination  # pylint: disable=import-outside-toplevel
    from nautobot.dcim.models import CablePath  # pylint: disable=import-outside-toplevel
    from nautobot.dcim.models.cables import CableToCableTermination  # pylint: disable=import-outside-toplevel

    terms = list(CableToCableTermination.objects.filter(interface__device_id__in=list(device_ids)).values(
        "cable_id", "cable_end", "interface_id", "interface__name", "interface__device_id",
        "cable__status__name", "cable__label"))
    if not terms:
        return []
    iface_ct = ContentType.objects.get_for_model(Interface)
    circuit_ct = ContentType.objects.get_for_model(CircuitTermination)
    paths = {}
    for row in CablePath.objects.filter(origin_type=iface_ct, origin_id__in=[t["interface_id"] for t in terms]).values(
        "origin_id", "destination_type_id", "destination_id", "path", "is_active"
    ):
        paths.setdefault(row["origin_id"], row)

    dest_ifaces = {p["destination_id"] for p in paths.values()
                   if p["destination_type_id"] == iface_ct.id and p["destination_id"]}
    dest_circuits = {p["destination_id"] for p in paths.values()
                     if p["destination_type_id"] == circuit_ct.id and p["destination_id"]}
    # Circuits passed through on the way to a far interface (site-to-site circuits cabled at both ends).
    path_circuits = {}
    for origin_id, row in paths.items():
        for node in row.get("path") or []:
            ct_id, _, pk = str(node).partition(":")
            if ct_id == str(circuit_ct.id) and pk:
                path_circuits.setdefault(origin_id, pk)
                dest_circuits.add(pk)
    iface_info = {pk: (name, device_id) for pk, name, device_id in
                  Interface.objects.filter(pk__in=dest_ifaces).values_list("id", "name", "device_id")}
    circuit_info = {
        str(row["id"]): row for row in CircuitTermination.objects.filter(pk__in=dest_circuits).values(
            "id", "circuit_id", "circuit__cid", "circuit__provider__name", "term_side")
    }

    # Direct peers, for interfaces with no complete path (e.g. a cable to a patch panel that goes nowhere).
    other_end = {}
    for row in CableToCableTermination.objects.filter(cable_id__in={t["cable_id"] for t in terms}).values(
        "cable_id", "cable_end", "interface_id", "interface__name", "interface__device_id",
        "front_port__name", "front_port__device__name", "rear_port__name", "rear_port__device__name",
        "circuit_termination_id", "circuit_termination__circuit__cid",
        "circuit_termination__circuit__provider__name", "circuit_termination__circuit_id",
    ):
        other_end.setdefault((row["cable_id"], row["cable_end"]), []).append(row)

    cables = []
    for term in terms:
        entry = {
            "a_device": term["interface__device_id"], "a_port": term["interface__name"],
            "cable_id": str(term["cable_id"]), "cable_url": _url("dcim:cable", term["cable_id"]),
            "status": term["cable__status__name"] or "", "label": term["cable__label"] or "",
            "b_device": None, "b_port": "", "b_kind": "other", "b_label": "", "b_url": "", "b_detail": "",
        }
        path = paths.get(term["interface_id"])
        dest_type = path["destination_type_id"] if path else None
        dest_id = path["destination_id"] if path else None
        via = circuit_info.get(str(path_circuits.get(term["interface_id"]))) if path else None
        if dest_type == iface_ct.id and dest_id in iface_info:
            name, device_id = iface_info[dest_id]
            entry.update(b_device=device_id, b_port=name, b_kind="device")
            if via:
                entry["label"] = entry["label"] or f"via circuit {via['circuit__cid']}"
        elif dest_type == circuit_ct.id and str(dest_id) in circuit_info:
            _circuit(entry, circuit_info[str(dest_id)])
        else:
            peers = other_end.get((term["cable_id"], "B" if term["cable_end"] == "A" else "A"), [])
            peer = peers[0] if peers else None
            if peer and peer["interface_id"]:
                entry.update(b_device=peer["interface__device_id"], b_port=peer["interface__name"], b_kind="device")
            elif peer and peer["circuit_termination_id"]:
                _circuit(entry, {"circuit_id": peer["circuit_termination__circuit_id"],
                                 "circuit__cid": peer["circuit_termination__circuit__cid"],
                                 "circuit__provider__name": peer["circuit_termination__circuit__provider__name"],
                                 "term_side": ""})
            elif peer and (peer["front_port__device__name"] or peer["rear_port__device__name"]):
                panel = peer["front_port__device__name"] or peer["rear_port__device__name"]
                port = peer["front_port__name"] or peer["rear_port__name"]
                entry.update(b_kind="other", b_label=f"{panel} (path incomplete)", b_port=port,
                             b_detail="The cable goes to a patch panel and Nautobot has no cable on its far side.")
            else:
                continue
        cables.append(entry)
    return cables


def _circuit(entry, info):
    provider = info.get("circuit__provider__name") or ""
    entry.update(b_kind="circuit", b_label=f"{info['circuit__cid']}" + (f" ({provider})" if provider else ""),
                 b_port=f"Term {info['term_side']}" if info.get("term_side") else "",
                 b_url=_url("circuits:circuit", info["circuit_id"]), b_detail=f"Circuit from {provider}" if provider else "Circuit")


# ----------------------------------------------------------------------------------------------------- scope


def _device_rows(device_ids):
    rows = Device.objects.filter(pk__in=list(device_ids)).values(
        "id", "name", "serial", "role__name", "device_type__model", "device_type__manufacturer__name",
        "platform__name", "platform__network_driver", "location__name", "location_id", "status__name",
        "primary_ip4__host",
    )
    return {row["id"]: row for row in rows}


def expand_by_hops(user, start_ids, hops, as_of=None, include_cables=True):
    """Device ids reachable from start_ids within hops neighbor or cable steps (only devices the user can see)."""
    reached = set(start_ids)
    frontier = set(start_ids)
    for _ in range(max(hops, 0)):
        if not frontier or len(reached) >= MAX_DEVICES:
            break
        observations, _, _, _ = load_neighbor_state(frontier, as_of)
        resolver = make_resolver(user, observations)
        found = set()
        for obs in observations:
            device_id, _how = resolver.resolve(obs["neighbor"], obs.get("mgmt_ip"))
            if device_id:
                found.add(device_id)
        if include_cables:
            for cable in load_cables(frontier, []):
                if cable.get("b_device"):
                    found.add(cable["b_device"])
        allowed = set(Device.objects.restrict(user, "view").filter(pk__in=found).values_list("pk", flat=True)) \
            if user is not None else found
        frontier = allowed - reached
        reached |= frontier
    return reached


def build_map(user, scope_ids, as_of=None, compare_to=None, include_endpoints=False, highlight=None,
              style="layered"):
    """Graph with layout for the devices in scope_ids, plus warnings and data freshness."""
    warnings = []
    # Stack members (virtual chassis, or "<name>-StackN" devices) are drawn as one switch.
    alias = stack_aliases(scope_ids)
    load_ids = set(scope_ids) | set(alias)
    observations, port_status, collected, freshness = load_neighbor_state(load_ids, as_of)
    resolver = make_resolver(user, observations)
    cables = [] if as_of is not None else load_cables(load_ids, warnings)

    neighbor_ids = {resolver.resolve(o["neighbor"], o.get("mgmt_ip"))[0] for o in observations}
    neighbor_ids |= {c["b_device"] for c in cables if c.get("b_device")}
    neighbor_ids.discard(None)
    alias.update(stack_aliases(neighbor_ids - set(alias)))
    scope_ids = {alias.get(pk, pk) for pk in scope_ids}
    neighbor_ids = {alias.get(pk, pk) for pk in neighbor_ids}
    highlight = alias.get(highlight, highlight)
    observations, port_status, collected, freshness = _fold_state(alias, observations, port_status, collected,
                                                                  freshness)
    cables = _fold_cables(alias, cables)
    rows = _device_rows(scope_ids | neighbor_ids)
    # Neighbors outside the scope: their neighbor tables tell whether a one-sided link was really missed.
    outside = set(rows) - scope_ids
    if outside:
        _, out_status, out_collected, _ = load_neighbor_state(outside, as_of)
        port_status.update(out_status)
        for device_id, protocols in out_collected.items():
            collected.setdefault(device_id, set()).update(protocols)
    stack_names = {}
    if alias:
        for pk, name in Device.objects.filter(pk__in=list(alias)).values_list("pk", "name"):
            stack_names.setdefault(alias[pk], []).append(name)

    statuses = {row["device_id"]: row for row in DeviceCollectionStatus.objects.filter(
        device_id__in=list(scope_ids)).values("device_id", "last_success", "last_error")}
    stale_after = timedelta(hours=topology_settings()["stale_hours"])
    reference = as_of or timezone.now()
    devices = {}
    for device_id, row in rows.items():
        fresh = freshness.get(device_id)
        status = statuses.get(device_id, {})
        info = {
            "id": str(device_id),
            "name": row["name"] or str(device_id),
            "role": row["role__name"] or "",
            "model": row["device_type__model"] or "",
            "manufacturer": row["device_type__manufacturer__name"] or "",
            "platform": row["platform__name"] or "",
            "has_platform": bool(row["platform__network_driver"]),
            "location": row["location__name"] or "",
            "status": row["status__name"] or "",
            "mgmt_ip": str(row["primary_ip4__host"] or ""),
            "serial": row["serial"] or "",
            "in_scope": device_id in scope_ids,
            "url": _url("dcim:device", device_id),
            "state_url": _url("plugins:nautobot_network_state:device_tab", device_id),
            "protocols": sorted(collected.get(device_id, [])),
            "collected_at": fresh["confirmed"].isoformat() if fresh else "",
            "stale": bool(fresh and reference - fresh["confirmed"] > stale_after),
            "never_collected": device_id in scope_ids and not fresh,
            "last_error": first_line(status.get("last_error"))[:300],
            "highlight": highlight is not None and device_id == highlight,
        }
        members = sorted(stack_names.get(device_id, []))
        if members:
            info["stack_members"] = members
            info["model"] = f"{info['model']} \u00b7 stack of {len(members) + 1}".strip(" \u00b7")
        devices[str(device_id)] = info

    def as_str(value):
        return str(value) if value is not None else None

    graph = build_graph(
        devices,
        [dict(o, device_id=str(o["device_id"])) for o in observations],
        [dict(c, a_device=str(c["a_device"]), b_device=as_str(c.get("b_device"))) for c in cables],
        port_status={str(k): v for k, v in port_status.items()},
        collected={str(k): v for k, v in collected.items()},
        resolver=_StrResolver(resolver, alias),
        include_endpoints=include_endpoints,
    )

    # Devices at the site with no links and no network platform (patch panels, PDUs, UPS) are left off.
    linked = {l["a"] for l in graph["links"]} | {l["b"] for l in graph["links"]}
    skipped = [n for n in graph["nodes"] if n.get("in_scope") and n["id"] not in linked and not n.get("has_platform")]
    if skipped:
        graph["nodes"] = [n for n in graph["nodes"] if n not in skipped]
    graph["stats"]["not_drawn"] = sorted(n["name"] for n in skipped)

    if compare_to is not None:
        earlier, collected_then = build_map_protocols_only(user, load_ids, compare_to, include_endpoints, alias)
        names = {pk: row["name"] for pk, row in _device_rows(set(collected) | set(collected_then)).items()}
        compare_graphs(graph, earlier,
                       reporters_now={names[pk] for pk in collected if pk in names},
                       reporters_then={names[pk] for pk in collected_then if pk in names})
        if graph["stats"].get("not_comparable"):
            warnings.append(f"{graph['stats']['not_comparable']} link(s) are not marked new or gone because the "
                            f"devices reporting them have no CDP/LLDP data on one of the two dates.")

    lags = lag_map(load_ids | set(rows) | set(alias), alias)
    if lags:
        bundle_lags(graph, lags)

    layout(graph, style=style)

    in_scope = [n for n in graph["nodes"] if n.get("in_scope")]
    never = sorted(n["name"] for n in in_scope if n.get("never_collected") and n.get("has_platform"))
    stale = sorted(n["name"] for n in in_scope if n.get("stale"))
    if never:
        warnings.append(f"{len(never)} device(s) have no CDP/LLDP data{' for this date' if as_of else ''}, so their "
                        f"links come only from cables and from what their neighbors report: "
                        + ", ".join(never[:15]) + (" ..." if len(never) > 15 else "") + ".")
    if stale:
        warnings.append(f"{len(stale)} device(s) have neighbor data older than "
                        f"{topology_settings()['stale_hours']} hours: " + ", ".join(stale[:15])
                        + (" ..." if len(stale) > 15 else "") + ".")
    if graph["stats"].get("mismatch"):
        warnings.append(f"{graph['stats']['mismatch']} link(s) where the Nautobot cable and CDP/LLDP disagree "
                        f"(red). The cable record or the patching may be wrong.")
    if as_of is not None:
        warnings.append("Past dates show CDP/LLDP only: Nautobot keeps no history of cables.")
    graph["warnings"] = warnings
    return graph


def build_map_protocols_only(user, scope_ids, as_of, include_endpoints, alias=None):
    """Graph from CDP/LLDP only at as_of, and {device id: protocols} of who had neighbor data then."""
    alias = alias or {}
    observations, port_status, collected, freshness = load_neighbor_state(scope_ids, as_of)
    observations, port_status, collected, _ = _fold_state(alias, observations, port_status, collected, freshness)
    scope_ids = {alias.get(pk, pk) for pk in scope_ids}
    resolver = make_resolver(user, observations)
    neighbor_ids = {alias.get(pk, pk) for pk in
                    {resolver.resolve(o["neighbor"], o.get("mgmt_ip"))[0] for o in observations} - {None}}
    rows = _device_rows(set(scope_ids) | neighbor_ids)
    devices = {str(pk): {"id": str(pk), "name": row["name"], "role": row["role__name"] or "",
                         "model": row["device_type__model"] or "", "platform": row["platform__name"] or "",
                         "location": row["location__name"] or "", "in_scope": pk in scope_ids,
                         "url": _url("dcim:device", pk), "has_platform": bool(row["platform__network_driver"])}
               for pk, row in rows.items()}
    graph = build_graph(devices, [dict(o, device_id=str(o["device_id"])) for o in observations],
                        port_status={str(k): v for k, v in port_status.items()},
                        collected={str(k): v for k, v in collected.items()},
                        resolver=_StrResolver(resolver, alias), include_endpoints=include_endpoints)
    return graph, collected


class _StrResolver:
    """The graph uses string ids (JSON); the resolver was built with UUIDs. Stack members resolve to their stack."""

    def __init__(self, inner, alias=None):
        self.inner = inner
        self.alias = alias or {}

    def resolve(self, neighbor, mgmt_ip=""):
        found, how = self.inner.resolve(neighbor, mgmt_ip)
        found = self.alias.get(found, found)
        return (str(found) if found is not None else None), how


def _fold_state(alias, observations, port_status, collected, freshness):
    """Re-key neighbor state of stack members onto the device the stack is drawn as."""
    if not alias:
        return observations, port_status, collected, freshness
    observations = [dict(o, device_id=alias.get(o["device_id"], o["device_id"])) for o in observations]
    folded_status, folded_collected, folded_fresh = {}, {}, {}
    for device_id, ports in port_status.items():
        folded_status.setdefault(alias.get(device_id, device_id), {}).update(ports)
    for device_id, protocols in collected.items():
        folded_collected.setdefault(alias.get(device_id, device_id), set()).update(protocols)
    for device_id, fresh in freshness.items():
        key = alias.get(device_id, device_id)
        if key not in folded_fresh or fresh["confirmed"] > folded_fresh[key]["confirmed"]:
            folded_fresh[key] = fresh
    return observations, folded_status, folded_collected, folded_fresh


def _fold_cables(alias, cables):
    """Cables re-keyed onto stacks; a cable between two members of one stack is not drawn."""
    if not alias:
        return cables
    out = []
    for cable in cables:
        cable = dict(cable, a_device=alias.get(cable["a_device"], cable["a_device"]))
        if cable.get("b_device"):
            cable["b_device"] = alias.get(cable["b_device"], cable["b_device"])
            if cable["b_device"] == cable["a_device"]:
                continue
        out.append(cable)
    return out
