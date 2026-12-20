"""Turn a plain-text request ("network issue at AZ93", "check STP on AZ93-CORE") into a site, devices and checks.

Rule-based on purpose: no outside service sees the text. Pure Python, so it is unit tested without a database.
"""

import re
from dataclasses import dataclass, field

# Words that pick specific checks. If none appear, the whole of Level 1 runs, with Level 2 when Level 1 alerts.
TOPICS = {
    "reboot": ("reboot", "reload", "rebooted", "power", "uptime", "restarted"),
    "cpu_memory": ("cpu", "memory", "mem", "slow"),
    "wan_bandwidth": ("wan", "bandwidth", "circuit", "utilisation", "utilization", "saturated", "congestion"),
    "config_change": ("config", "configuration", "change", "changed"),
    "interface_errors": ("crc", "errors", "drops", "dropping"),
    "changes": ("yesterday", "neighbor", "neighbour", "cdp"),
    "qfp_drops": ("qfp",),
    "bfd": ("bfd", "sdwan", "sd-wan", "tunnel", "tunnels", "tloc"),
    "stp": ("stp", "spanning", "spanning-tree", "loop", "broadcast"),
    "flaps": ("flap", "flaps", "flapping", "bouncing"),
    "internet_ping": ("internet", "ping", "8.8.8.8", "dns"),
}
LEVEL_WORDS = {
    1: (r"\blevel ?1\b", r"\bl1\b", r"\bbasic\b", r"\bquick\b"),
    2: (r"\blevel ?2\b", r"\bl2\b", r"\bdeep\b", r"\bfull\b", r"\beverything\b", r"\ball checks\b"),
}
STOP_WORDS = {"network", "issue", "issues", "problem", "problems", "at", "in", "on", "site", "the", "a", "an", "is",
              "there", "seems", "to", "be", "check", "run", "please", "for", "with", "of", "and", "device", "devices",
              "health", "test", "tests", "down", "slow", "users", "user", "can", "you", "my", "our", "some",
              "level", "all", "from", "outage", "complaining", "reporting", "it", "looks", "like"}


@dataclass
class Request:
    location_id: object = None
    location_name: str = ""
    device_ids: list = field(default_factory=list)
    device_names: list = field(default_factory=list)
    levels: list = field(default_factory=list)
    check_ids: list = field(default_factory=list)
    escalate: bool = True
    candidates: list = field(default_factory=list)  # [(id, name)] when the site was ambiguous
    error: str = ""

    @property
    def resolved(self):
        return bool(self.location_id or self.device_ids)


def _tokens(text):
    return [t for t in re.split(r"[^\w\-.]+", text.lower()) if t]


def parse_request(text, locations, devices):
    """locations: [(id, name)], devices: [(id, name, location_id)]. Returns a Request."""
    req = Request()
    text = (text or "").strip()
    if not text:
        req.error = "Type a site or device name, for example: network issue at AZ93."
        return req
    lowered = text.lower()
    tokens = _tokens(text)

    # Devices named outright, e.g. AZ93-CORE.
    by_name = {}
    for pk, name, location_id in devices:
        by_name.setdefault(name.lower(), (pk, name, location_id))
    for token in tokens:
        hit = by_name.get(token) or by_name.get(token.rstrip("."))
        if hit and hit[0] not in req.device_ids:
            req.device_ids.append(hit[0])
            req.device_names.append(hit[1])

    # Sites: exact name, then a name that starts with or contains a word of the request.
    words = [t for t in tokens if t not in STOP_WORDS and len(t) >= 2 and t.lower() not in by_name]
    exact = [(pk, name) for pk, name in locations if name.lower() in words or name.lower() in lowered.split(", ")]
    if not exact:
        # A multi-word site name typed in full ("phoenix office").
        exact = [(pk, name) for pk, name in locations if len(name) > 3 and re.search(
            r"(?<![\w-])" + re.escape(name.lower()) + r"(?![\w-])", lowered)]
    if exact:
        req.location_id, req.location_name = exact[0]
        if len(exact) > 1:
            req.candidates = exact
    elif not req.device_ids:
        partial = []
        for pk, name in locations:
            parts = _tokens(name)
            if any(w in parts or name.lower().startswith(w) for w in words if len(w) >= 3):
                partial.append((pk, name))
        if len(partial) == 1:
            req.location_id, req.location_name = partial[0]
        elif partial:
            req.candidates = partial[:20]
            req.error = "More than one site matches. Pick one below."
        else:
            # Device name prefixes, e.g. "AZ93" when devices are AZ93-ACCESS, AZ93-CORE but the site is named
            # differently in Nautobot.
            prefixed = {}
            for pk, name, location_id in devices:
                if any(name.lower().startswith(w + "-") or name.lower().startswith(w + "_") for w in words):
                    prefixed.setdefault(location_id, []).append(pk)
            if len(prefixed) == 1:
                req.location_id = next(iter(prefixed))
                req.location_name = next((n for pk, n in locations if pk == req.location_id), "")
            else:
                req.error = "I could not find a site or device in that text. Pick a site from the list instead."

    # Checks.
    for check_id, keywords in TOPICS.items():
        if any(k in tokens or (" " in k and k in lowered) for k in keywords):
            req.check_ids.append(check_id)
    for level, patterns in LEVEL_WORDS.items():
        if any(re.search(pattern, lowered) for pattern in patterns):
            req.levels.append(level)
    if 2 in req.levels and 1 not in req.levels and not re.search(r"\bonly\b", lowered):
        req.levels.insert(0, 1)
    if not req.levels and not req.check_ids:
        req.levels = [1]
    req.escalate = 2 not in req.levels and not req.check_ids
    return req
