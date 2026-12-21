"""Place map nodes in tiers, top to bottom: WAN circuits and outside neighbors, firewalls and routers, core,
distribution, access, then APs and other end devices. Pure Python, deterministic (same data, same picture).

Each node gets "tier", "x" and "y". The page lets people drag nodes afterwards and remembers their positions.
"""

from collections import deque

from .graph import ENDPOINT_KINDS, KIND_TIER

X_GAP = 170  # horizontal distance between nodes
ROW_GAP = 150  # vertical distance between tiers
WRAP_GAP = 105  # vertical distance between wrapped rows of one tier
MAX_PER_ROW = 12
LEAF_COLS = 2  # end devices hang under their switch in a small grid of this many columns
LEAF_X = 80
LEAF_Y = 58


def _neighbors(nodes, links):
    adj = {node["id"]: set() for node in nodes}
    for link in links:
        if link["a"] in adj and link["b"] in adj and link["a"] != link["b"]:
            adj[link["a"]].add(link["b"])
            adj[link["b"]].add(link["a"])
    return adj


def assign_tiers(nodes, links):
    """Tier per node id. Uses the kind (from role, name, model, CDP capabilities) when it is known.

    Unknown kinds take the tier below their highest known neighbor. When no in-scope device has a known kind,
    tiers come from hop count away from the best-connected device instead.
    """
    adj = _neighbors(nodes, links)
    by_id = {node["id"]: node for node in nodes}
    tiers = {}
    known_kinds = {n["kind"] for n in nodes if n.get("in_scope") and n.get("kind") not in (None, "unknown")}
    if len(known_kinds) >= 2 or (known_kinds and len([n for n in nodes if n.get("in_scope")]) == 1):
        for node in nodes:
            if node.get("kind") not in (None, "unknown"):
                tiers[node["id"]] = KIND_TIER.get(node["kind"], 4)
        # Spread to unknown nodes, a few passes are enough for a site.
        for _ in range(4):
            for node_id in adj:
                if node_id in tiers:
                    continue
                around = [tiers[n] for n in adj[node_id] if n in tiers]
                if around:
                    tiers[node_id] = min(around) + 1
        for node in nodes:
            tiers.setdefault(node["id"], KIND_TIER["unknown"])
    else:
        # Breadth-first from the most connected in-scope device of each connected group.
        order = sorted(nodes, key=lambda n: (not n.get("in_scope"), -len(adj[n["id"]]), n.get("name", "")))
        for root in order:
            if root["id"] in tiers:
                continue
            tiers[root["id"]] = 1
            queue = deque([root["id"]])
            while queue:
                current = queue.popleft()
                for nxt in sorted(adj[current], key=lambda i: by_id[i].get("name", "")):
                    if nxt not in tiers:
                        tiers[nxt] = tiers[current] + 1
                        queue.append(nxt)
        # Circuits and outside networks stay on top.
        for node in nodes:
            if node.get("kind") in ("circuit", "cloud"):
                tiers[node["id"]] = 0

    # Outside-the-site neighbors of a WAN device sit above it; outside neighbors of access gear sit beside it.
    for node in nodes:
        if node.get("in_scope") or node.get("kind") in ("circuit", "cloud"):
            continue
        circuits = [tiers[n] for n in adj[node["id"]] if by_id[n].get("kind") in ("circuit", "cloud")]
        if circuits and len(circuits) == len(adj[node["id"]]):
            tiers[node["id"]] = min(circuits) - 1  # a provider device seen through a circuit: above the circuit
            continue
        around = [tiers[n] for n in adj[node["id"]] if by_id[n].get("in_scope")]
        if around and node.get("kind") in ("router", "firewall", "core", "unknown") and min(around) <= 2:
            tiers[node["id"]] = min(tiers[node["id"]], min(around) - 1)
    # Remove empty tiers so the map has no gaps.
    used = sorted(set(tiers.values()))
    remap = {tier: index for index, tier in enumerate(used)}
    return {node_id: remap[tier] for node_id, tier in tiers.items()}


def layout(graph, max_per_row=MAX_PER_ROW):
    """Set tier, x and y on every node of graph (in place) and return the graph."""
    all_nodes, links = graph["nodes"], graph["links"]
    if not all_nodes:
        return graph
    # End devices (APs, phones, hosts) with a single link are drawn in a grid under that device, not in a row
    # of their own, so they stay next to the switch they hang off.
    full_adj = _neighbors(all_nodes, links)
    leaves = {}
    for node in all_nodes:
        around = full_adj[node["id"]]
        if node.get("kind") in ENDPOINT_KINDS and len(around) == 1:
            parent = next(iter(around))
            if parent != node["id"]:
                leaves.setdefault(parent, []).append(node)
    leaf_ids = {n["id"] for group in leaves.values() for n in group}
    # A parent that is itself a leaf would leave its children floating; keep those in the rows.
    for parent in [p for p in leaves if p in leaf_ids]:
        leaf_ids -= {n["id"] for n in leaves.pop(parent)}
    nodes = [n for n in all_nodes if n["id"] not in leaf_ids]
    links_main = [l for l in links if l["a"] not in leaf_ids and l["b"] not in leaf_ids]
    tiers = assign_tiers(nodes, links_main)
    adj = _neighbors(nodes, links_main)
    rows = {}
    for node in sorted(nodes, key=lambda n: n.get("name", "").lower()):
        rows.setdefault(tiers[node["id"]], []).append(node["id"])

    # Barycenter ordering: sweep down and up a few times so linked nodes line up and lines cross less.
    # Positions are fractions of the row width (0..1), so rows of different lengths compare fairly.
    def set_positions(tier):
        count = len(rows[tier])
        for index, node_id in enumerate(rows[tier]):
            position[node_id] = (index + 0.5) / count

    position = {}
    for tier in sorted(rows):
        set_positions(tier)
    ordered_tiers = sorted(rows)
    # Alternate downward and upward sweeps, ending with a downward one so end devices sit under their switch.
    for sweep in range(7):
        sequence = ordered_tiers[1:] if sweep % 2 == 0 else list(reversed(ordered_tiers[:-1]))
        for tier in sequence:
            ref = tier - 1 if sweep % 2 == 0 else tier + 1

            def weight(node_id, ref=ref):
                around = [position[n] for n in adj[node_id] if tiers[n] == ref]
                if not around:
                    around = [position[n] for n in adj[node_id] if n in position and tiers[n] != tier]
                return sum(around) / len(around) if around else position[node_id]

            rows[tier].sort(key=lambda node_id: (weight(node_id), position[node_id]))
            set_positions(tier)

    # Coordinates. Wide tiers (many access switches or APs) wrap into several rows.
    by_id = {node["id"]: node for node in nodes}
    widest = min(max(len(r) for r in rows.values()), max_per_row)
    y = 0
    for tier in ordered_tiers:
        members = rows[tier]
        chunks = [members[i : i + max_per_row] for i in range(0, len(members), max_per_row)]
        for chunk_index, chunk in enumerate(chunks):
            offset = (widest - len(chunk)) * X_GAP / 2
            deepest = 0
            for index, node_id in enumerate(chunk):
                node = by_id[node_id]
                node["tier"] = tier
                # Stagger wrapped rows slightly so vertical lines do not run through nodes.
                stagger = X_GAP / 4 if chunk_index % 2 else 0
                node["x"] = round(offset + index * X_GAP + stagger, 1)
                node["y"] = y
                children = sorted(leaves.get(node_id, []), key=lambda n: (n.get("kind", ""), n.get("name", "").lower()))
                cols = min(LEAF_COLS, len(children)) or 1
                for number, child in enumerate(children):
                    child["tier"] = tier
                    child["x"] = round(node["x"] + (number % cols - (cols - 1) / 2) * LEAF_X, 1)
                    child["y"] = y + 92 + (number // cols) * LEAF_Y
                if children:
                    deepest = max(deepest, 92 + ((len(children) - 1) // cols) * LEAF_Y + 30)
            gap = WRAP_GAP if chunk_index < len(chunks) - 1 else ROW_GAP
            y += max(gap, deepest + 60) if deepest else gap
    return graph
