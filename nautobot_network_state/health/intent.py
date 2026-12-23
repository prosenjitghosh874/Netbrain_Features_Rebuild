"""Turn a plain-text request ("network issue at AZ93", "check STP on AZ93-CORE") into a site, devices and checks.

Rule-based on purpose: no outside service sees the text. Pure Python, so it is unit tested without a database.
"""

import difflib
import re
from dataclasses import dataclass, field

from netutils.interface import canonical_interface_name

# Words that pick specific checks. If none appear, the whole of Level 1 runs, with Level 2 when Level 1 alerts.
TOPICS = {
    "reboot": ("reboot", "reload", "rebooted", "power cycle", "power-cycle", "uptime", "restarted"),
    "cpu_memory": ("cpu", "memory", "mem"),
    "wan_bandwidth": ("wan", "bandwidth", "circuit", "utilisation", "utilization", "saturated", "congestion"),
    "config_change": ("config", "configuration", "change", "changed"),
    "interface_errors": ("crc", "errors", "drops", "dropping"),
    "changes": ("yesterday", "neighbor", "neighbour", "cdp"),
    "qfp_drops": ("qfp",),
    "bfd": ("bfd", "sdwan", "sd-wan", "tunnel", "tunnels", "tloc"),
    "stp": ("stp", "spanning", "spanning-tree", "loop", "broadcast"),
    "flaps": ("flap", "flaps", "flapping", "bouncing"),
    "internet_ping": ("ping", "8.8.8.8"),
    "hardware": ("hardware", "fan", "fans", "psu", "power supply", "power supplies", "temperature", "overheating",
                 "environment"),
    "stack": ("stack", "stackwise", "member"),
    "err_disabled": ("err-disabled", "errdisabled", "errdisable", "err-disable", "bpduguard", "psecure"),
    "log_errors": ("log", "logs", "logging", "syslog"),
    "routing": ("ospf", "bgp", "eigrp", "routing", "adjacency", "peering"),
    "ntp": ("ntp", "clock"),
    "duplex": ("duplex", "half-duplex", "mismatch"),
    "poe": ("poe", "power over ethernet", "inline power", "not powering"),
    "stp_inconsistent": ("inconsistent", "blocked", "root guard", "loop guard"),
}
# Symptoms people describe, mapped to the checks that can explain them. Used when no check is named outright.
SYMPTOMS = (
    (("wifi", "wi-fi", "wireless", "ssid", "ap", "aps", "access-point", "access-points"),
     ("changes", "flaps", "interface_errors", "stp", "cpu_memory", "poe", "err_disabled")),
    (("internet", "browsing", "websites", "website", "web", "outside", "cloud", "saas", "teams", "zoom", "o365"),
     ("internet_ping", "wan_bandwidth", "bfd", "qfp_drops")),
    (("latency", "lag", "laggy", "loss", "packet-loss", "timeouts", "timeout", "jitter", "choppy"),
     ("interface_errors", "wan_bandwidth", "qfp_drops", "internet_ping", "cpu_memory")),
    (("voice", "phone", "phones", "calls", "call", "audio", "video"),
     ("interface_errors", "wan_bandwidth", "qfp_drops", "changes")),
    (("slow", "sluggish", "performance", "speed"),
     ("wan_bandwidth", "interface_errors", "cpu_memory", "qfp_drops", "duplex")),
    (("down", "outage", "unreachable", "offline", "dead", "lost", "disconnected", "disconnects", "intermittent"),
     ("reboot", "flaps", "changes", "bfd", "internet_ping", "err_disabled", "routing", "hardware")),
    (("printer", "printers", "camera", "cameras", "port", "ports", "desk", "jack"),
     ("changes", "flaps", "interface_errors")),
)
# Interface name prefixes people type (full or abbreviated). A number must follow, e.g. Te1/1/1, Gi 1/0/48, Po101.
_INTF_PREFIXES = ("fastethernet", "gigabitethernet", "twogigabitethernet", "fivegigabitethernet", "tengigabitethernet",
                  "twentyfivegige", "twentyfivegigabitethernet", "fortygigabitethernet", "hundredgige",
                  "hundredgigabitethernet", "appgigabitethernet", "ethernet", "port-channel", "portchannel",
                  "vlan", "loopback", "tunnel", "fa", "gi", "gig", "te", "ten", "tw", "twe", "fi", "fo", "hu", "eth",
                  "et", "po", "vl", "lo", "tu", "ap")
_INTF = re.compile(r"(?<![\w-])(" + "|".join(sorted(_INTF_PREFIXES, key=len, reverse=True)) +
                   r")\s?(\d+(?:/\d+){0,3}(?:\.\d+)?)(?![\w/])", re.I)
# Without a slash, only these may stand alone with a number (Po101, Vlan20); "ap 3" is not an interface.
_INTF_NO_SLASH = {"port-channel", "portchannel", "po", "vlan", "vl", "loopback", "lo", "tunnel", "tu"}

LEVEL_WORDS = {
    1: (r"\blevel ?1\b", r"\bl1\b", r"\bbasic\b", r"\bquick\b"),
    2: (r"\blevel ?2\b", r"\bl2\b", r"\bdeep\b(?![ -]?dive)"),
    3: (r"\blevel ?3\b", r"\bl3\b", r"\bdeep[ -]?dive\b"),
}
# Every check (levels 1, 2 and 3). All of them are read-only.
ALL_WORDS = (r"\ball\b(?: \w+)?\s*(?:checks?|tests?)\b", r"\beverything\b", r"\bfull\b", r"\bevery (?:check|test)\b",
             r"\ball possible\b", r"\bcomplete\b", r"\bthorough\b")
STOP_WORDS = {"network", "issue", "issues", "problem", "problems", "at", "in", "on", "site", "the", "a", "an", "is",
              "there", "seems", "to", "be", "check", "run", "please", "for", "with", "of", "and", "device", "devices",
              "health", "test", "tests", "down", "slow", "users", "user", "can", "you", "my", "our", "some",
              "level", "all", "from", "outage", "complaining", "reporting", "it", "looks", "like", "possible",
              "everything", "full", "every", "checks", "deep", "dive", "complete", "thorough", "troubleshoot",
              "troubleshooting", "want", "need", "i", "me", "do", "this", "that"}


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
    interfaces: list = field(default_factory=list)  # interface names typed, canonical (TenGigabitEthernet1/1/1)
    notes: list = field(default_factory=list)  # how the text was read: guesses, symptoms matched
    error: str = ""

    @property
    def resolved(self):
        return bool(self.location_id or self.device_ids)


def _tokens(text):
    return [t for t in re.split(r"[^\w\-.]+", text.lower()) if t]


def _compact(text):
    """'ZIN110-CORE', 'zin 110 core' and 'zin110core' all become 'zin110core'."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def find_interfaces(text):
    """Interface names typed in the text, canonical and in order: 'Te1/1/1' -> 'TenGigabitEthernet1/1/1'."""
    found = []
    for match in _INTF.finditer(text or ""):
        prefix, number = match.group(1), match.group(2)
        if "/" not in number and prefix.lower() not in _INTF_NO_SLASH:
            continue
        typed = f"{prefix}{number}"
        try:
            name = canonical_interface_name(typed)
        except Exception:  # pylint: disable=broad-except
            name = typed
        if name not in found:
            found.append(name)
    return found


def _phrases(tokens, longest=3):
    """Every run of 1 to `longest` consecutive words, joined compactly, with its words: 'zin','110' -> 'zin110'."""
    out = []
    for size in range(longest, 0, -1):
        for i in range(len(tokens) - size + 1):
            out.append((_compact("".join(tokens[i:i + size])), tokens[i:i + size]))
    return out


def _closest(word, names, cutoff):
    """The one name in names (compact -> value) closest to word, if it is close enough and clearly the best."""
    if len(word) < 4:
        return None
    hits = difflib.get_close_matches(word, list(names), n=2, cutoff=cutoff)
    if not hits:
        return None
    if len(hits) > 1 and difflib.SequenceMatcher(None, word, hits[1]).ratio() >= \
            difflib.SequenceMatcher(None, word, hits[0]).ratio() - 0.02:
        return None  # two names equally close: do not guess
    return hits[0]


def _match_devices(req, tokens, devices):
    """Devices named outright, with spaces or typos: 'AZ93-CORE', 'az93 core', 'az93-cor'."""
    by_compact = {}
    for pk, name, location_id in devices:
        by_compact.setdefault(_compact(name), (pk, name, location_id))
    used = set()
    for phrase, words in _phrases(tokens):
        if not phrase or any(id(w) in used for w in words) or len(phrase) < 3:
            continue
        hit = by_compact.get(phrase)
        if hit and hit[0] not in req.device_ids:
            req.device_ids.append(hit[0])
            req.device_names.append(hit[1])
            used.update(id(w) for w in words)
    if req.device_ids:
        return used
    # A typo in a device name ("zin110-cor", "zin110 cor"): only phrases that look like device names (a digit
    # and a letter), so ordinary words never turn into devices.
    for phrase, words in _phrases(tokens):
        if len(phrase) < 6 or not (re.search(r"\d", phrase) and re.search(r"[a-z]", phrase)):
            continue
        best = by_compact.get(_digits(phrase)) and _digits(phrase) or _closest(phrase, by_compact, 0.88)
        if best and best != phrase:
            pk, name, _ = by_compact[best]
            if pk not in req.device_ids:
                req.device_ids.append(pk)
                req.device_names.append(name)
                req.notes.append(f"Read '{' '.join(words)}' as device {name}.")
                used.update(id(w) for w in words)
            break
    return used


def _digits(word):
    """'zin11o' -> 'zin110': a letter o, l or i next to digits is read as 0 or 1."""
    word = re.sub(r"(?<=\d)o|o(?=\d)", "0", word)
    return re.sub(r"(?<=\d)[li]|[li](?=\d)", "1", word)


def parse_request(text, locations, devices):
    """locations: [(id, name)], devices: [(id, name, location_id)]. Returns a Request."""
    req = Request()
    text = (text or "").strip()
    if not text:
        req.error = "Type a site or device name, for example: network issue at AZ93."
        return req
    lowered = text.lower()
    req.interfaces = find_interfaces(text)
    # Interface names are not site or device words.
    tokens = _tokens(_INTF.sub(" ", text) if req.interfaces else text)

    used = _match_devices(req, tokens, devices)
    device_compacts = {_compact(name) for _, name, _ in devices}

    # Sites: exact name, then spaced or dashed ("zin 110"), then a name containing a word, then a close spelling.
    words = [t for t in tokens if id(t) not in used and t not in STOP_WORDS and len(t) >= 2
             and _compact(t) not in device_compacts and not _is_topic_word(t)]
    by_compact = {}
    for pk, name in locations:
        by_compact.setdefault(_compact(name), []).append((pk, name))
    exact = [(pk, name) for pk, name in locations if name.lower() in words or name.lower() in lowered.split(", ")]
    if not exact:
        # A multi-word site name typed in full ("phoenix office").
        exact = [(pk, name) for pk, name in locations if len(name) > 3 and re.search(
            r"(?<![\w-])" + re.escape(name.lower()) + r"(?![\w-])", lowered)]
    if not exact:
        for phrase, _words in _phrases(words):
            if len(phrase) >= 3 and phrase in by_compact:
                exact = by_compact[phrase]
                break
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
                # Last try: a close spelling of one site ("zin11O", "az39" is too far and stays unmatched).
                guess = None
                for word in words:
                    fixed = _digits(_compact(word))
                    best = fixed if fixed in by_compact else _closest(_compact(word), by_compact, 0.8)
                    if best and len(by_compact[best]) == 1:
                        guess = (word, by_compact[best][0])
                        break
                if guess:
                    req.location_id, req.location_name = guess[1]
                    req.notes.append(f"Read '{guess[0]}' as site {req.location_name}.")
                else:
                    req.error = "I could not find a site or device in that text. Pick a site from the list instead."

    # Checks: named outright, then by symptom.
    for check_id, keywords in TOPICS.items():
        if any(k in tokens or (" " in k and k in lowered) for k in keywords):
            req.check_ids.append(check_id)
    if not req.check_ids:
        for token in tokens:
            best = None if len(token) < 5 else difflib.get_close_matches(token, _TOPIC_WORDS, n=1, cutoff=0.85)
            if best and best[0] != token:
                check_id = _TOPIC_WORDS[best[0]]
                if check_id not in req.check_ids:
                    req.check_ids.append(check_id)
                    req.notes.append(f"Read '{token}' as '{best[0]}'.")
    for level, patterns in LEVEL_WORDS.items():
        if any(re.search(pattern, lowered) for pattern in patterns):
            req.levels.append(level)
    wants_all = any(re.search(pattern, lowered) for pattern in ALL_WORDS)

    if req.interfaces:
        # One interface (or a few) on a device: look at just that, now.
        req.check_ids = ["interface_usage"]
        req.levels = []
        req.escalate = False
        if not req.device_ids:
            req.error = (f"Which device is {', '.join(req.interfaces)} on? Name the device too, for example: "
                         f"check {req.interfaces[0]} on ZIN110-CORE.")
        return req

    if wants_all:
        req.levels, req.check_ids, req.escalate = [1, 2, 3], [], False
        req.notes.append("Running every check (levels 1, 2 and 3). All of them only read from the devices.")
        return req

    if not req.check_ids and not req.levels:
        matched = []
        for words_, checks in SYMPTOMS:
            hit = next((w for w in words_ if w in tokens or ("-" in w and w.replace("-", " ") in lowered)), None)
            if hit:
                matched.append(hit)
                for check_id in checks:
                    if check_id not in req.check_ids:
                        req.check_ids.append(check_id)
        if matched:
            req.notes.append(f"Picked the checks that fit '{', '.join(matched)}'. Level 2 follows if they find an "
                             f"alert.")
            req.escalate = True
            return req

    if 2 in req.levels and 1 not in req.levels and not re.search(r"\bonly\b", lowered):
        req.levels.insert(0, 1)
    if not req.levels and not req.check_ids:
        req.levels = [1]
    req.escalate = 2 not in req.levels and not req.check_ids
    return req


_TOPIC_WORDS = {word: check_id for check_id, words in TOPICS.items() for word in words if len(word) >= 5}


def _is_topic_word(token):
    return any(token in words for words in TOPICS.values()) or any(token in words for words, _ in SYMPTOMS)
