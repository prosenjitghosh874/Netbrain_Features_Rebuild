"""Regex parsers for the show commands the health checks use (Cisco IOS, IOS-XE, some NX-OS).

Each parser takes raw CLI text and returns plain dicts. They never raise on unexpected text: they return what
they could read, so one odd line does not break a whole site check.
"""

import re
from datetime import datetime, timedelta

_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"), start=1)}

# --------------------------------------------------------------------------------------------- durations / time

_UNIT_SECONDS = {"y": 365 * 86400, "w": 7 * 86400, "d": 86400, "h": 3600, "m": 60, "s": 1}
_WORD_UNITS = {"year": "y", "week": "w", "day": "d", "hour": "h", "minute": "m", "second": "s"}


def parse_uptime(text):
    """'42 weeks, 2 days, 11 hours, 2 minutes' or '120 day(s), 3 hour(s)' -> timedelta, or None."""
    total, found = 0, False
    for number, word in re.findall(r"(\d+)\s+(year|week|day|hour|minute|second)", text or "", re.I):
        total += int(number) * _UNIT_SECONDS[_WORD_UNITS[word.lower()]]
        found = True
    return timedelta(seconds=total) if found else None


def parse_short_duration(text):
    """Cisco short ages: '7w2d', '1d03h', '2y3w', '00:12:33', '1:02:30:11' (d:h:m:s) -> timedelta, or None."""
    text = (text or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(:\d+){1,3}", text):
        parts = [int(p) for p in text.split(":")]
        while len(parts) < 4:
            parts.insert(0, 0)
        days, hours, minutes, seconds = parts
        return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    pairs = re.findall(r"(\d+)([ywdhms])", text.lower())
    if not pairs or "".join(n + u for n, u in pairs) != text.lower():
        return None
    return timedelta(seconds=sum(int(n) * _UNIT_SECONDS[u] for n, u in pairs))


def human_duration(delta):
    """timedelta -> '2d 3h', '45m', '7w 2d'."""
    if delta is None:
        return "unknown"
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    parts = []
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60)):
        value, seconds = divmod(seconds, size)
        if value:
            parts.append(f"{value}{unit}")
    return " ".join(parts[:2])


_CLOCK = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?\s+(\S+)\s+\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{4})")


def parse_clock(text):
    """'*10:22:01.123 UTC Sun Dec 20 2026' -> (naive datetime, tz name) in the device's own time, or (None, '')."""
    match = _CLOCK.search(text or "")
    if not match:
        return None, ""
    hour, minute, second, tz_name, month, day, year = match.groups()
    month_no = _MONTHS.get(month.lower()[:3])
    if not month_no:
        return None, ""
    return datetime(int(year), month_no, int(day), int(hour), int(minute), int(second)), tz_name


# ----------------------------------------------------------------------------------------------- show version

def parse_version(text):
    """{hostname, uptime (timedelta|None), uptime_text, serials [..], reload_reason}."""
    text = text or ""
    out = {"hostname": "", "uptime": None, "uptime_text": "", "serials": [], "reload_reason": ""}
    match = re.search(r"^(\S+) uptime is (.+)$", text, re.M) or re.search(r"^Kernel uptime is (.+)$", text, re.M)
    if match:
        if len(match.groups()) == 2:
            out["hostname"], out["uptime_text"] = match.group(1), match.group(2).strip()
        else:
            out["uptime_text"] = match.group(1).strip()
        out["uptime"] = parse_uptime(out["uptime_text"])
    serials = re.findall(r"System Serial Number\s*:\s*(\S+)", text)
    serials += re.findall(r"Processor [Bb]oard ID\s+(\S+)", text)
    seen = []
    for serial in serials:
        serial = serial.strip(",")
        if serial not in seen:
            seen.append(serial)
    out["serials"] = seen
    match = re.search(r"(?:Last reload reason|Reason)\s*:\s*(.+)$", text, re.M) or re.search(
        r"System returned to ROM by (.+)$", text, re.M
    )
    if match:
        out["reload_reason"] = match.group(1).strip()
    return out


# ------------------------------------------------------------------------------------------------ CPU / memory

def parse_cpu(text):
    """{five_sec, one_min, five_min (ints or None), top: [{process, five_sec, one_min, five_min}]}.

    IOS 'show processes cpu sorted' or NX-OS 'show system resources'.
    """
    text = text or ""
    out = {"five_sec": None, "one_min": None, "five_min": None, "top": []}
    match = re.search(r"five seconds: (\d+)%.*?one minute: (\d+)%.*?five minutes: (\d+)%", text, re.S)
    if match:
        out["five_sec"], out["one_min"], out["five_min"] = (int(v) for v in match.groups())
        for line in text.splitlines():
            row = re.match(r"^\s*\d+\s+\d+\s+\d+\s+\d+\s+([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%\s+\d+\s+(.+?)\s*$", line)
            if row:
                out["top"].append({"process": row.group(4), "five_sec": float(row.group(1)),
                                   "one_min": float(row.group(2)), "five_min": float(row.group(3))})
        out["top"] = out["top"][:3]
        return out
    match = re.search(r"CPU states\s*:.*?([\d.]+)% idle", text)
    if match:
        busy = round(100 - float(match.group(1)))
        out["five_sec"] = out["one_min"] = out["five_min"] = busy
    return out


def parse_memory(text):
    """{total, used, percent} from IOS 'show processes memory sorted' (Processor Pool) or NX-OS
    'show system resources'. Values in bytes or KB as the device prints them; percent is what matters."""
    text = text or ""
    match = re.search(r"Processor Pool Total:\s*(\d+)\s+Used:\s*(\d+)", text)
    if not match:
        match = re.search(r"Memory usage:\s*(\d+)K total,\s*(\d+)K used", text)
    if not match:
        return {"total": None, "used": None, "percent": None}
    total, used = int(match.group(1)), int(match.group(2))
    return {"total": total, "used": used, "percent": round(used * 100 / total) if total else None}


# --------------------------------------------------------------------------------------------- show interfaces

_INTF_HEAD = re.compile(r"^(\S+) is (up|down|administratively down|deleted)(?: \([^)]*\))?, line protocol is (\S+)")
_COUNTERS = {
    "input_errors": re.compile(r"(\d+) input errors"),
    "crc": re.compile(r"(\d+) CRC"),
    "output_errors": re.compile(r"(\d+) output errors"),
    "output_drops": re.compile(r"Total output drops: (\d+)"),
    "input_drops": re.compile(r"Input queue: \d+/\d+/(\d+)/"),
    "resets": re.compile(r"(\d+) interface resets"),
}


def parse_interfaces(text):
    """{name: {status, protocol, description, bandwidth_kbps, in_bps, out_bps, counters...}} from IOS
    'show interfaces'."""
    result, current = {}, None
    for line in (text or "").splitlines():
        head = _INTF_HEAD.match(line)
        if head:
            current = {"status": head.group(2), "protocol": head.group(3).strip(","), "description": "",
                       "bandwidth_kbps": None, "in_bps": None, "out_bps": None}
            current.update({key: None for key in _COUNTERS})
            result[head.group(1)] = current
            continue
        if current is None:
            continue
        stripped = line.strip()
        if stripped.startswith("Description:"):
            current["description"] = stripped[len("Description:"):].strip()
            continue
        match = re.search(r"\bBW (\d+) Kbit", stripped)
        if match:
            current["bandwidth_kbps"] = int(match.group(1))
        match = re.search(r"input rate (\d+) bits/sec", stripped)
        if match:
            current["in_bps"] = int(match.group(1))
        match = re.search(r"output rate (\d+) bits/sec", stripped)
        if match:
            current["out_bps"] = int(match.group(1))
        for key, pattern in _COUNTERS.items():
            match = pattern.search(stripped)
            if match:
                current[key] = int(match.group(1))
    return result


# ----------------------------------------------------------------------------------------------- spanning tree

def parse_stp_changes(text):
    """[{vlan, changes, last_change (timedelta|None), last_change_text, from_port}] from
    'show spanning-tree detail | include ieee|occurr|from|is exec'."""
    out, current = [], None
    for line in (text or "").splitlines():
        match = re.match(r"^\s*(VLAN\d+|MST\d+|Vlan\d+)\s+is executing", line)
        if match:
            current = {"vlan": match.group(1).upper(), "changes": 0, "last_change": None, "last_change_text": "",
                       "from_port": ""}
            out.append(current)
            continue
        if current is None:
            continue
        match = re.search(r"Number of topology changes (\d+) last change occurred (\S+) ago", line)
        if match:
            current["changes"] = int(match.group(1))
            current["last_change_text"] = match.group(2)
            current["last_change"] = parse_short_duration(match.group(2))
            continue
        match = re.match(r"^\s*from (\S+)", line)
        if match:
            current["from_port"] = match.group(1)
    return out


# --------------------------------------------------------------------------------------------- logging (flaps)

_LOG_TIME = re.compile(r"(?:^|\s|\*|\.)(\w{3})\s+(\d{1,2})\s+(?:(\d{4})\s+)?(\d{1,2}):(\d{2}):(\d{2})")
_LINK_EVENT = re.compile(r"%LINK-\d-UPDOWN: Interface ([^,]+), changed state to (\S+)")


def log_time(prefix, device_now):
    """Time of a log line from the text before its %FACILITY tag, or None. The year comes from the device clock
    when the line has none; a month later than the clock's month is taken as last year."""
    stamp = _LOG_TIME.search(prefix or "")
    if not stamp or device_now is None:
        return None
    month = _MONTHS.get(stamp.group(1).lower()[:3])
    if not month:
        return None
    year = int(stamp.group(3)) if stamp.group(3) else device_now.year
    if not stamp.group(3) and month > device_now.month:
        year -= 1
    try:
        return datetime(year, month, int(stamp.group(2)), int(stamp.group(4)), int(stamp.group(5)),
                        int(stamp.group(6)))
    except ValueError:
        return None


def parse_link_events(text, device_now):
    """[{time (naive datetime|None), interface, state}] from 'show logging | include UPDOWN'.

    Log lines carry no year, so the year comes from the device clock; a month later than the clock's month is
    taken as last year.
    """
    events = []
    for line in (text or "").splitlines():
        event = _LINK_EVENT.search(line)
        if not event:
            continue
        when = log_time(line[: event.start()], device_now)
        events.append({"time": when, "interface": event.group(1).strip(), "state": event.group(2).strip(".")})
    return events


# ------------------------------------------------------------------------------------------------ ping

def parse_ping(text):
    """{success_pct, sent, received, rtt_avg_ms} from IOS ping output, or Nones if not found."""
    text = text or ""
    out = {"success_pct": None, "sent": None, "received": None, "rtt_avg_ms": None}
    match = re.search(r"Success rate is (\d+) percent \((\d+)/(\d+)\)", text)
    if match:
        out["success_pct"], out["received"], out["sent"] = (int(v) for v in match.groups())
    match = re.search(r"min/avg/max = [\d.]+/([\d.]+)/[\d.]+ ms", text)
    if match:
        out["rtt_avg_ms"] = float(match.group(1))
    # NX-OS: "5 packets transmitted, 5 packets received, 0.00% packet loss", "round-trip min/avg/max = a/b/c ms"
    match = re.search(r"(\d+) packets transmitted, (\d+) packets received", text)
    if match and out["success_pct"] is None:
        out["sent"], out["received"] = int(match.group(1)), int(match.group(2))
        out["success_pct"] = round(out["received"] * 100 / out["sent"]) if out["sent"] else 0
    return out


# ---------------------------------------------------------------------------------------- SD-WAN BFD / QFP

_IPV4 = r"\d+\.\d+\.\d+\.\d+"


def parse_bfd_sessions(text):
    """[{system_ip, site_id, state, local_color, remote_color, uptime (timedelta|None), uptime_text,
    transitions}] from 'show sdwan bfd sessions'."""
    sessions = []
    for line in (text or "").splitlines():
        fields = line.split()
        if len(fields) < 13 or not re.fullmatch(_IPV4, fields[0]):
            continue
        sessions.append({
            "system_ip": fields[0],
            "site_id": fields[1],
            "state": fields[2].lower(),
            "local_color": fields[3],
            "remote_color": fields[4],
            "uptime_text": fields[-2],
            "uptime": parse_short_duration(fields[-2]),
            "transitions": int(fields[-1]) if fields[-1].isdigit() else None,
        })
    return sessions


def parse_qfp_drops(text):
    """{cause: packets} from 'show platform hardware qfp active statistics drop'."""
    drops = {}
    for line in (text or "").splitlines():
        match = re.match(r"^\s*([A-Za-z][\w\-]*)\s+(\d+)\s+(\d+)\s*$", line)
        if match:
            drops[match.group(1)] = int(match.group(2))
    return drops


# ------------------------------------------------------------------------------------------- config change

_LAST_CHANGE = re.compile(
    r"Last configuration change at (\d{1,2}):(\d{2}):(\d{2})\s+(\S+)\s+\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{4})"
    r"(?:\s+by\s+(\S+))?"
)
_NVRAM = re.compile(
    r"NVRAM config last updated at (\d{1,2}):(\d{2}):(\d{2})\s+(\S+)\s+\w{3}\s+(\w{3})\s+(\d{1,2})\s+(\d{4})"
)


def _stamp(match):
    hour, minute, second, _tz, month, day, year = match.groups()[:7]
    return datetime(int(year), _MONTHS[month.lower()[:3]], int(day), int(hour), int(minute), int(second))


def parse_config_header(text):
    """{last_change (naive datetime|None), changed_by, saved (naive datetime|None), no_change_since_restart}
    from 'show running-config | include Last configuration change|NVRAM config last updated|No configuration'."""
    text = text or ""
    out = {"last_change": None, "changed_by": "", "saved": None,
           "no_change_since_restart": "No configuration change since last restart" in text}
    match = _LAST_CHANGE.search(text)
    if match:
        try:
            out["last_change"] = _stamp(match)
        except (KeyError, ValueError):
            pass
        out["changed_by"] = match.group(8) or ""
    match = _NVRAM.search(text)
    if match:
        try:
            out["saved"] = _stamp(match)
        except (KeyError, ValueError):
            pass
    return out


# ------------------------------------------------------------------------------- level 3: device deep-dive

_ENV_BAD = re.compile(r"\b(fail(?:ed|ure|ing)?|faulty|bad|not ok|critical|shutdown|not functioning|"
                      r"not responding)\b", re.I)
_ENV_WARN = re.compile(r"\b(yellow|minor|warning|degraded|not present)\b", re.I)
_ENV_RED = re.compile(r"(?:state|status)\s*:?\s*red\b", re.I)


def parse_environment(text):
    """{'bad': [lines], 'warn': [lines], 'lines': n} from 'show environment all' (IOS / IOS-XE / NX-OS).

    Threshold lines ('Red Threshold : 56') are ignored. 'Not Present' power supply slots are a warning, since an
    empty second slot is often on purpose.
    """
    out = {"bad": [], "warn": [], "lines": 0}
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or "threshold" in stripped.lower():
            continue
        out["lines"] += 1
        if _ENV_BAD.search(stripped) or _ENV_RED.search(stripped):
            out["bad"].append(stripped)
        elif _ENV_WARN.search(stripped):
            out["warn"].append(stripped)
    return out


_SWITCH_ROW = re.compile(r"^\s*\*?\s*(\d+)\s+(Active|Standby|Member)\s+(\S+)\s+(\d+)\s+\S+\s+(.+?)\s*$", re.I)


def parse_switch_stack(text):
    """[{number, role, mac, priority, state}] from 'show switch'."""
    rows = []
    for line in (text or "").splitlines():
        match = _SWITCH_ROW.match(line)
        if match:
            number, role, mac, priority, state = match.groups()
            rows.append({"number": int(number), "role": role, "mac": mac, "priority": int(priority),
                         "state": state.strip()})
    return rows


def parse_errdisabled(text):
    """[{interface, description, reason}] from 'show interfaces status err-disabled'."""
    rows = []
    for line in (text or "").splitlines():
        match = re.match(r"^(\S+)\s+(.*?)\s*\berr-disabled\s+(\S.*?)\s*$", line)
        if match and not line.lower().startswith("port"):
            rows.append({"interface": match.group(1), "description": match.group(2).strip(),
                         "reason": match.group(3).strip()})
    return rows


_LOG_MSG = re.compile(r"%([A-Z0-9_]+(?:-[A-Z0-9_]+)*)-([0-7])-([A-Z0-9_]+)\s*:?\s*(.*)")


def parse_log_messages(text, device_now):
    """[{time, facility, severity, mnemonic, text}] from 'show logging | include -[0-3]-'."""
    messages = []
    for line in (text or "").splitlines():
        match = _LOG_MSG.search(line)
        if not match:
            continue
        facility, severity, mnemonic, rest = match.groups()
        messages.append({"time": log_time(line[: match.start()], device_now), "facility": facility,
                         "severity": int(severity), "mnemonic": mnemonic, "text": rest.strip()})
    return messages


_OSPF_ROW = re.compile(r"^(\d+\.\d+\.\d+\.\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)")


def parse_ospf_neighbors(text):
    """[{neighbor, state, address, interface}] from 'show ip ospf neighbor'. state is e.g. 'FULL/DR'."""
    rows = []
    for line in (text or "").splitlines():
        match = _OSPF_ROW.match(line.strip())
        if match:
            rows.append({"neighbor": match.group(1), "state": match.group(3), "address": match.group(5),
                         "interface": match.group(6)})
    return rows


_BGP_ROW = re.compile(r"^(\d+\.\d+\.\d+\.\d+|[0-9a-fA-F:]+:[0-9a-fA-F:]*)\s+4\s+(\d+(?:\.\d+)?)\s+\d+\s+\d+\s+\d+"
                      r"\s+\d+\s+\d+\s+(\S+)\s+(.+?)\s*$")


def parse_bgp_summary(text):
    """[{neighbor, asn, up_down, state, prefixes}] from 'show ip bgp summary'. state is 'Established' when the
    last column is a prefix count."""
    rows = []
    for line in (text or "").splitlines():
        match = _BGP_ROW.match(line.strip())
        if not match:
            continue
        neighbor, asn, up_down, last = match.groups()
        established = last.isdigit()
        rows.append({"neighbor": neighbor, "asn": asn, "up_down": up_down,
                     "state": "Established" if established else last, "prefixes": int(last) if established else None})
    return rows


_EIGRP_ROW = re.compile(r"^\d+\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+\d+\s+(\S+)\s+\d+\s+\d+\s+\d+\s+\d+")


def parse_eigrp_neighbors(text):
    """[{neighbor, interface, uptime}] from 'show ip eigrp neighbors'."""
    rows = []
    for line in (text or "").splitlines():
        match = _EIGRP_ROW.match(line.strip())
        if match:
            rows.append({"neighbor": match.group(1), "interface": match.group(2), "uptime": match.group(3)})
    return rows


def parse_ntp_status(text):
    """{'synchronized': True|False|None, 'reference': str, 'offset_ms': float|None} from 'show ntp status'."""
    text = text or ""
    out = {"synchronized": None, "reference": "", "offset_ms": None}
    if re.search(r"Clock is unsynchronized", text, re.I):
        out["synchronized"] = False
    elif re.search(r"Clock is synchronized", text, re.I):
        out["synchronized"] = True
    match = re.search(r"reference is (\S+)", text)
    if match:
        out["reference"] = match.group(1).rstrip(",")
    match = re.search(r"offset is (-?[\d.]+) msec", text)
    if match:
        out["offset_ms"] = float(match.group(1))
    return out


def parse_duplex(text):
    """{interface: 'Half-duplex, 10Mb/s'} for interfaces that are up but running half duplex, from
    'show interfaces'."""
    result, current, up = {}, None, False
    for line in (text or "").splitlines():
        head = _INTF_HEAD.match(line)
        if head:
            current, up = head.group(1), head.group(2) == "up" and head.group(3).strip(",").startswith("up")
            continue
        if current and up:
            match = re.search(r"\b(Half-duplex[^,]*,\s*[^,]+)", line, re.I)
            if match:
                result[current] = match.group(1).strip()
    return result


_POE_ROW = re.compile(r"^(\S+\d)\s+(auto|static|off|never)\s+(\S+)\s+([\d.]+)\s+(.*?)\s*$", re.I)


def parse_power_inline(text):
    """{'ports': [{interface, admin, oper, watts, device}], 'modules': [{module, available, used}]} from
    'show power inline'."""
    out = {"ports": [], "modules": []}
    for line in (text or "").splitlines():
        stripped = line.strip()
        match = re.match(r"^(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*$", stripped)
        if match:
            out["modules"].append({"module": match.group(1), "available": float(match.group(2)),
                                   "used": float(match.group(3))})
            continue
        match = _POE_ROW.match(stripped)
        if match:
            rest = re.split(r"\s{2,}", match.group(5))
            out["ports"].append({"interface": match.group(1), "admin": match.group(2).lower(),
                                 "oper": match.group(3).lower(), "watts": float(match.group(4)),
                                 "device": rest[0] if rest and rest[0] not in ("n/a", "") else ""})
    return out


def parse_inconsistent_ports(text):
    """[{vlan, interface, reason}] from 'show spanning-tree inconsistentports'."""
    rows = []
    for line in (text or "").splitlines():
        match = re.match(r"^\s*(\S+)\s+(\S+)\s+(\w[\w ]*Inconsistent)\s*$", line, re.I)
        if match and not line.strip().lower().startswith("name"):
            rows.append({"vlan": match.group(1), "interface": match.group(2), "reason": match.group(3).strip()})
    return rows


_BGP_NEI_HEAD = re.compile(r"BGP neighbor is (\S+?),\s+(?:vrf (\S+?),\s+)?remote AS (\S+?),")


def parse_bgp_neighbor_detail(text):
    """{(vrf, neighbor): {asn, state, up_for, description, last_reset, local_host, established, dropped}} from
    'show ip bgp [vpnv4 all] neighbors | include BGP neighbor is|Description|BGP state|...'."""
    out, current = {}, None
    for line in (text or "").splitlines():
        stripped = line.strip()
        head = _BGP_NEI_HEAD.search(stripped)
        if head:
            current = {"asn": head.group(3), "state": "", "up_for": "", "description": "", "last_reset": "",
                       "local_host": "", "established": None, "dropped": None}
            out[(head.group(2) or "", head.group(1))] = current
            continue
        if current is None:
            continue
        match = re.match(r"BGP state = (\w+)(?:, up for (\S+))?", stripped)
        if match:
            current["state"], current["up_for"] = match.group(1), match.group(2) or ""
            continue
        match = re.match(r"Description: (.*)", stripped)
        if match:
            current["description"] = match.group(1).strip()
            continue
        match = re.match(r"Last reset (.+)", stripped)
        if match:
            current["last_reset"] = match.group(1).strip()
            continue
        match = re.search(r"Connections established (\d+); dropped (\d+)", stripped)
        if match:
            current["established"], current["dropped"] = int(match.group(1)), int(match.group(2))
            continue
        match = re.match(r"Local host: (\S+?),", stripped)
        if match:
            current["local_host"] = match.group(1)
    return out


def parse_route_entry(text):
    """{found, prefix, protocol, paths: [{nexthop, interface}]} from 'show ip route [vrf X] <address>'."""
    text = text or ""
    out = {"found": False, "prefix": "", "protocol": "", "paths": []}
    if re.search(r"% (Network|Subnet) not in table", text):
        return out
    match = re.search(r"Routing entry for (\S+)", text)
    if not match:
        return out
    out["found"], out["prefix"] = True, match.group(1)
    match = re.search(r'Known via "([^"]+)"', text)
    if match:
        out["protocol"] = match.group(1)
    for line in text.splitlines():
        stripped = line.strip().lstrip("*").strip()
        match = re.match(r"directly connected, via (\S+)", stripped)
        if match:
            out["paths"].append({"nexthop": "connected", "interface": match.group(1)})
            continue
        match = re.match(r"(\d+\.\d+\.\d+\.\d+)(?:, from [^,]+)?(?:, [^,]+ ago)?(?:, via (\S+))?", stripped)
        if match and line.lstrip().startswith(("*", "  ")) and "Routing entry" not in line and \
                not stripped.startswith(("Route metric", "Known via", "Redistributing", "Advertised")):
            if re.match(r"\d+\.\d+\.\d+\.\d+,|\d+\.\d+\.\d+\.\d+$", stripped):
                out["paths"].append({"nexthop": match.group(1), "interface": match.group(2) or ""})
    return out
