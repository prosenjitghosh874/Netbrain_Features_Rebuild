"""Place map nodes. The default "layered" style puts them in tiers, top to bottom: WAN circuits and outside neighbors, firewalls and routers, core,
distribution, access, then APs and other end devices. Pure Python, deterministic (same data, same picture).

Each node gets "tier", "x" and "y". The page lets people drag nodes afterwards and remembers their positions.

Other styles, as NetBrain offered them: "tree" (top-down), "tree_lr" (left to right), "circular" (rings around the
top device) and "organic" (spring layout: linked devices pull together, all devices push apart).
"""

import math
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


STYLES = (
    ("layered", "Layered (by role)"),
    ("tree", "Tree, top-down"),
    ("tree_lr", "Tree, left to right"),
    ("circular", "Circular"),
    ("organic", "Organic (spring)"),
)
TREE_X, TREE_Y = 150, 140  # sibling and level spacing in the top-down tree
LR_X, LR_Y = 260, 74  # level and sibling spacing in the left-to-right tree
RING_GAP, RING_SPACING = 190, 120  # distance between rings; minimum arc length per node


def layout(graph, max_per_row=MAX_PER_ROW, style="layered"):
    """Set tier, x and y on every node of graph (in place) and return the graph."""
    if style in ("tree", "tree_lr", "circular", "organic") and graph["nodes"]:
        return _other_layout(graph, style)
    return _layered(graph, max_per_row)


def _layered(graph, max_per_row=MAX_PER_ROW):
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


# ------------------------------------------------------------------------------------------- other styles

def _spanning_forest(nodes, links):
    """(roots, children) for a tree drawing. Each connected group gets one root: its in-scope device in the highest
    tier (router or core first), most links first."""
    adj = _neighbors(nodes, links)
    tiers = assign_tiers(nodes, links)
    by_id = {n["id"]: n for n in nodes}
    for node in nodes:
        node["tier"] = tiers[node["id"]]

    def name(node_id):
        return by_id[node_id].get("name", "").lower()

    order = sorted(nodes, key=lambda n: (not n.get("in_scope"), tiers[n["id"]], -len(adj[n["id"]]), name(n["id"])))
    seen, roots, children = set(), [], {n["id"]: [] for n in nodes}
    for start in order:
        if start["id"] in seen:
            continue
        roots.append(start["id"])
        seen.add(start["id"])
        reachable = {n for n in adj[start["id"]] if n not in seen}
        # Grow the tree top tier first: each new device hangs under a neighbour already in the tree, preferably
        # the closest one above it (access under distribution, not under the router it also links to).
        while reachable:
            node_id = min(reachable, key=lambda i: (tiers[i], name(i)))
            reachable.discard(node_id)
            parents = [n for n in adj[node_id] if n in seen]
            above = [n for n in parents if tiers[n] < tiers[node_id]]
            pool = above or parents
            parent = min(pool, key=lambda n: (-tiers[n] if above else abs(tiers[n] - tiers[node_id]),
                                               len(children[n]), name(n)))
            children[parent].append(node_id)
            seen.add(node_id)
            reachable |= {n for n in adj[node_id] if n not in seen}
    for kids in children.values():
        kids.sort(key=lambda i: (by_id[i].get("kind") in ENDPOINT_KINDS, -len(children[i]), name(i)))
    return roots, children


def _leaf_counts(roots, children):
    counts = {}

    def count(node_id):
        counts[node_id] = sum(count(c) for c in children[node_id]) or 1
        return counts[node_id]

    for root in roots:
        count(root)
    return counts


def _tree_slots(roots, children):
    """{node id: (depth, slot)}: slot is the horizontal position in sibling units, parents centred over their
    children, groups side by side."""
    counts = _leaf_counts(roots, children)
    out = {}

    def place(node_id, depth, left):
        kids = children[node_id]
        if not kids:
            out[node_id] = (depth, left)
            return
        cursor = left
        for child in kids:
            place(child, depth + 1, cursor)
            cursor += counts[child]
        out[node_id] = (depth, (out[kids[0]][1] + out[kids[-1]][1]) / 2)

    left = 0
    for root in roots:
        place(root, 0, left)
        left += counts[root] + 1  # a gap between separate groups
    return out


def _other_layout(graph, style):
    nodes, links = graph["nodes"], graph["links"]
    roots, children = _spanning_forest(nodes, links)
    by_id = {n["id"]: n for n in nodes}
    if style in ("tree", "tree_lr"):
        # WAN circuits and providers hanging off the root are drawn above it (or to its left), not below.
        above = {c for r in roots for c in children[r] if by_id[c]["tier"] < by_id[r]["tier"] and not children[c]}
        ups_of = {r: [c for c in children[r] if c in above] for r in roots}
        for root in roots:
            children[root] = [c for c in children[root] if c not in above]
        slots = _tree_slots(roots, children)
        for root in roots:
            ups = ups_of[root]
            for number, up in enumerate(ups):
                slots[up] = (-1, slots[root][1] + number - (len(ups) - 1) / 2)
        for node_id, (depth, slot) in slots.items():
            node = by_id[node_id]
            if style == "tree":
                node["x"], node["y"] = round(slot * TREE_X, 1), depth * TREE_Y
            else:
                node["x"], node["y"] = depth * LR_X, round(slot * LR_Y, 1)
        return graph
    if style == "circular":
        _radial(roots, children, by_id)
        return graph
    _layered(graph)  # a tidy start for the spring layout, so the result is the same every time
    _organic(nodes, links)
    return graph


def _radial(roots, children, by_id):
    """Each group as rings around its root: one ring per hop, each subtree in its own slice of the circle."""
    counts = _leaf_counts(roots, children)
    offset_x = 0.0
    for root in roots:
        depth_sizes = {}

        def measure(node_id, depth):
            depth_sizes[depth] = depth_sizes.get(depth, 0) + 1
            for child in children[node_id]:
                measure(child, depth + 1)

        measure(root, 0)
        # Each ring is big enough for its nodes, and further out than the ring inside it.
        radius, radii = 0.0, {0: 0.0}
        for depth in sorted(depth_sizes)[1:]:
            radius = max(radius + RING_GAP, depth_sizes[depth] * RING_SPACING / (2 * math.pi))
            radii[depth] = radius
        positions = {}

        def place(node_id, depth, start, end):
            angle = (start + end) / 2
            positions[node_id] = (radii[depth] * math.cos(angle), radii[depth] * math.sin(angle))
            kids, cursor = children[node_id], start
            span = end - start
            for child in kids:
                share = span * counts[child] / max(counts[node_id], 1)
                place(child, depth + 1, cursor, cursor + share)
                cursor += share

        place(root, 0, -math.pi / 2, 3 * math.pi / 2)
        outer = max(radii.values())
        for node_id, (x, y) in positions.items():
            by_id[node_id]["x"] = round(offset_x + outer + x, 1)
            by_id[node_id]["y"] = round(outer + y, 1)
        offset_x += 2 * outer + RING_GAP


def _organic(nodes, links, iterations=None):
    """Fruchterman-Reingold spring layout from the current x, y. Deterministic: no randomness."""
    count = len(nodes)
    if count < 2:
        return
    ideal = 170.0
    iterations = iterations or max(40, min(250, 40000 // count))
    pos = [[float(n.get("x", 0)), float(n.get("y", 0))] for n in nodes]
    index = {n["id"]: i for i, n in enumerate(nodes)}
    edges = {(min(index[l["a"]], index[l["b"]]), max(index[l["a"]], index[l["b"]]))
             for l in links if l["a"] in index and l["b"] in index and l["a"] != l["b"]}
    temperature = ideal * 2
    for step in range(iterations):
        disp = [[0.0, 0.0] for _ in nodes]
        for i in range(count):
            xi, yi = pos[i]
            for j in range(i + 1, count):
                dx, dy = xi - pos[j][0], yi - pos[j][1]
                dist2 = dx * dx + dy * dy
                if dist2 < 1e-6:
                    dx, dy, dist2 = (i - j) * 0.1, 0.1, 0.02
                force = ideal * ideal / dist2  # repulsion, divided by distance once more to get a unit vector
                disp[i][0] += dx * force
                disp[i][1] += dy * force
                disp[j][0] -= dx * force
                disp[j][1] -= dy * force
        for i, j in edges:
            dx, dy = pos[i][0] - pos[j][0], pos[i][1] - pos[j][1]
            dist = math.sqrt(dx * dx + dy * dy) or 0.01
            force = dist / ideal  # attraction dist^2/k, divided by dist for the unit vector
            disp[i][0] -= dx * force
            disp[i][1] -= dy * force
            disp[j][0] += dx * force
            disp[j][1] += dy * force
        for i in range(count):
            dx, dy = disp[i]
            length = math.sqrt(dx * dx + dy * dy)
            if length > 0:
                limit = min(length, temperature)
                pos[i][0] += dx / length * limit
                pos[i][1] += dy / length * limit
        temperature = max(2.0, ideal * 2 * (1 - (step + 1) / iterations))
    min_x = min(p[0] for p in pos)
    min_y = min(p[1] for p in pos)
    for node, (x, y) in zip(nodes, pos):
        node["x"], node["y"] = round(x - min_x, 1), round(y - min_y, 1)
